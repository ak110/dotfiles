from __future__ import annotations

# 同じservice内のManager・writer・backendを、所有移譲の単一境界で協調させる。
# pylint: disable=protected-access
import asyncio
import contextlib
import dataclasses
import logging
import pathlib
import uuid
import weakref
from collections.abc import AsyncGenerator, Callable
from typing import Any

from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import (
    lane_recovery,
    resume_waits,
    retained_results,
    service_io,
    service_rpc,
    service_state,
    service_transport,
    service_turns,
    shared_layout,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.service_context import Conversation, ServiceManagers
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_move_source import MoveSource
from agent_toolkit._agents_server.service_projection import ProjectionHub, seed_from_previous
from agent_toolkit._agents_server.service_registry import RegistryForwarder, restore_generation
from agent_toolkit._agents_server.service_session_control import ServiceSessionControl, _caller_payload
from agent_toolkit._agents_server.service_start_requests import StartRequests
from agent_toolkit._common import agents_generation_index, file_lock, process_loop_session, session_registry

_LOG = logging.getLogger("agent-toolkit.agents-server.service")


_PUBLISHER_PROBE_SECONDS = 1.0

# pyfltr: allow-comment 旧世代が受理済みの新turnの終了を待って受付を静止する上限。超えたら準備を取り消す。
# 静止の待ちの間は後続の起動も待つため、通常の起動・接続の待ち時間を超えない値にする。  pyfltr: allow-comment
_FREEZE_SECONDS = 20.0
# 公開側が旧世代の準備の完了を待つ上限。静止の上限に、静止後の射影・登録の準備の時間を加えた値。  pyfltr: allow-comment
_PREPARE_WAIT_SECONDS = 90.0

# 初回の確定からの期限と、確定が届かなかった旧世代への再送間隔。
# 確認ごとに世代索引のロックを取るため、退役を記録する旧世代とロックを取り合わない程度に間隔を空ける。
_COMMIT_WAIT_SECONDS = 10.0
_COMMIT_RETRY_SECONDS = 0.25
_LANE_RECOVERY_SCAN_SECONDS = 10.0


@dataclasses.dataclass
class _Update:
    publisher: dict
    frozen: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    aborted: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    expired: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    committed: asyncio.Future[dict] = dataclasses.field(default_factory=lambda: asyncio.get_running_loop().create_future())
    released: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)


class ServiceCoordinator(ServiceSessionControl):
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
        self.gate = service_turns.TurnGate(self.generation, target)
        self._ended: dict[str, tuple[int, str | None]] = {}
        self._ended_sdk_clients: dict[str, Any] = {}
        self._moving: dict[str, asyncio.Task[dict]] = {}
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
        self._supervisors: set[asyncio.Task[None]] = set()
        self._lane_recovery_task: asyncio.Task[None] | None = None
        self._next_lane_recovery_scan = 0.0
        self._discovery_written = False
        self.retire_requested = False
        self.mcp_connections: Callable[[], int] = lambda: 0
        self._attached: dict[str, set[object]] = {}
        self.managers.before_controls = self.tick
        self.managers.foreign_sessions = self._foreign_sessions

    def record_discovery(self) -> None:
        self.registry.write_ready(self.target)
        self._discovery_written = True

    def registration_lost(self) -> bool:
        return self._discovery_written and self.registry.displaced(self.generation, self.target["process"])

    async def publish(self) -> dict:
        async with self._publish_lock:
            with (self.directory / "publish.lock").open("a+", encoding="utf-8") as handle:
                await run_file_operation(file_lock.acquire_lock, handle)
                previous = None
                token = uuid.uuid4().hex
                try:
                    current = await restore_generation(self.registry)

                    entry = self.registry.generations().get(self.generation)
                    if entry is not None:
                        self.target["epoch"] = entry["epoch"]
                    if (
                        current is not None
                        and current["epoch"] >= self.target["epoch"]
                        and (current["generation"] != self.generation or current["process"] == self.target["process"])
                    ):
                        return current
                    if (
                        current is not None
                        and current.get("ready")
                        and service_transport.process_alive(current["process"])
                        and current["generation"] != self.generation
                    ):
                        try:
                            await seed_from_previous(
                                self.projections, self.directory, current, self.target, token, timeout=_PREPARE_WAIT_SECONDS
                            )
                        except Exception as error:
                            raise await self._deferred(current, token, error) from error
                        previous = current
                    accepted = self.registry.publish(
                        self.generation,
                        endpoint=self.target["endpoint"],
                        process=self.target["process"],
                        server_instance=self.target["server_instance"],
                        root=pathlib.Path(self.target["root"]) if self.target.get("root") else None,
                    )
                    await self.projections.activate()
                    return accepted
                finally:
                    try:
                        if previous is not None:
                            await self._commit(previous, token)
                    finally:
                        file_lock.release_lock(handle)

    async def _deferred(self, previous: dict, token: str, error: Exception) -> service_rpc.HandoverDeferred:
        """準備が成立しなかった旧世代へ取消を送り、受付を移していないことと次の操作を示す。  pyfltr: allow-comment

        公開前の準備では会話を移さないため、取消の成否によらず旧世代が受付と書き込みの所有を保つ。
        取消を確認できない場合だけ、旧世代の静止が残り得ることを示す。
        """
        try:
            outcome = await service_rpc.request(previous, "abort_update", {"token": token}, timeout=_COMMIT_WAIT_SECONDS)
        except (OSError, EOFError, RuntimeError) as abort_error:
            outcome = f"未確認（{type(abort_error).__name__}: {abort_error}）"
        alive = service_transport.process_alive(previous["process"])
        next_action = (
            "現行の受付先をそのまま使う。受理済みの操作が終わった後に、接続し直すか更新の公開を再試行する"
            if outcome in {"aborted", "released"}
            else (
                "旧世代のstderr.logと応答を確かめる。応答しなければ旧世代へSIGTERMを送り、終了を確かめてから接続し直す"
                if alive
                else "旧世代は終了している。接続し直して公開を再試行する"
            )
        )
        return service_rpc.HandoverDeferred(
            "旧世代の引継ぎ準備が成立しないため、新しい世代を受付先として公開しませんでした。"
            f"旧世代: generation={previous['generation']} process={previous['process']} 生存={alive}。"
            f"準備の取消: {outcome}。公開前のため会話は移しておらず、旧世代が受付と書き込みの所有を保ちます。"
            f"原因: {type(error).__name__}: {error}。次の操作: {next_action}",
            next_action=next_action,
        )

    async def _commit(self, previous: dict, token: str) -> None:
        """確定を再送し、応答を失った場合は今回の移転の確定記録で判断する。"""
        arguments = {"token": token, "current": self._current()}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _COMMIT_WAIT_SECONDS
        first_error: OSError | EOFError | None = None
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    try:
                        await service_rpc.request(previous, "commit_update", arguments, timeout=deadline - loop.time())
                        return
                    except (OSError, EOFError) as error:
                        first_error = first_error or error

                    alive = service_transport.process_alive(previous["process"])
                    if await run_file_operation(self.registry.handover_confirmed, self.target, previous):
                        return
                    if not alive:
                        raise RuntimeError(
                            "旧世代が終了し、会話移転の確定記録がありません。"
                            "旧世代の会話は新世代へ移っていないことがあります: "
                            f"generation={previous['generation']} process={previous['process']} "
                            f"error={type(first_error).__name__}: {first_error}"
                        ) from first_error
                    await asyncio.sleep(_COMMIT_RETRY_SECONDS)
        except TimeoutError as timeout:
            raise first_error or timeout from None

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

    def _current(self) -> dict:
        current = self.registry.current()
        if current is not None and current["process"] == self.target["process"]:
            self.target["epoch"] = current["epoch"]
        return current or self.target

    def _superseded(self) -> bool:
        return self._current()["epoch"] > self.target["epoch"]

    def _handover_holdings(self) -> list[str]:
        conversations = self.managers.conversations.values()
        held = []
        if conversations:
            connected = sum(1 for item in conversations if item.connections)
            held.append(f"会話{len(conversations)}件（接続中{connected}件）")
        if self._runtime is None:
            held.append("起動処理中")
        elif self._runtime.broker._resources:
            held.append(f"移管か回収を待つ資源{len(self._runtime.broker._resources)}件")
        if self._incoming or self._pending_adoptions:
            held.append(f"取り込み中の担当{len(self._incoming) + len(self._pending_adoptions)}件")
        if self.start_requests.tasks:
            held.append(f"処理中の起動要求{len(self.start_requests.tasks)}件")
        return held

    def holdings(self) -> list[str]:
        """終了を妨げる保持の理由を返す。空なら終了できる。  pyfltr: allow-comment"""
        held = self._handover_holdings()
        if self._updates:
            held.append("更新の準備中")
        if any(not task.done() for task in self._moving.values()):
            held.append("担当の移送中")
        return held

    def holds_handover(self) -> bool:
        return bool(self._handover_holdings())

    def can_shutdown(self) -> bool:
        return not self.holdings()

    def request_retire(self) -> dict:
        """受付先でない世代に、MCP接続と保持する作業が無くなった時点での終了を求める。  pyfltr: allow-comment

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
        return self._superseded() and self.can_shutdown()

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
        if found is None:
            return
        if client is not None:
            client.pause()
        if current["generation"] != self.generation:
            self._schedule_move(session.session_id)

    def _ended_turn(self, session: Any) -> bool:
        return session.turn_completed or self._ended.get(session.session_id) == (session.turn_seq, session.turn_id)

    def _schedule_move(self, identifier: str) -> None:
        task = self._moving.get(identifier)
        if task is not None and not task.done():
            return
        if task is not None and not task.cancelled():
            task.exception()
        self._moving[identifier] = asyncio.create_task(self._move(identifier))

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
        取り消した準備は監督が静止を解き、待っていた後続の起動を旧世代で受け付ける。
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
        生存する公開元が確定を通知せず受付先も進まない間は、準備中の引継ぎを失わないよう時間では解かない。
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
            await self.gate.observe_current(current)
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

    def _schedule_lane_recovery(self) -> None:
        now = asyncio.get_running_loop().time()
        if (
            now < self._next_lane_recovery_scan
            or self._lane_recovery_task is not None
            or not any(
                process_loop_session.identified_process_loop_session_id(conversation.caller.environment)
                for conversation in self.managers.conversations.values()
            )
        ):
            return
        self._next_lane_recovery_scan = now + _LANE_RECOVERY_SCAN_SECONDS
        # 走査は受付中の起動に数えない。数えると会話の無い世代の終了と引き渡しが走査の間止まる。  pyfltr: allow-comment
        # 走査が発行する`start`は、通常の受付と同じ`gate`の受理で引き渡しと順序付けられる。  pyfltr: allow-comment
        task = asyncio.create_task(self._recover_stopped_lanes())
        self._lane_recovery_task = task

        def finished(completed: asyncio.Task[None]) -> None:
            self._lane_recovery_task = None
            if not completed.cancelled() and (error := completed.exception()) is not None:
                _LOG.error("レーンの自動引き継ぎの確認に失敗しました", exc_info=error)

        task.add_done_callback(finished)

    async def _recover_stopped_lanes(self) -> None:
        """稼働中の統括の配下で、作業を残して終わったレーン担当の後任を`handoff_from`で起動する。  pyfltr: allow-comment

        統括が待機の表示を読む操作を待たない。対象の判定と後任の一意性は`lane_recovery`と`start`の引き継ぎ経路が持つ。
        """
        state_root = self.directory.parent.parent
        for owner, conversation in tuple(self.managers.conversations.items()):
            if not process_loop_session.identified_process_loop_session_id(conversation.caller.environment):
                continue
            with self.managers._bound(conversation):
                root = await run_file_operation(lane_recovery.active_root, owner, conversation.caller.environment, state_root)
                if root is None:
                    continue
                sessions = conversation.manager.sessions
                for session in tuple(sessions.values()):
                    try:
                        await self._recover_stopped_lane(owner, conversation, root, session, state_root)
                    except Exception:  # pylint: disable=broad-exception-caught
                        # 1件の確認の失敗で、同じ統括の他のレーンの引き継ぎを止めない。  pyfltr: allow-comment
                        _LOG.exception("レーンの自動引き継ぎの確認に失敗しました: session_id=%s", session.session_id)

    async def _recover_stopped_lane(
        self, owner: str, conversation: Any, root: str, session: Any, state_root: pathlib.Path
    ) -> None:
        reason = lane_recovery.candidate(session)
        if (
            reason is None
            or session.session_id in conversation.handoff_successors
            or await self.start_requests.read_handoff(owner, session.session_id) is not None
        ):
            return
        if lane_recovery.handoff_depth(session, conversation.manager.sessions) >= lane_recovery.MAX_CONSECUTIVE_HANDOFFS:
            _LOG.warning(
                "lane_recovery_skipped root=%s predecessor=%s reason=%s cause=consecutive_handoffs",
                root,
                session.session_id,
                reason,
            )
            return
        request = lane_recovery.Recovery(root, session.session_id, session.turn_seq, reason)
        if not await run_file_operation(
            lane_recovery.recoverable_assignment, session, request, owner, conversation.caller.environment, state_root
        ):
            return
        progress = await run_file_operation(lane_recovery.capture_progress, session, state_root)
        if progress is not None and session.handoff_predecessor is not None:
            previous = await self.start_requests.read_handoff(owner, session.handoff_predecessor)
            if lane_recovery.did_not_progress(session.session_id, previous, progress):
                _LOG.info(
                    "lane_recovery_skipped root=%s predecessor=%s reason=%s cause=no_progress",
                    root,
                    session.session_id,
                    reason,
                )
                return
        request = dataclasses.replace(request, progress=progress)
        params = CallToolRequestParams(name="start", arguments={"handoff_from": request.predecessor})
        with lane_recovery.AUTOMATIC_HANDOFF.set(request):
            result = await self.call_tool(None, params)
        outcome = {} if result.is_error else result.structured_content or {}
        _LOG.info(
            "lane_recovery root=%s predecessor=%s successor=%s status=%s reason=%s error=%s",
            root,
            request.predecessor,
            outcome.get("session_id"),
            outcome.get("status"),
            reason,
            " ".join(item.text for item in result.content if getattr(item, "type", None) == "text")[:500]
            if result.is_error
            else None,
        )

    async def tick(self) -> bool:
        """未確定の旧所有者の復旧を再試行し、受付が先に進んでいれば終了した会話を移す。"""
        await self._retry_adoptions()
        retained = {identifier for item in self.managers.conversations.values() for identifier in item.manager.sessions} | set(
            self._pending_adoptions
        )
        for identifier in set(self._ended) - retained:
            self._ended.pop(identifier, None)
            self._ended_sdk_clients.pop(identifier, None)
        for identifier, task in tuple(self._moving.items()):
            if task.done():
                if not task.cancelled():
                    task.exception()
                self._moving.pop(identifier, None)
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
        await self.gate.observe_current(current)
        for identifier in tuple(self._pending_restores):
            if self._conversation(identifier) is None:
                del self._pending_restores[identifier]
            elif not self._updates:
                self._schedule_move(identifier)
        if current["generation"] == self.generation:
            # pyfltr: allow-comment 自分が現行の記録にいる通常経路では、索引を読み直さない。
            registered_here = current is not self.target and current.get("process") == self.target.get("process")
            allow_new_work = not self._updates and (registered_here or not self.registration_lost())
            if allow_new_work:
                self._schedule_lane_recovery()
            return allow_new_work
        for conversation in tuple(self.managers.conversations.values()):
            for session in tuple(conversation.manager.sessions.values()):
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

    async def _retry_adoptions(self) -> None:
        for identifier in tuple(self._pending_adoptions):
            lock = self._locks.setdefault(identifier, asyncio.Lock())
            if not lock.locked():
                async with lock:
                    await self._finish_adoption(identifier)

    async def _reclaim_unadopted(self, packet: dict) -> bool:
        assert self._runtime is not None
        descriptor = packet["resource"]
        resource = service_io.Resource.attach(self._runtime, descriptor)
        if (snapshot := packet.get("session")) is not None and not service_transport.process_alive(resource.origin["process"]):
            return bool(descriptor.get("closed")) or await self._ended_unadopted(snapshot)
        if not descriptor.get("closed"):
            try:
                await resource.operation("release")
            except KeyError, OSError, EOFError, RuntimeError:
                # 前回の応答だけを失った場合、releaseは解放済みの資源を拒む。
                # discardは未解放や所有者違いなら失敗し、解放済みか登録が無ければ成功する。
                _LOG.debug("未取り込み資源の解放結果を確認します: %s", resource.identifier, exc_info=True)
            else:
                descriptor["closed"] = True
        try:
            await resource.operation("discard")
        except OSError, EOFError, RuntimeError:
            if not descriptor.get("closed") or service_transport.process_alive(resource.origin["process"]):
                _LOG.warning("未取り込み資源の回収を再試行します: %s", resource.identifier, exc_info=True)
                return False
        return True

    async def _ended_unadopted(self, snapshot: dict) -> bool:
        session = service_state.restore(snapshot)
        if (
            not session.terminal
            or session.awaiting_auto_resume
            or session.turn_start_ambiguous
            or session.effort_resuming
            or session.effort_resume_turn == session.turn_seq
            or (session.executor_process is not None and session.executor_process.exists())
        ):
            return False
        state_root = self.directory.parent.parent
        resolution = await run_file_operation(session_registry.resolve, session.session_id, state_root=state_root)
        if (
            resolution.state in {session_registry.Resolution.RUNNING, session_registry.Resolution.UNREADABLE}
            or resolution.resume_pending
            or resolution.recorded_turn_seq not in {None, session.turn_seq}
            or any(process.exists() for process in resolution.executor_processes)
        ):
            return False
        if session.result_delivered or (not session.result_available and session.finalized_at is None):
            return True
        root, finalized = resolution.owner_root_session_id, session.finalized_at
        if root is None or finalized is None:
            return False
        path = shared_layout.results_directory(root, state_root) / f"{session.session_id}.json"
        return await run_file_operation(retained_results.result_state, path, (session.turn_seq, finalized)) == "consumed"

    async def _finish_adoption(self, identifier: str) -> None:
        """移譲で受け取ったsessionのraw資源を取り込み、状態を保存してから制御を受け付ける。

        保存の失敗などで残った取り込み待ちは、本体が保持期限や会話の回収で解放された後も残る。
        取り込み済みのraw資源は本体の解放が回収し、再開情報は会話のコンテキストに残るため、失うものは無く待ちを終える。
        元のbrokerが終了していれば、実行と未受領結果が残っていない時だけ待ちを終える。  pyfltr: allow-comment
        """
        packet = self._pending_adoptions.get(identifier)
        if packet is None:
            return
        found = self._conversation(identifier)
        if found is None:
            if packet["resource"] is not None and not await self._reclaim_unadopted(packet):
                return
            conversation = self.managers.conversations.get(packet["parent"])
            if conversation is not None:
                conversation.manager._service_paused.discard(identifier)
            self._pending_adoptions.pop(identifier, None)
            return
        manager = found[1].manager
        with self.managers._bound(found[1]):
            session = manager.sessions[identifier]
            backend: Any = manager._backend(session.engine)
            client = self._client(backend, identifier)
            if packet["resource"] is not None and (client is None or client.transferred):
                await backend.adopt_session(session, packet["resource"], packet["auxiliary"])
                if packet["writer_session_id"] is not None:
                    backend._writer_session_ids[identifier] = packet["writer_session_id"]

            packet["resource"] = None
            await manager.save_control_state()
            manager._service_paused.discard(identifier)
            self._pending_adoptions.pop(identifier, None)
