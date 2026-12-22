from __future__ import annotations

import asyncio
import logging
import types
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from agent_toolkit._agents_server import service_wire
from agent_toolkit._agents_server.claude_channels import ChildWriteResult
from agent_toolkit._agents_server.claude_plugins import (
    RELOAD_TIMEOUT_RETRY_INTERVAL,
    ClaudePluginReloader,
    _PluginCleanupError,
    allow_plugin_reload,
)
from agent_toolkit._agents_server.claude_runtime import query_child_completion
from agent_toolkit._agents_server.service_io import Resource, Runtime
from agent_toolkit._agents_server.service_resources import sdk_event_codec
from agent_toolkit._agents_server.session_errors import DelegateBackendError

if TYPE_CHECKING:
    from agent_toolkit._agents_server.state import SessionState


class _PluginState(TypedDict):
    path: str | None
    pending: bool
    updated: bool
    cleanup_error: str | None


_PLUGIN_CHANGED = "agent_toolkit_inline_plugin_changed"
_LOG = logging.getLogger("agent-toolkit.agents-server.claude")
_USED_STREAM_EVENTS = frozenset({"message_start", "message_stop"})


def _is_used(message: Any) -> bool:
    """`ClaudeStream._consume_session_message`が読まない`StreamEvent`を外す。

    1件ごとに状態の保存・射影・応答確認が走り、別の世代が所有する会話ではそれぞれが接続になる。
    文字列の差分は1ターンのイベントの大半（2026-12-22の実測で364件中312件）を占める。  pyfltr: allow-comment
    """
    return type(message).__name__ != "StreamEvent" or message.event.get("type") in _USED_STREAM_EVENTS


class SdkResource:
    def __init__(self, resource: Resource) -> None:
        self.resource = resource
        self.decode_lock = asyncio.Lock()
        self._detached = False
        self._sequence = 0
        self._query = self
        self._pending: int | None = None
        self._finish_lock = asyncio.Lock()
        self._transport: Any = None
        self._disconnect_task: asyncio.Task[None] | None = None
        self._plugin_state: _PluginState | None = None
        self._plugin_retry_not_before = 0.0
        self._plugin_reload_supported = False

    @property
    def transferred(self) -> bool:
        return self._detached

    def pause(self) -> None:
        self._detached = True

    @classmethod
    def create(
        cls,
        runtime: Runtime,
        factory: Any,
        options: Any,
        close_io: Any = None,
        *,
        reloader: ClaudePluginReloader | None = None,
    ) -> SdkResource:
        commands: asyncio.Queue = asyncio.Queue()
        broker = runtime.broker
        codec = sdk_event_codec()
        identifier = ""
        owner_task = None

        def plugin_state(cleanup_error: str | None = None) -> _PluginState:
            assert reloader is not None
            root = reloader.plugin_path
            return {
                "path": str(root) if root is not None else None,
                "pending": reloader.pending,
                "updated": reloader.updated,
                "cleanup_error": cleanup_error,
            }

        async def owner() -> None:
            raw = factory(options)
            reader = None
            watcher = None
            observations: set[asyncio.Task[None]] = set()
            closed = False
            plugin_cleanup_error: str | None = None

            async def observe(result: asyncio.Future, arguments: dict) -> None:
                try:
                    result.set_result(await raw.get_context_usage(**arguments))
                except asyncio.CancelledError:
                    result.cancel()
                    raise
                except Exception as error:  # noqa: BLE001  # 失敗を要求のfutureへ伝える
                    result.set_exception(error)

            async def stop_observations() -> None:
                for observation in observations:
                    observation.cancel()
                await asyncio.gather(*observations, return_exceptions=True)

            async def read() -> None:
                try:
                    async for message in raw.receive_messages():
                        if not _is_used(message):
                            continue
                        await broker.emit(identifier, service_wire.claude_message(codec.encode(message)))
                    await broker.emit(identifier, service_wire.CLAUDE_END)
                except Exception as error:  # noqa: BLE001  # 読取の失敗を購読側へイベントとして伝える
                    await broker.emit(
                        identifier,
                        service_wire.claude_error(
                            str(error), backend_error=type(error).__module__.startswith("claude_agent_sdk")
                        ),
                    )

            async def watch_plugins() -> None:
                assert reloader is not None
                from claude_agent_sdk import SystemMessage

                while True:
                    await reloader.wait_for_change()
                    reloader.request_reload()
                    # 旧世代も読み取れるSDKイベントとして送り、既存のACKで未処理の位置を引き継ぐ。  # pyfltr: allow-comment
                    await broker.emit(identifier, service_wire.claude_message(codec.encode(SystemMessage(_PLUGIN_CHANGED, {}))))

            async def stop_reader_and_watcher() -> None:
                tasks = tuple(task for task in (reader, watcher) if task is not None)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

            try:
                while True:
                    name, arguments, result = await commands.get()
                    try:
                        if name == "shutdown":
                            await stop_observations()
                            await stop_reader_and_watcher()
                            if not closed:
                                await raw.disconnect()
                                closed = True
                            if close_io is not None:
                                await close_io()
                            result.set_result(None)
                            return
                        if name == "get_context_usage":
                            observation = asyncio.create_task(observe(result, arguments))
                            observations.add(observation)
                            observation.add_done_callback(observations.discard)
                            continue
                        if name == "plugin_state":
                            result.set_result(plugin_state(plugin_cleanup_error))
                            continue
                        if name == "plugin_reload":
                            assert reloader is not None
                            if plugin_cleanup_error is None:
                                try:
                                    await reloader.reload_pending(raw, arguments["session_id"])
                                except _PluginCleanupError as error:
                                    plugin_cleanup_error = str(error)
                            result.set_result(plugin_state(plugin_cleanup_error))
                            continue
                        # SDKの既存control request接続を、同じ所有taskで使う。
                        target = raw._query if name == "_send_control_request" else raw
                        if name == "query_child_completion":
                            value = list(await query_child_completion(raw, arguments["prompt"]))
                        else:
                            value = await getattr(target, name)(**arguments)
                        if name == "connect":
                            reader = asyncio.create_task(read())
                            if reloader is not None:
                                watcher = asyncio.create_task(watch_plugins())
                            process = getattr(getattr(raw, "_transport", None), "_process", None)
                            value = {"pid": getattr(process, "pid", None)}
                        result.set_result(value)
                    except Exception as error:  # noqa: BLE001  # 失敗を要求のfutureへ伝える
                        result.set_exception(error)
            finally:
                if not closed:
                    await stop_observations()
                    await stop_reader_and_watcher()
                    await raw.disconnect()

        async def invoke(name: str, arguments: dict) -> Any:
            nonlocal owner_task
            if name not in {
                "connect",
                "query",
                "query_child_completion",
                "interrupt",
                "get_context_usage",
                "reconnect_mcp_server",
                "_send_control_request",
                "plugin_state",
                "plugin_reload",
                "shutdown",
            }:
                raise ValueError("未対応のSDK操作です")
            if owner_task is None:
                owner_task = asyncio.create_task(owner())
            if owner_task.done():
                await owner_task
                raise RuntimeError("SDK接続は終了しています")
            result = asyncio.get_running_loop().create_future()
            await commands.put((name, arguments, result))
            await asyncio.wait((result, owner_task), return_when=asyncio.FIRST_COMPLETED)
            if not result.done():
                await owner_task
                raise RuntimeError("SDK操作の完了前に接続taskが終了しました")
            return await asyncio.shield(result)

        async def close() -> None:
            await invoke("shutdown", {})
            assert owner_task is not None
            await owner_task

        identifier = runtime.broker.register({"invoke": invoke, "close": close})
        client = cls(Resource(runtime, identifier, runtime.target))
        client._plugin_reload_supported = reloader is not None
        if reloader is not None:
            client._plugin_state = plugin_state()
        return client

    async def _call(self, name: str, **arguments: Any) -> Any:
        return await self.resource.operation("call", operation="invoke", arguments={"name": name, "arguments": arguments})

    async def connect(self, prompt: Any = None) -> None:
        metadata = await self._call("connect", prompt=prompt)
        self._transport = types.SimpleNamespace(_process=types.SimpleNamespace(pid=metadata["pid"]))

    async def query(self, prompt: Any, session_id: str = "default") -> None:
        await self._call("query", prompt=prompt, session_id=session_id)

    async def query_child_completion(self, prompt: str) -> ChildWriteResult:
        outcome, cause = await self._call("query_child_completion", prompt=prompt)
        return outcome, cause

    async def interrupt(self) -> None:
        await self._call("interrupt")

    async def get_context_usage(self) -> Any:
        return await self._call("get_context_usage")

    async def reconnect_mcp_server(self, server_name: str) -> None:
        await self._call("reconnect_mcp_server", server_name=server_name)

    async def _send_control_request(self, request: dict, timeout: float = 60) -> Any:
        return await self._call("_send_control_request", request=request, timeout=timeout)

    async def read_plugin_state(self) -> None:
        if self._plugin_reload_supported:
            self._plugin_state = await self._call("plugin_state")

    @property
    def plugin_path(self) -> Path | None:
        path = self._plugin_state["path"] if self._plugin_state is not None else None
        return Path(path) if path else None

    @property
    def updated(self) -> bool:
        return self._plugin_state is not None and self._plugin_state["updated"]

    def observe_plugin_change(self, message: Any) -> bool:
        if self._plugin_state is None or type(message).__name__ != "SystemMessage" or message.subtype != _PLUGIN_CHANGED:
            return False
        self._plugin_state["pending"] = True
        self._plugin_retry_not_before = 0.0
        return True

    def wants_reload(self, session: SessionState | None) -> bool:
        state = self._plugin_state
        if state is None or session is None:
            return False
        if state["cleanup_error"]:
            return True
        return (
            state["pending"]
            and allow_plugin_reload(session)
            and asyncio.get_running_loop().time() >= self._plugin_retry_not_before
        )

    async def reload_if_idle(self, _client: Any, session: SessionState | None) -> None:
        if self._plugin_state is None or session is None:
            return
        if error := self._plugin_state["cleanup_error"]:
            raise _PluginCleanupError(error)
        if not self._plugin_state["pending"] or not allow_plugin_reload(session):
            return
        try:
            self._plugin_state = await self._call("plugin_reload", session_id=session.session_id)
        except OSError, EOFError, RuntimeError:
            # 元資源だけがpendingを消費する。次は元資源に尋ね、処理済みなら状態だけを受け取る。  # pyfltr: allow-comment
            _LOG.exception(
                "claude_plugin_reload_failed session_id=%s。元のSDK資源から結果を取得できません。"
                "元の世代の診断と同じ会話の状態を確認し、結果が不明な間は適用済みとみなさないでください",
                session.session_id,
            )
            return
        if error := self._plugin_state["cleanup_error"]:
            raise _PluginCleanupError(error)
        if self._plugin_state["pending"]:
            # 元資源が時間切れで保留を戻した。元資源の再試行の間隔と同じだけ、尋ね直しを控える。  # pyfltr: allow-comment
            self._plugin_retry_not_before = asyncio.get_running_loop().time() + RELOAD_TIMEOUT_RETRY_INTERVAL

    async def finish_message(self, session_id: str | None = None) -> None:
        async with self._finish_lock:
            if self._pending is None:
                return
            try:
                runtime = self.resource.runtime
                # 1通が変えるのはそのsessionの状態だけで、全sessionの保存は主スレッドを占める。  # pyfltr: allow-comment
                if session_id is not None and runtime.save_sessions is not None:
                    await runtime.save_sessions({session_id})
                else:
                    await runtime.save()
                await self.resource.operation("acknowledge", sequence=self._pending)
                self._sequence = self._pending
            finally:
                self._pending = None
                self.decode_lock.release()

    async def receive_messages(self):
        codec = sdk_event_codec()
        while not self._detached:
            events = await self.resource.operation("events", after_sequence=self._sequence, wait=30)
            for event in events:
                await self.decode_lock.acquire()
                try:
                    if self._detached:
                        return
                    payload: service_wire.ClaudeEvent = event["payload"]
                    if "error" in payload or "end" in payload:
                        await self.resource.runtime.save()
                        await self.resource.operation("acknowledge", sequence=event["sequence"])
                        self._sequence = event["sequence"]
                    if "error" in payload:
                        if payload.get("backend_error"):
                            raise DelegateBackendError(payload["error"])
                        raise RuntimeError(payload["error"])
                    if "end" in payload:
                        return
                    message = codec.decode(payload["message"])
                    self._pending = event["sequence"]
                finally:
                    if self._pending is None:
                        self.decode_lock.release()
                try:
                    yield message
                    await self.finish_message()
                finally:
                    async with self._finish_lock:
                        if self._pending is not None:
                            self._pending = None
                            self.decode_lock.release()

    async def detach(self) -> dict:
        self.pause()
        async with self.decode_lock:
            self._detached = True
            process = getattr(self._transport, "_process", None)
            return {
                **self.resource.descriptor(),
                "sequence": self._sequence,
                "pid": getattr(process, "pid", None),
                "plugin_reload": self._plugin_reload_supported,
            }

    @classmethod
    def attach(cls, runtime: Runtime, descriptor: dict) -> SdkResource:
        client = cls(Resource.attach(runtime, descriptor))
        client._sequence = descriptor["sequence"]
        client._transport = types.SimpleNamespace(_process=types.SimpleNamespace(pid=descriptor.get("pid")))
        client._plugin_reload_supported = descriptor.get("plugin_reload", False)
        return client

    async def disconnect(self) -> None:
        """元世代での解放と破棄を1つの処理で行い、待つ側が取り消されても破棄まで完走させる。  pyfltr: allow-comment

        切断の待ちを打ち切ると、元世代の解放だけが進んで未確認のイベントを持つ資源が残り、
        破棄が届かないため元世代が終了できなくなる（2026-12-07、euryaleの隔離領域の旧世代2つ）。
        """
        task = self._disconnect_task
        if task is None or task.done() and (task.cancelled() or task.exception() is not None):
            task = self._disconnect_task = asyncio.create_task(self._release())
        await asyncio.shield(task)

    async def _release(self) -> None:
        await self.resource.operation("release")
        await self.resource.operation("discard")
