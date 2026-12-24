"""Codex App ServerとのJSON-RPC通信を担当する。

App Serverのwire protocolはJSON-RPC 2.0に準拠するが、stdioの各行では
``jsonrpc``フィールドを省略できる（OpenAI公式資料）。この実装では送信時に
``jsonrpc``を省略し、受信時は存在していても受理する。

公式資料: https://developers.openai.com/codex/app-server
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import threading
import time
import typing
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from agent_toolkit._agents_server import child_environment, codex_quota, lifetime
from agent_toolkit._agents_server import plugin_root as plugin_roots
from agent_toolkit._agents_server import state as shared_state
from agent_toolkit._agents_server.codex_mcp_recovery import McpRecovery
from agent_toolkit._agents_server.codex_protocol import (
    AppServerError,
    JsonRpcResponseError,
    RequestNotSentError,
    ResourceReleaseError,
    TurnStartNotSentError,
    _as_text,
)
from agent_toolkit._agents_server.file_operations import finish_task, run_file_operation
from agent_toolkit._agents_server.session_errors import SessionInitializationTimeoutError
from agent_toolkit._agents_server.state import LaunchKind, local_now
from agent_toolkit._atk import codex_connection, config_resolution
from agent_toolkit._common import (
    connection_limit,
    plugin_environment,
    process_scan,
    process_tree,
    storage_locations,
    windows_job,
)
from agent_toolkit._common import delegated_session as _delegated_session
from agent_toolkit._common.diagnostic_redaction import DiagnosticTail

if typing.TYPE_CHECKING:
    import psutil


_LOG = logging.getLogger("agent-toolkit.agents-server.codex")


APP_SERVER_COMMAND = ("codex", "app-server", "--stdio", "-c", "thread_unload_delay_secs=0")


# Codexホストでは親の作業ディレクトリがバージョンごとのプラグインキャッシュとなり、
# plugin更新で消失すると生存中のApp Serverが設定を読み込めないため継承しない。
def app_server_working_directory() -> str:
    return str(storage_locations.home())


APP_SERVER_STREAM_LIMIT_BYTES = 8 * 1024 * 1024
APP_SERVER_STDERR_LIMIT_CHARS = 4000
APP_SERVER_EXIT_DIAGNOSTIC_TIMEOUT = 1.0
RESPONSE_TIMEOUT = 120.0
"""応答を待つ上限。App Serverはturnの完了を待たずに答えるため、これを超えたら動かなくなったとみなす。  pyfltr: allow-comment"""


class JsonRpcProcess:
    _close_task: asyncio.Task[list[str]] | None = None

    async def __aenter__(self) -> typing.Self:
        return self

    async def __aexit__(self, *_exception: object) -> None:
        residual = await self.close()
        if residual:
            raise ResourceReleaseError("unassigned", residual)

    def __init__(
        self,
        on_notification: Callable[[dict[str, Any]], Awaitable[None]],
        on_server_request: Callable[[dict[str, Any]], Awaitable[None]],
        on_failure: Callable[[BaseException], Awaitable[None]] | None = None,
        *,
        root_session_id: str | None = None,
        launch_kind: LaunchKind | None = None,
        handoff_prompt: str = "",
    ) -> None:
        self._on_notification = on_notification
        self._on_server_request = on_server_request
        self._on_failure = on_failure
        self._root_session_id = root_session_id
        self._launch_kind = launch_kind
        self._handoff_prompt = handoff_prompt
        self._working_directory = app_server_working_directory()
        self.process: asyncio.subprocess.Process | None = None
        self.parent_environment: Mapping[str, str] | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._quota_reads: dict[int, list[codex_quota.Position]] = {}
        self._quota_commit = threading.Lock()
        self._quota_generation = 0
        self._quota_sequence = 0
        self.quota_notification_position: codex_quota.Position | None = None
        self.quota_binding: codex_quota.Binding | None = None
        self.quota_retry_task: asyncio.Task[None] | None = None
        self.mcp_recovery = McpRecovery()
        self.quota_pending: deque[codex_quota.Notification] = deque(maxlen=256)
        self._next_id = 1
        self._write_lock = asyncio.Lock()
        self._closed = False
        self._reader_failure: BaseException | None = None
        self._failure_task: asyncio.Task[None] | None = None
        self._stderr = DiagnosticTail(APP_SERVER_STDERR_LIMIT_CHARS, unit="chars")
        self._initialization_stage = "created"
        self._received_message_types: dict[str, int] = {}
        self._residual: list[psutil.Process] = []
        # 生成の停止を確認できなかった前回の停止の理由と、その停止が所有した対象。再closeで同じ対象から回収を再試行する。
        self._unresolved: list[str] = []
        self._owned: list[psutil.Process] = []
        self._job: windows_job.WindowsJob | None = None

    def initialization_diagnostic(self) -> dict[str, Any]:
        process = self.process
        return {
            "stage": self._initialization_stage,
            "received_message_types": dict(sorted(self._received_message_types.items())),
            "child_pid": None if process is None else process.pid,
            "stderr": self._stderr.excerpt().text.strip(),
        }

    def diagnostic(self) -> dict[str, Any]:
        return {
            "reader_failure": None if self._reader_failure is None else str(self._reader_failure),
            "received_message_types": dict(sorted(self._received_message_types.items())),
        }

    async def start(self) -> None:
        if self.process is not None:
            return
        self._initialization_stage = "starting_process"
        try:
            environment = plugin_environment.cli_environment(plugin_roots.SERVER_PLUGIN_ROOT, child_environment.inherited())
            if connection_limit.current() == ("codex", "subscription"):
                environment = codex_connection.subscription_environment(environment)
            environment.pop(_delegated_session.DELEGATED_SESSION_ENV, None)

            environment.pop(_delegated_session.LAUNCH_KIND_ENV, None)
            environment[_delegated_session.PLUGIN_ROOT_ENV] = str(plugin_roots.SERVER_PLUGIN_ROOT)
            if self._launch_kind is not None:
                environment[_delegated_session.LAUNCH_KIND_ENV] = self._launch_kind
            environment.pop(_delegated_session.HANDOFF_PATH_ENV, None)
            environment.pop(_delegated_session.SLOT_PRIORITY_ENV, None)
            environment.update(_delegated_session.launch_environment(self._handoff_prompt))
            owner_session_id = self._root_session_id
            if owner_session_id is not None:
                environment[_delegated_session.OWNER_SESSION_ENV] = owner_session_id
            self.parent_environment = environment
            creation_options: dict[str, Any] = {}
            if sys.platform == "win32":
                self._job = windows_job.WindowsJob()
                creation_options["creationflags"] = windows_job.CREATE_SUSPENDED

            self.process = await asyncio.create_subprocess_exec(
                *APP_SERVER_COMMAND,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=APP_SERVER_STREAM_LIMIT_BYTES,
                cwd=self._working_directory,
                env=environment,
                **creation_options,
            )
            if self._job is not None:
                transport = typing.cast(Any, self.process)._transport  # noqa: SLF001
                owned_process = transport.get_extra_info("subprocess")
                handle = int(owned_process._handle)  # noqa: SLF001
                await run_file_operation(self._job.assign_suspended, handle, self.process.pid)
        except OSError as exc:
            await self.close()
            _LOG.exception("Codex App Serverを起動できません: command=%s", " ".join(APP_SERVER_COMMAND))
            raise AppServerError(f"failed to start {' '.join(APP_SERVER_COMMAND)}: {exc}") from exc
        except BaseException:
            await self.close()
            raise
        _LOG.info(
            "Codex App Serverを起動しました: command=%s cwd=%s pid=%s",
            " ".join(APP_SERVER_COMMAND),
            self._working_directory,
            self.process.pid,
        )
        with config_resolution.payg_mode_scope("all"):
            self._reader_task = asyncio.create_task(self._read_stdout())
            self._stderr_task = asyncio.create_task(self._read_stderr())
        self._initialization_stage = "process_started"
        _LOG.info("Codex App Server初期化段階: %s", self.initialization_diagnostic())
        try:
            # 子プロセスが応答を返さないまま生存する場合、読取taskが失敗してもリクエストの応答futureは解消しない。
            async with asyncio.timeout(shared_state.SESSION_INITIALIZATION_TIMEOUT):
                self._initialization_stage = "initialize_requested"
                initialize_result = await self.request(
                    "initialize",
                    {
                        "clientInfo": {"name": "agent-toolkit-codex-app-server", "version": "1.0"},
                        "capabilities": {"experimentalApi": True},
                    },
                )
                self._initialization_stage = "initialize_received"
                _LOG.info("Codex App Serverのinitialize応答を受信しました: keys=%s", sorted(initialize_result))
                await self.notify("initialized", {})
                self._initialization_stage = "initialized_sent"
                _LOG.info("Codex App Server初期化完了: %s", self.initialization_diagnostic())
        except TimeoutError as exc:
            diagnostic = self.initialization_diagnostic()
            _LOG.error("Codex App Server初期化timeout: diagnostic=%s", diagnostic)
            await self.close()
            raise SessionInitializationTimeoutError(
                f"Codex App Server did not complete initialize within {shared_state.SESSION_INITIALIZATION_TIMEOUT:.0f}s: "
                f"command={' '.join(APP_SERVER_COMMAND)}; diagnostic={diagnostic}"
            ) from exc
        except BaseException as exc:
            _LOG.error(
                "Codex App Server初期化失敗: exception_type=%s exception=%s diagnostic=%s",
                type(exc).__name__,
                exc,
                self.initialization_diagnostic(),
            )
            await self.close()
            raise

    def _quota_position(self) -> codex_quota.Position:
        return codex_quota.Position(self._quota_generation, self._quota_sequence, time.time())

    @property
    def quota_generation(self) -> int:
        return self._quota_generation

    async def record_allocation(self, generation: int, observation: str) -> None:
        def save() -> None:
            from agent_toolkit._common import usage_allocation, usage_observation, usage_settings

            @contextlib.contextmanager
            def guard() -> typing.Generator[bool]:
                with self._quota_commit:
                    yield self._quota_generation == generation

            store = usage_allocation.Store(usage_observation.state_dir(), f"local:{usage_settings.context_id()}")
            store.record_observation(usage_allocation.Observation.model_validate_json(observation), commit_guard=guard)

        await run_file_operation(save)

    async def request_quota(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        on_sent: Callable[[], None] | None = None,
        on_sent_async: Callable[[], Awaitable[None]] | None = None,
    ) -> codex_quota.Read:
        stamps: list[codex_quota.Position] = []
        result = await self.request(method, params, on_sent=on_sent, on_sent_async=on_sent_async, quota_stamps=stamps)
        return codex_quota.Read(result, *stamps)

    async def request_reset(
        self,
        method: str,
        params: dict[str, Any],
        *,
        generation: int,
        on_sent: Callable[[], None] | None = None,
        on_sent_async: Callable[[], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        @contextlib.contextmanager
        def same_generation() -> typing.Generator[None]:
            if self._quota_generation != generation:
                raise AppServerError("送出直前にCodexアカウントが切り替わった")
            yield

        return await self.request(method, params, on_sent=on_sent, on_sent_async=on_sent_async, before_send=same_generation)

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        on_sent: Callable[[], None] | None = None,
        on_sent_async: Callable[[], Awaitable[None]] | None = None,
        before_send: Callable[[], contextlib.AbstractContextManager[None]] | None = None,
        quota_stamps: list[codex_quota.Position] | None = None,
    ) -> dict[str, Any]:
        error_type = TurnStartNotSentError if method == "turn/start" else RequestNotSentError
        if self.process is None or self.process.stdin is None:
            raise error_type("Codex App Server is not running")
        if self._closed or self._reader_failure is not None:
            raise error_type("Codex App Server client is closed")
        request_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[request_id] = future
        if quota_stamps is not None:
            quota_stamps.append(self._quota_position())
            self._quota_reads[request_id] = quota_stamps
        try:
            message = {"id": request_id, "method": method, "params": params if params is not None else {}}
            if before_send is None:
                await self._send(message)
            else:
                await self._send(message, before_send=before_send)
            if on_sent is not None:
                on_sent()
            if on_sent_async is not None:
                await on_sent_async()
            try:
                async with asyncio.timeout(RESPONSE_TIMEOUT):
                    response = await future
            except TimeoutError:
                raise self.stop_unresponsive(f"{method}に{RESPONSE_TIMEOUT:.0f}秒答えない") from None
        finally:
            self._pending.pop(request_id, None)
            if quota_stamps is not None:
                self._quota_reads.pop(request_id, None)
        if "error" in response:
            error = response.get("error")
            if isinstance(error, dict):
                message = _as_text(error.get("message")) or "JSON-RPC request failed"
                raise JsonRpcResponseError(method, error.get("code"), message, error.get("data"))
            message = "JSON-RPC request failed"
            raise JsonRpcResponseError(method, None, message)
        result = response.get("result", {})
        return result if isinstance(result, dict) else {}

    def stop_unresponsive(self, reason: str) -> AppServerError:
        """動いたまま答えないApp Serverを、出力が途切れた時と同じ経路で止めて失敗を知らせる。  pyfltr: allow-comment"""
        failure = AppServerError(f"Codex App Serverが{reason}")
        if self._reader_failure is None and not self._closed:
            _LOG.error("%s。停止する: pid=%s", failure, self.process.pid if self.process is not None else None)
            self._reader_failure = failure
            self._failure_task = asyncio.create_task(self._finish_read_failure(failure))
        return failure

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        await self._send({"method": method, "params": params or {}})

    async def _send(
        self, message: dict[str, Any], *, before_send: Callable[[], contextlib.AbstractContextManager[None]] | None = None
    ) -> None:
        error_type = TurnStartNotSentError if message.get("method") == "turn/start" else RequestNotSentError
        if self.process is None or self.process.stdin is None or self._closed:
            raise error_type("Codex App Server stdin is unavailable")
        async with self._write_lock:
            try:
                with before_send() if before_send is not None else contextlib.nullcontext():
                    if self._closed or self._reader_failure is not None:
                        raise error_type("Codex App Server client is closed")
                    try:
                        encoded = (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                    except (TypeError, ValueError) as exc:
                        if error_type is not TurnStartNotSentError:
                            raise
                        raise TurnStartNotSentError("turn/start could not be encoded") from exc
                    self.process.stdin.write(encoded)
                await self.process.stdin.drain()
            except (BrokenPipeError, ConnectionError) as exc:
                diagnostic = self.initialization_diagnostic()
                _LOG.error(
                    "Codex App Serverへの書込失敗: exception_type=%s exception=%s diagnostic=%s",
                    type(exc).__name__,
                    exc,
                    diagnostic,
                )
                exit_diagnostic = await self._exit_diagnostic()
                raise AppServerError(
                    f"failed to write to Codex App Server: {exc}; {exit_diagnostic}; diagnostic={diagnostic}"
                ) from exc

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def reader_failure(self) -> BaseException | None:
        """Stdout readerが検出した失敗を返す。"""
        return self._reader_failure

    async def send(self, message: dict[str, Any]) -> None:
        await self._send(message)

    async def _read_stdout(self) -> None:
        """固定長のchunkを蓄積して改行ごとにJSON-RPC recordへ復元し、1 recordの長さに上限を置かない。  pyfltr: allow-comment

        `StreamReader.readline()`のlimitを大きくする案は、その値を超えたplanやdiffの応答でreaderを止めるため採らない。
        無制限に一度で読む案も、backpressureとメモリー使用量を有界にできないため採らない。
        """
        assert self.process is not None and self.process.stdout is not None
        buffer = bytearray()
        try:
            while True:
                chunk = await self.process.stdout.read(APP_SERVER_STREAM_LIMIT_BYTES)
                if not chunk:
                    if buffer:
                        await self._dispatch_stdout_line(bytes(buffer))
                    error = await self._stdout_closed_error()
                    _LOG.error("%s", error)
                    raise error
                buffer.extend(chunk)
                while (newline_index := buffer.find(b"\n")) >= 0:
                    raw_line = bytes(buffer[:newline_index])
                    del buffer[: newline_index + 1]
                    await self._dispatch_stdout_line(raw_line)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001  # 読取taskの境界。失敗を保持して停止処理へ渡す
            self._reader_failure = exc
            self._failure_task = asyncio.create_task(self._finish_read_failure(exc))

    async def _finish_read_failure(self, exc: BaseException) -> None:
        """読取taskの外で停止を待ち、停止を確かめられなければ失敗報告にその理由を含める。"""
        try:
            residual = await self.close()
        except Exception as error:  # noqa: BLE001  # 停止の失敗を記録し、報告へ含める
            _LOG.exception("出力を読めなくなったCodex App Serverを停止できません")
            residual = [f"停止処理の失敗: {error!r}"]
        reported = exc if not residual else AppServerError(f"{exc}; App Serverの停止を確認できない対象: {'; '.join(residual)}")
        self._release_pending(AppServerError(str(reported)))
        if self._on_failure is not None:
            with contextlib.suppress(Exception):
                await self._on_failure(reported)

    async def _dispatch_stdout_line(self, raw_line: bytes) -> None:
        try:
            message = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AppServerError(f"invalid Codex App Server JSON line: {exc}") from exc
        if not isinstance(message, dict):
            return
        if "id" in message and ("result" in message or "error" in message):
            message_type = "response"
        elif "id" in message and isinstance(message.get("method"), str):
            message_type = "server_request"
        else:
            message_type = str(message.get("method", "notification"))
        self._received_message_types[message_type] = self._received_message_types.get(message_type, 0) + 1
        self._quota_sequence += 1
        if "id" in message and ("result" in message or "error" in message):
            request_id = message.get("id")
            if not isinstance(request_id, int):
                return
            future = self._pending.get(request_id)
            if future is not None and not future.done():
                if (stamps := self._quota_reads.get(request_id)) is not None:
                    stamps.append(self._quota_position())
                future.set_result(message)
            return
        if "id" in message and isinstance(message.get("method"), str):
            await self._on_server_request(message)
            return
        if isinstance(message.get("method"), str):
            if message_type in codex_quota.ACCOUNT_CHANGED:
                with self._quota_commit:
                    self._quota_generation += 1
                    self.quota_binding = None
            if message_type in codex_quota.ACCOUNT_CHANGED or message_type == codex_quota.QUOTA_NOTIFICATION:
                self.quota_notification_position = self._quota_position()
                try:
                    await self._on_notification(message)
                finally:
                    self.quota_notification_position = None
            else:
                await self._on_notification(message)

    async def _read_stderr(self) -> None:
        assert self.process is not None and self.process.stderr is not None
        try:
            while True:
                line = await self.process.stderr.readline()
                if not line:
                    return
                text = line.decode("utf-8", errors="replace")
                self._stderr.feed(text)
                print(
                    text,
                    end="",
                    file=sys.stderr,
                    flush=True,
                )
        except OSError as exc:
            _LOG.debug("Codex App Server stderrの読取を終了しました: %s", exc)

    async def _stdout_closed_error(self) -> AppServerError:
        return AppServerError(f"Codex App Server stdout closed: {await self._exit_diagnostic()}")

    async def _exit_diagnostic(self) -> str:
        """子の終了と標準エラーを上限まで待ち、起動コマンド・終了コード・標準エラーの診断を返す。  pyfltr: allow-comment"""
        assert self.process is not None
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(
                self.process.wait(),
                timeout=APP_SERVER_EXIT_DIAGNOSTIC_TIMEOUT,
            )
        stderr_task = self._stderr_task
        if stderr_task is not None and stderr_task is not asyncio.current_task():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(
                    asyncio.shield(stderr_task),
                    timeout=APP_SERVER_EXIT_DIAGNOSTIC_TIMEOUT,
                )

        command = " ".join(APP_SERVER_COMMAND)
        message = f"command={command}; returncode={self.process.returncode}"
        stderr = self._stderr.excerpt().text.strip()
        if stderr:
            message = f"{message}; stderr={stderr}"
        return message

    async def close(self) -> list[str]:
        """自身が起動した子プロセスと、その子孫プロセスを終了し、関連taskを回収する。

        対象は自身が起動したプロセスからの子孫関係だけで特定する。
        戻り値は資源を保持したまま残った対象（App Server自身を含む）と、生成の停止を確認できなかった理由の記述であり、
        空なら所有を確認できた対象はすべて終了している。
        POSIXで一時停止できなかった対象が終了前に起動した子は辿れないため、再closeで所有対象を回収した後は
        確認できないまま解放へ進み、その可能性を残存診断へ記録する（`_common/process_tree.py`の保証境界）。
        残った対象は保持し、同じ接続への再度の`close`で回収を再試行する。
        """
        task = self._close_task
        if task is None or task.done() and (task.cancelled() or task.exception() is not None or task.result()):
            task = self._close_task = asyncio.create_task(self._close())
        return await finish_task(task)

    async def _close(self) -> list[str]:
        if self._closed and self.process is None and self._job is None and not self._residual and not self._unresolved:
            return []
        process = self.process
        reclaimed = False
        job_reclamation = self._job is not None
        diagnostic_targets = [] if process is None else [process.pid]
        if sys.platform == "win32":
            _LOG.info(
                "Codex App Server終了要求前: at=%s observer_pid=%s owned=%s",
                local_now(),
                os.getpid(),
                await run_file_operation(lambda: [process_scan.identity(pid) for pid in diagnostic_targets]),
            )
        if not self._closed:
            self._closed = True
            reader = self._reader_task
            self._reader_task = None
            tasks = tuple(task for task in (reader, self._stderr_task) if task is not None)
            self._stderr_task = None
            for task in tasks:
                if not task.done():
                    task.cancel()
            # App Serverと子孫の生成を止めてから終了させる。終了要求前の1回の列挙だけを回収すると、
            # その直後に起動した孫が漏れ、Windowsではcodex-homeを保持したまま残った。
            if self._job is None and process is not None and process.returncode is None:
                result = await asyncio.to_thread(process_tree.stop_tree_by_pid, process.pid)
                if result is not None:
                    reclaimed = True
                    self._residual = [item for item in result.residual if item.pid != process.pid]
                    self._unresolved = result.unresolved_descriptions()
                    self._owned = result.targets
                    diagnostic_targets += [item.pid for item in result.targets if item.pid != process.pid]
        else:
            tasks = ()
        if self._job is not None:
            try:
                await run_file_operation(self._job.terminate)
                await run_file_operation(self._job.close)
            except OSError as error:
                # Jobの所有を保ち、失敗とActiveProcesses未確認を成功へ変換しない。
                self._unresolved = [f"Windows Jobの終了を確認できない: {error}"]
            else:
                self._job = None
                self._unresolved = []
            reclaimed = True
        if process is not None:
            with contextlib.suppress(OSError, ProcessLookupError):
                if process.returncode is None:
                    process.terminate()
            if process.returncode is None:
                with contextlib.suppress(asyncio.TimeoutError):
                    await lifetime.wait_for_shutdown((asyncio.create_task(process.wait()),), timeout=5)
            if process.returncode is None:
                with contextlib.suppress(OSError, ProcessLookupError):
                    process.kill()
                with contextlib.suppress(asyncio.TimeoutError):
                    await lifetime.wait_for_shutdown((asyncio.create_task(process.wait()),), timeout=5)
        if tasks:
            await lifetime.wait_for_shutdown(tasks)
        if process is not None:
            if process.returncode is not None:
                await process_tree.close_pipes(process)
            _LOG.info("Codex App Serverを終了しました: returncode=%s", process.returncode)
        if not job_reclamation and not reclaimed and self._unresolved:
            retry = await asyncio.to_thread(process_tree.stop_tree, None, known=[*self._owned, *self._residual])
            self._residual = retry.residual
            if sys.platform != "win32" and not retry.unresolved:
                # POSIXでは親を失った子がinitへ付け替わり、再試行の列挙でも見つけられない（保証境界）。
                # 未確定を保持し続けると解放もサーバーの停止も完了しないため、再試行で所有対象を回収した後は
                # 解放へ進み、確認できないまま残る可能性を残存診断へ記録して観測できるようにする。
                process_tree.log_residual(
                    [f"再試行でも確認できない: {reason}" for reason in self._unresolved],
                    context="codex app-server retry",
                    retryable=False,
                )
            self._unresolved = retry.unresolved_descriptions()
            self._owned = retry.targets
        elif not reclaimed:
            self._residual = await asyncio.to_thread(process_tree.reclaim_processes, self._residual)
        if sys.platform == "win32":
            _LOG.info(
                "Codex App Server終了確認後: at=%s observer_pid=%s app_server_pid=%s returncode=%s owned=%s",
                local_now(),
                os.getpid(),
                None if process is None else process.pid,
                None if process is None else process.returncode,
                await run_file_operation(lambda: [process_scan.identity(pid) for pid in diagnostic_targets]),
            )
        residual = [process_tree.describe(item) for item in self._residual] + self._unresolved
        if process is not None and process.returncode is not None:
            self.process = None
        elif process is not None:
            residual.insert(0, f"{process.pid}: {' '.join(APP_SERVER_COMMAND)}")
        process_tree.log_residual(residual, context="codex app-server")
        if self._reader_failure is None:
            self._release_pending(AppServerError("Codex App Server client closed"))
        return residual

    def _release_pending(self, error: AppServerError) -> None:
        for future in tuple(self._pending.values()):
            if not future.done():
                future.set_exception(error)
        self._pending.clear()
