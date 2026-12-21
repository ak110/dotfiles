from __future__ import annotations

# 同じservice内のManager・writer・backendを、所有移譲の単一境界で協調させる。
import asyncio
import contextlib
import dataclasses
import logging
import pathlib
import weakref
from collections.abc import AsyncGenerator, Callable
from typing import Any, cast

import psutil

from agent_toolkit._agents_server import (
    logging_config,
    resume_waits,
    service_io,
    service_move_pacing,
    service_rpc,
    service_transport,
    service_turns,
)
from agent_toolkit._agents_server.service_acceptance import ServiceAcceptance
from agent_toolkit._agents_server.service_adoption import ServiceAdoption
from agent_toolkit._agents_server.service_context import Conversation, ServiceManagers
from agent_toolkit._agents_server.service_generations import GenerationRegistry, service_types
from agent_toolkit._agents_server.service_move_source import MoveSource
from agent_toolkit._agents_server.service_projection import ProjectionHub
from agent_toolkit._agents_server.service_registry import RegistryForwarder, restore_generation
from agent_toolkit._agents_server.service_resource_reaper import ResourceReaper
from agent_toolkit._agents_server.service_session_control import ServiceSessionControl, _caller_payload
from agent_toolkit._agents_server.service_start_requests import StartRequests
from agent_toolkit._common import agents_generation_index, next_action, process_scan

_LOG = logging.getLogger("agent-toolkit.agents-server.service")


_PUBLISHER_PROBE_SECONDS = 1.0

# pyfltr: allow-comment 旧世代が受理済みの新turnの終了を待って受付を静止する上限。超えたら準備を取り消す。
# 静止の待ちの間は後続の起動も待つため、通常の起動・接続の待ち時間を超えない値にする。  pyfltr: allow-comment
_FREEZE_SECONDS = 20.0


@dataclasses.dataclass
class _Update:
    publisher: dict
    frozen: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    aborted: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    expired: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    committed: asyncio.Future[dict] = dataclasses.field(default_factory=lambda: asyncio.get_running_loop().create_future())
    released: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)


class ServiceCoordinator(ServiceAcceptance, ServiceSessionControl, ServiceAdoption):
    def __init__(
        self,
        target: dict,
        directory: pathlib.Path,
        managers: ServiceManagers,
        projections: ProjectionHub,
        registrations: RegistryForwarder,
    ) -> None:
        self.target = target
        self.generation = target["generation"]
        self.directory = directory
        self.managers = managers
        self.projections = projections
        self.registrations = registrations
        self.registry = GenerationRegistry(directory)
        self.start_requests = StartRequests(directory, target["process"])
        self.gate = service_turns.TurnGate(self.generation, cast("service_types.TurnTarget", target))
        self._ended: dict[str, tuple[int, str | None]] = {}
        self._ended_sdk_clients: dict[str, Any] = {}
        self._moving: dict[str, asyncio.Task[dict]] = {}
        self._move_backoff: dict[str, service_move_pacing.MoveBackoff] = {}
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._force_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._updates: dict[str, _Update] = {}
        self._runtime: service_io.Runtime | None = None
        self._publish_lock = asyncio.Lock()
        self._incoming: dict[str, dict] = {}
        self._received: dict[str, tuple[str, dict]] = {}
        self._uncertain: dict[str, str] = {}
        self._pending_restores: dict[str, MoveSource] = {}
        self._contexts: set[str] = set()
        self._pending_adoptions: dict[str, dict] = {}
        self._reaper: ResourceReaper | None = None
        self._supervisors: set[asyncio.Task[None]] = set()
        self._discovery_written = False
        self._accepted = False
        self.retire_requested = False
        self.mcp_connections: Callable[[], int] = lambda: 0
        self._attached: dict[str, set[object]] = {}
        self.managers.before_controls = self.tick
        self.managers.foreign_sessions = self._foreign_sessions
        self.managers.owner_release = self._owner_release
        self.managers.terminal_release = self._release_unheld_terminal

    def bind_runtime(self, runtime: service_io.Runtime) -> service_io.Runtime:
        self._runtime = dataclasses.replace(
            runtime,
            boundary=self.boundary,
            started=self.started,
            gate=self.gate,
            input_scope=self.input_scope,
        )
        return self._runtime

    def started(self, session: Any) -> None:
        self._ended.pop(session.session_id, None)
        self._ended_sdk_clients.pop(session.session_id, None)

    @contextlib.asynccontextmanager
    async def input_scope(self, session: Any) -> AsyncGenerator[bool]:
        found = self._conversation(session.session_id)
        backend: Any = None if found is None else found[1].manager._backends.get(session.engine)
        client = self._client(backend, session.session_id)
        resource = getattr(client, "resource", None)
        if (
            resource is None
            or resource.origin.get("process") == self.target["process"]
            or not self._ended_turn(session)
            or resume_waits.has_pending_auto_resume_targets(session)
        ):
            yield False
            return
        child = self.managers.conversations.get(session.session_id)
        if child is not None:
            # 通常のreleaseが旧CLIを閉じる間も、その子会話の保存と未回収結果を保持する。
            child.active += 1
        try:
            await backend.release_session(session)
            self.started(session)
            yield True
        finally:
            if child is not None:
                identity = session.executor_process
                if identity is not None and identity.exists():
                    child.hosts = {identity.pid: identity}
                    child.caller = dataclasses.replace(child.caller, host_process=dataclasses.asdict(identity))
                    child.manager._caller_context = child.caller
                child.active -= 1

    def _handover_holdings(self, *, working_only: bool = False) -> list[str]:
        conversations = [
            item for item in self.managers.conversations.values() if not working_only or self.managers.holds_work(item)
        ]
        held = []
        if conversations:
            connected = sum(1 for item in conversations if item.connections)
            held.append(f"会話{len(conversations)}件（接続中{connected}件）")
        if self._runtime is None:
            held.append("起動処理中")
        elif resources := set(self._runtime.broker._resources) - (self._idle_resources() if working_only else set()):
            held.append(f"移管か回収を待つ資源{len(resources)}件")
        if self._incoming or self._pending_adoptions:
            held.append(f"取り込み中の担当{len(self._incoming) + len(self._pending_adoptions)}件")
        if self.start_requests.tasks:
            held.append(f"処理中の起動要求{len(self.start_requests.tasks)}件")
        return held

    def _idle_resources(self) -> set[str]:
        """作業を持たない会話の担当と、turnが終わった担当だけが参照する、この世代の資源を返す。  pyfltr: allow-comment

        終了要求ではこれらを保持に数えず、終了時に`release_idle_resources`で閉じる。
        どの担当からも参照されない資源は、移管の途中にあり得るため含めない。
        """
        assert self._runtime is not None
        working_sessions = set()
        idle = set()
        for conversation in self.managers.conversations.values():
            if self.managers.holds_work(conversation):
                working_sessions.update(conversation.manager.sessions)
                continue
            idle.update(_client_resources(conversation))
        idle.update(
            _resource_identifier(client)
            for identifier, client in self._ended_sdk_clients.items()
            if identifier not in working_sessions
        )
        broker = self._runtime.broker
        return {
            identifier
            for identifier, resource in broker._resources.items()
            if identifier in idle
            and resource["owner"] == broker.owner_identity
            and not resource["inflight"]
            and not resource["moving"]
            and not resource["closing"]
        }

    async def release_idle_resources(self) -> None:
        """終了要求で終える世代で、作業を持たない担当の資源（担当のCLI）を閉じる。  pyfltr: allow-comment"""
        if self._runtime is None:
            return
        broker = self._runtime.broker
        failed = []
        for identifier in self._idle_resources():
            try:
                await broker.reclaim(identifier, broker.owner_identity)
            except Exception:  # noqa: BLE001  # 閉じられない資源があっても残りの資源を閉じる
                _LOG.warning("終了時に担当の資源を閉じる処理が例外で終わりました: resource=%s", identifier, exc_info=True)
                failed.append(identifier)
        if failed:
            _LOG.warning(
                "管理サービスの終了後も担当のCLIが残る場合があります: resource=%s 残っている子プロセス=%s\n%s",
                "、".join(failed),
                await asyncio.to_thread(_remaining_children),
                next_action.next_action_line(
                    next_action.recover_from_failure(
                        component="管理サービス",
                        evidence="直前の例外と、ここに示した子プロセス",
                        first_step="同じPIDと名前のプロセスが管理サービスの終了後も残っていれば止めてください",
                        retry="担当が完了した管理サービスをもう一度SIGTERMで終え、子プロセスが残らないことを確かめてください",
                    )
                ),
            )

    def holdings(self, *, working_only: bool = False) -> list[str]:
        """終了を妨げる保持の理由を返す。空なら終了できる。  pyfltr: allow-comment

        `working_only`は世代交代後の退役と終了要求（SIGTERM）の判定に使い、作業を持たない会話を保持に数えない。
        """
        held = self._handover_holdings(working_only=working_only)
        if self._updates:
            held.append("更新の準備中")
        if any(not task.done() for task in self._moving.values()):
            held.append("担当の移送中")
        return held

    def resource_held(self, resource_id: str) -> bool:
        """この世代が資源を参照しているか、参照し得る処理の途中ならTrueを返す。  pyfltr: allow-comment"""
        if (
            self._updates
            or self._uncertain
            or self._pending_restores
            or self.start_requests.tasks
            or any(not task.done() for task in self._moving.values())
        ):
            return True
        packets = (*self._incoming.values(), *self._pending_adoptions.values())
        if any((packet.get("resource") or {}).get("identifier") == resource_id for packet in packets):
            return True
        return any(_resource_identifier(client) == resource_id for client in self._ended_sdk_clients.values()) or any(
            resource_id in _client_resources(conversation) for conversation in self.managers.conversations.values()
        )

    def holds_handover(self) -> bool:
        return bool(self._handover_holdings())

    def can_shutdown(self) -> bool:
        return not self.holdings()

    def request_retire(self) -> dict:
        """受付先でない世代に、MCP接続と保持する作業がなくなった時点での終了を求める。  pyfltr: allow-comment

        アイドル終了の待ち時間だけを省き、終了の判定はアイドル終了と同じものを使う。
        """
        current = self.registry.current()
        if current is not None and current["generation"] == self.generation and current["process"] == self.target["process"]:
            return {"accepted": False, "held": ["現在の受付先"]}
        self.retire_requested = True
        held = self.holdings()
        if connections := self.mcp_connections():
            held.insert(0, f"MCP接続{connections}件")
        return {"accepted": True, "held": held}

    def has_dependent_generation(self) -> bool:
        # pyfltr: allow-comment 現行受付は退役前の旧世代の登録・結果も書く。
        return any(
            entry["generation"] != self.generation
            and entry.get("ready")
            and not entry.get("retired")
            and agents_generation_index.generation_process_alive(entry.get("process"))
            for entry in self.registry.generations().values()
        )

    def can_retire(self) -> bool:
        current = self._current()
        if current["epoch"] <= self.target["epoch"]:
            return False
        if self._pending_restores or self._uncertain:
            return False
        if not self.managers.conversations:
            return self.can_shutdown()
        if self._runtime is None or self._runtime.broker._resources or not service_transport.process_alive(current["process"]):
            return False
        return not self.holdings(working_only=True) and not any(
            item.manager.needs_retention() for item in self.managers.conversations.values()
        )

    def _conversation(self, identifier: str) -> tuple[str, Conversation] | None:
        return next(
            ((key, item) for key, item in self.managers.conversations.items() if identifier in item.manager.sessions), None
        )

    def boundary(self, session: Any, client: Any) -> None:
        self._ended[session.session_id] = session.turn_seq, session.turn_id
        # SDKは所有taskの終了時にbackendの参照が消える。Codexは解放までbackend自身が所有する。
        if session.engine == "claude" and client is not None:
            self._ended_sdk_clients[session.session_id] = client
        current = self._current()
        if current["generation"] == self.generation and not self._updates:
            return
        found = self._conversation(session.session_id)
        if found is None or found[1].closing:
            return
        if client is not None:
            client.pause()
        if current["generation"] != self.generation:
            self._schedule_move(session.session_id)

    def _has_held_replies(self, session: Any) -> bool:
        found = self._conversation(session.session_id)
        if found is None:
            return False
        return found[1].manager.has_held_replies(session.session_id)

    def _ended_turn(self, session: Any) -> bool:
        if self._has_held_replies(session):
            return False
        return session.turn_completed or self._ended.get(session.session_id) == (session.turn_seq, session.turn_id)

    async def prepare(self, token: str, target: dict) -> dict:
        update = _Update(target)
        self._updates[token] = update
        supervisor = asyncio.create_task(self._supervise(token, update))
        self._supervisors.add(supervisor)
        supervisor.add_done_callback(self._supervised)
        try:
            await self._freeze_turns(token, update)
            await self._retry_adoptions()
            await self.projections.freeze(token)
            await self.registrations.freeze(token)
            for conversation in tuple(self.managers.conversations.values()):
                with self.managers._bound(conversation):
                    for session in tuple(conversation.manager.sessions.values()):
                        if session.turn_completed:
                            backend: Any = conversation.manager._backends.get(session.engine)
                            client = self._client(backend, session.session_id)
                            self.boundary(session, client)
            if update.aborted.is_set():
                # pyfltr: allow-comment 静止後の段で取り消した準備が成功を返すと、公開と静止の解除が重なる。
                raise RuntimeError(
                    "更新の準備中に終了要求か公開元の取消を受けたため準備を取り消しました。旧世代が受付を続けます"
                )
        finally:
            update.frozen.set()
        return self.projections.inventory()

    async def _freeze_turns(self, token: str, update: _Update) -> None:
        """新turnの受付と配送の確定を待つ。期限か取消で準備を取り消す。  pyfltr: allow-comment

        静止の前は会話も射影も移しておらず、取り消しても受理済みの操作と未回収の成果は旧世代に残る。
        取り消した準備は監視が静止を解き、待っていた後続の起動を旧世代で受け付ける。
        """
        freezing = asyncio.ensure_future(self.gate.freeze(token))
        stopping = (asyncio.ensure_future(update.aborted.wait()), asyncio.ensure_future(update.expired.wait()))
        deadline = asyncio.get_running_loop().call_later(_FREEZE_SECONDS, update.expired.set)
        try:
            await asyncio.wait((freezing, *stopping), return_when=asyncio.FIRST_COMPLETED)
        finally:
            deadline.cancel()
            for waiter in stopping:
                waiter.cancel()
            await asyncio.gather(*stopping, return_exceptions=True)
        if freezing.done() and not update.aborted.is_set() and not update.expired.is_set():
            freezing.result()
            return
        freezing.cancel()
        await asyncio.gather(freezing, return_exceptions=True)
        reason = "公開側か終了要求が準備を取り消した" if update.aborted.is_set() else f"{_FREEZE_SECONDS:g}秒以内に終わらない"
        update.aborted.set()
        raise RuntimeError(
            f"受理済みの新しいturnの受付・配送が確定せず、更新の準備を取り消しました（{reason}）。"
            f"静止を待たせた操作: {', '.join(self.gate.holders()) or 'なし'}。旧世代が受付を続けます"
        )

    def abort_update(self, token: str) -> str:
        """公開側が公開を見送った準備を取り消す。確定を受けた準備は取り消さない。  pyfltr: allow-comment"""
        update = self._updates.get(token)
        if update is None:
            return "released"
        if update.committed.done():
            return "committed"
        update.aborted.set()
        return "aborted"

    def cancel_preparations(self) -> None:
        """終了要求で、受付の静止を待っている準備だけを取り消す。  pyfltr: allow-comment

        静止を終えた準備は公開側が受付を移す途中にあり得るため、確定か公開側の終了を待つ。
        """
        for update in self._updates.values():
            if not update.frozen.is_set() and not update.committed.done():
                update.aborted.set()

    async def commit_update(self, token: str, current: dict) -> None:
        update = self._updates.get(token)
        if update is None:
            return
        if not update.committed.done():
            update.committed.set_result(current)
        await update.released.wait()

    async def _supervise(self, token: str, update: _Update) -> None:
        """公開元の確定、受付先の前進、公開元の終了のうち最初に起きたものを受けて、準備が掛けた静止を1回だけ解く。

        公開元は受付を公開した後で必ず確定を送るため、受付先が自世代より新しい世代へ進んだことは確定と同じ意味を持つ。
        確定が一時的な通信の失敗で届かなくても、常駐する公開元の終了を待たずに静止を解き、退役できる。
        静止中は共有監視の周期処理も保存の待機で止まり得るため、周期処理に頼らず公開元の生存と受付先を確かめる。
        生存する公開元が確定を通知せず受付先も進まない間は、準備中の引き継ぎを失わないよう時間では解かない。
        """
        aborting = asyncio.ensure_future(update.aborted.wait())
        try:
            while (
                not update.committed.done()
                and not update.aborted.is_set()
                and service_transport.process_alive(update.publisher["process"])
                and not self._superseded()
            ):
                await asyncio.wait(
                    (update.committed, aborting), timeout=_PUBLISHER_PROBE_SECONDS, return_when=asyncio.FIRST_COMPLETED
                )
            aborting.cancel()
            await update.frozen.wait()
            if update.committed.done():
                current = update.committed.result()
            else:
                await restore_generation(self.registry)
                current = self._current()
            await self.gate.observe_current(cast("service_types.TurnTarget", current))
        finally:
            aborting.cancel()
            # どの段が失敗しても後続の解除を続け、待機側を解くreleasedは全段の解除の後に立てる。
            # 例外は連鎖して_supervisedが記録する。
            try:
                await self.projections.thaw(token)
            finally:
                try:
                    self.registrations.thaw(token)
                finally:
                    self._updates.pop(token, None)
                    try:
                        await self.gate.thaw(token)
                    finally:
                        update.released.set()
                        # 準備中に終了境界を迎えたclientの取り込み直しの契機はここだけのため、段の失敗でも必ず実行する。
                        for identifier in tuple(self._ended):
                            self._schedule_move(identifier)

    def _supervised(self, supervisor: asyncio.Task[None]) -> None:
        self._supervisors.discard(supervisor)
        if not supervisor.cancelled() and (error := supervisor.exception()) is not None:
            _LOG.error("準備の静止の解除で失敗しました", exc_info=error)

    async def tick(self) -> bool:
        """未確定の旧所有者の復旧を再試行し、受付が先に進んでいれば終了した会話を移す。"""
        await self._retry_adoptions()
        retained = {identifier for item in self.managers.conversations.values() for identifier in item.manager.sessions} | set(
            self._pending_adoptions
        )
        for identifier in set(self._ended) - retained:
            if not await self._close_unmoved_client(identifier):
                continue
            self._ended.pop(identifier, None)
            self._ended_sdk_clients.pop(identifier, None)
        for identifier, task in tuple(self._moving.items()):
            if task.done():
                self._settle_move_task(identifier, task)
        for identifier in tuple(self._move_backoff):
            if identifier not in retained:
                self._move_backoff.pop(identifier, None)
        for identifier, (_transfer, source) in tuple(self._received.items()):
            if identifier not in retained and not service_transport.process_alive(source["process"]):
                self._received.pop(identifier, None)
        self._contexts = {key for key in self._contexts if key.split(":", 1)[1] in self.managers.conversations}
        for identifier, packet in tuple(self._incoming.items()):
            if not service_transport.process_alive(packet["source"]["process"]):
                self._incoming.pop(identifier, None)
        if self._current()["generation"] != self.generation:
            await restore_generation(self.registry)
        current = self._current()
        if current["generation"] != self.generation and not self._updates and await self._reclaim_from_older(current):
            current = self._current()
        await self.gate.observe_current(cast("service_types.TurnTarget", current))
        for identifier in tuple(self._pending_restores):
            if self._conversation(identifier) is None:
                del self._pending_restores[identifier]
            elif not self._updates:
                self._schedule_move(identifier, retry=True)
        if current["generation"] != self.generation and self._runtime is not None and not self._updates:
            if self._reaper is None:
                instance = logging_config.current_server_instance()
                self._reaper = ResourceReaper(
                    self._runtime.broker,
                    self._runtime.owner,
                    self.registry.generations,
                    self.resource_held,
                    None if instance is None else instance.path.parent,
                )
            await self._reaper.sweep(asyncio.get_running_loop().time())
        if current["generation"] == self.generation:
            # pyfltr: allow-comment 自分が現行の記録にいる通常経路では、索引を読み直さない。
            registered_here = current is not self.target and current.get("process") == self.target.get("process")
            self._accepted = self._accepted or registered_here
            if not registered_here and current is not self.target and not self._updates:
                registered_here = await self._reclaim_acceptance(current)
            return not self._updates and (registered_here or not self.registration_lost())
        for conversation in tuple(self.managers.conversations.values()):
            for session in tuple(conversation.manager.sessions.values()):
                if self._move_waiting(session.session_id):
                    continue
                if (
                    session.engine == "claude"
                    and not conversation.active
                    and not conversation.closing
                    and not conversation.moving
                    and not self._updates
                    and session.session_id not in self._pending_restores
                    and session.session_id not in self._uncertain
                    and (conversation.manager.stopped_sessions or conversation.manager.expired_sessions)
                    and current["epoch"] > self.target["epoch"]
                    and service_transport.process_alive(current["process"])
                ):
                    with self.managers._bound(conversation):
                        conversation.manager.interrupt_abandoned_turn(session)
                if self._ended_turn(session) and session.session_id not in self._uncertain:
                    backend: Any = conversation.manager._backends.get(session.engine)
                    self.boundary(session, self._client(backend, session.session_id))
        for key, conversation in tuple(self.managers.conversations.items()):
            if conversation.manager.sessions or conversation.active:
                continue
            with self.managers._bound(conversation):
                await service_rpc.request(
                    current,
                    "move_context",
                    {
                        "source": self.generation,
                        "parent": key,
                        "caller": _caller_payload(conversation.caller),
                        "expired": self.projections._codec.encode(conversation.manager.expired_sessions),
                        "stopped": self.projections._codec.encode(conversation.manager.stopped_sessions),
                    },
                )
                await self.managers.close_conversation(key)
        return False


def _remaining_children() -> str:
    found = []
    for process in process_scan.descendants_of(psutil.Process()):
        with contextlib.suppress(psutil.Error):
            found.append(f"{process.pid}({process.name()})")
    return "、".join(found) or "なし"


def _resource_identifier(client: Any) -> str | None:
    return getattr(getattr(client, "resource", None), "identifier", None)


def _client_resources(conversation: Conversation) -> set[str | None]:
    """会話の担当がbackendごとの接続で参照する資源を返す。  pyfltr: allow-comment"""
    return {
        _resource_identifier(client)
        for backend in conversation.manager._backends.values()
        for name in ("_sdk_clients", "_clients", "_unassigned_clients")
        for client in getattr(backend, name, {}).values()
    }
