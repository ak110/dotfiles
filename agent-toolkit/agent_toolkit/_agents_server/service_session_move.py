from __future__ import annotations

import asyncio
import logging
import pathlib
import weakref
from abc import abstractmethod
from typing import TYPE_CHECKING, Any

from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import (
    api_credits,
    retained_results,
    service_io,
    service_move_pacing,
    service_rpc,
    service_state,
    service_turns,
    shared_layout,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.service_move_pacing import UnsentMoveFailure, move_identity
from agent_toolkit._agents_server.service_move_source import MoveSource
from agent_toolkit._common import agents_generation_index, runtime_environment, session_registry
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

if TYPE_CHECKING:
    from agent_toolkit._agents_server.service_context import Conversation, ServiceManagers
    from agent_toolkit._agents_server.service_io import Runtime

_LOG = logging.getLogger("agent-toolkit.agents-server.service")
_EXPECTED_MOVE_FAILURES = (ActionableError, OSError, EOFError, RuntimeError, service_move_pacing.UnsentMoveFailure)


def _caller_payload(caller: runtime_environment.CallerContext) -> dict:
    return {
        "environment": dict(caller.environment),
        "cwd": str(caller.cwd),
        "connection_id": caller.connection_id,
        "parent_settings": caller.parent_settings,
        "credit_shortages": dict(caller.credit_shortages),
        "host_process": caller.host_process,
    }


def _restore_caller(value: dict) -> runtime_environment.CallerContext:
    # pyfltr: allow-comment 送信元世代の接続の切断はこの世代へ届く保証がなく、登録すると会話を回収できなくなる。
    return runtime_environment.CallerContext(
        value["environment"],
        pathlib.Path(value["cwd"]),
        dict(value["credit_shortages"]),
        None,
        value["parent_settings"],
        value.get("host_process"),
    )


class ServiceSessionMove:
    if TYPE_CHECKING:
        target: dict[str, Any]
        generation: str
        directory: pathlib.Path
        managers: ServiceManagers
        gate: service_turns.TurnGate
        _ended: dict[str, tuple[int, str | None]]
        _ended_sdk_clients: dict[str, Any]
        _moving: dict[str, asyncio.Task[dict]]
        _locks: weakref.WeakValueDictionary[str, asyncio.Lock]
        _updates: dict[str, Any]
        _runtime: Runtime | None
        _incoming: dict[str, dict]
        _received: dict[str, tuple[str, dict]]
        _uncertain: dict[str, str]
        _pending_restores: dict[str, MoveSource]
        _pending_adoptions: dict[str, dict]
        _move_backoff: dict[str, service_move_pacing.MoveBackoff]

        @abstractmethod
        def _current(self) -> dict: ...
        @abstractmethod
        def _conversation(self, identifier: str) -> tuple[str, Conversation] | None: ...
        def _ended_turn(self, session: Any) -> bool: ...
        def _superseded(self) -> bool: ...
        @abstractmethod
        def _client(self, backend: Any, identifier: str) -> Any: ...
        async def _finish_adoption(self, identifier: str) -> None: ...

    def _move_waiting(self, identifier: str) -> bool:
        if (backoff := self._move_backoff.get(identifier)) is None:
            return False
        if backoff.parked:
            found = self._conversation(identifier)
            if found is not None and backoff.condition is not None:
                session = found[1].manager.sessions[identifier]
                if service_move_pacing.move_identity(session, self._current()) == backoff.condition[0]:
                    return service_move_pacing.now() < backoff.probe_at
            self._move_backoff.pop(identifier, None)
            return False
        return service_move_pacing.now() < backoff.next_at

    def _settle_move_task(self, identifier: str, task: asyncio.Task[dict]) -> None:
        self._moving.pop(identifier, None)
        if task.cancelled():
            return
        if (error := task.exception()) is None:
            self._move_backoff.pop(identifier, None)
            return
        found = self._conversation(identifier)
        identity = (
            None if found is None else service_move_pacing.move_identity(found[1].manager.sessions[identifier], self._current())
        )
        backoff = service_move_pacing.failed(self._move_backoff.get(identifier), error, service_move_pacing.now(), identity)
        self._move_backoff[identifier] = backoff
        if backoff.parked:
            if backoff.stopped_now:
                unsent = isinstance(error, service_move_pacing.UnsentMoveFailure)
                _LOG.warning(
                    "%s移譲を一時停止します: session_id=%s failures=%d reason=%s。同じ条件なら%.0f分後から再試行できます",
                    "未対応の会話状態の" if unsent else "失敗が続く会話の",
                    identifier,
                    backoff.failures,
                    "unsupported_state_enum" if unsent else type(error).__name__,
                    service_move_pacing.PARK_SECONDS / 60,
                )
            return
        _LOG.warning(
            "会話の移譲に失敗したため再試行を遅らせます: session_id=%s failures=%d delay=%.1fs error_type=%s",
            identifier,
            backoff.failures,
            backoff.delay,
            type(error).__name__,
            # 想定した失敗以外は、発生箇所がなければ原因を特定できない。  pyfltr: allow-comment
            exc_info=None if isinstance(error, _EXPECTED_MOVE_FAILURES) else error,
        )

    def _schedule_move(self, identifier: str, *, retry: bool = False) -> asyncio.Task[dict] | None:
        task = self._moving.get(identifier)
        if task is not None:
            if not task.done():
                return task
            self._settle_move_task(identifier, task)
        if self._move_waiting(identifier):
            return None
        found = self._conversation(identifier)
        conversation = found[1] if found else None
        if conversation is not None and not conversation.closing:
            conversation.moving.add(identifier)

        async def move_reserved() -> dict:
            if conversation is None:
                return {"moved": True}
            if conversation.closing:
                return {"moved": False}
            try:
                return await self._move(identifier, retry=retry)
            finally:
                if identifier not in self._uncertain and identifier not in self._pending_restores:
                    conversation.moving.discard(identifier)

        task = asyncio.create_task(move_reserved())
        self._moving[identifier] = task
        return task

    @staticmethod
    def _unresolved_move() -> ActionableError:
        return ActionableError(
            Check.OWNER.explain(
                "移譲先の所有を確定できないため、旧decoderとqueryを再開しません。"
                "移譲結果、登録簿の所有世代とturn、生I/Oの所有を照合中です"
            ),
            next_action="showと既存登録簿・物理記録で現在の所有を確認して再開する",
        )

    async def move(self, identifier: str) -> dict:
        task = self._schedule_move(identifier)
        if task is None:
            if identifier in self._uncertain:
                raise self._unresolved_move()
            return {"moved": False}
        try:
            return await asyncio.shield(task)
        except UnsentMoveFailure as error:
            raise error.original from None

    async def _move(self, identifier: str, *, retry: bool) -> dict:
        async with self._locks.setdefault(identifier, asyncio.Lock()):
            if identifier in self._uncertain and not retry:
                raise self._unresolved_move()
            found = self._conversation(identifier)
            if found is None:
                return {"moved": True}
            parent, conversation = found
            manager = conversation.manager
            session = manager.sessions[identifier]
            backend: Any = manager._backends.get(session.engine)
            current = self._current()
            source_is_current = current["generation"] == self.generation
            if source_is_current and self._updates:
                return {"moved": False}
            with self.managers._bound(conversation):
                if pending := self._pending_restores.get(identifier):
                    if pending.reservation is not None:
                        return await self._resolve_move(manager, pending)
                    await self._restore_source(manager, pending)
                    return {"moved": False}
                if not source_is_current and not self._ended_turn(session):
                    return {"moved": False}
                client = self._client(backend, identifier)
                if source_is_current and (client is None or not client.transferred):
                    return {"moved": False}
                source = MoveSource(client, backend, session)
                try:
                    if not source_is_current:
                        await self.gate.pause_session(identifier)
                        source.client = self._client(backend, identifier)
                    elif session.engine == "codex":
                        await self.gate.pause_session(identifier, drain=False)
                    await source.detach(self.gate, source_is_current=source_is_current)
                except Exception, asyncio.CancelledError:
                    if session.engine == "codex":
                        await self._restore_source(manager, source)
                    raise
                if source_is_current:
                    await self._restore_source(manager, source)
                    return {"moved": False}
                # pyfltr: allow-comment 移譲先の予約前は旧側が所有するので、失敗時は制御を旧側へ戻す。
                preparing_packet = False
                try:
                    await source.save_control_state(manager)
                    caller = _caller_payload(conversation.caller)
                    preparing_packet = True
                    packet = await source.packet(self.target, parent, caller)
                    preparing_packet = False
                    prepared = await service_rpc.request(current, "prepare_move", packet)
                except (Exception, asyncio.CancelledError) as error:
                    await self._restore_source(manager, source)
                    if (
                        preparing_packet
                        and isinstance(error, service_state.UnsupportedStateEnum)
                        and source.client is None
                        and source.descriptor is None
                        and not conversation.active
                        and not conversation.closing
                        and not manager._active_sends.get(identifier)
                        and identifier not in manager._pending_resumes
                        and session.pending_result is None
                        and (not session.result_available or session.result_delivered)
                        and session.executor_process is None
                        and not session.live_tasks
                        and not session.live_child_session_ids
                        and not session.codex_live_subagent_thread_ids
                        and not session.pending_tool_uses
                        and not session.registration_pending
                        and not session.awaiting_auto_resume
                        and not session.turn_start_ambiguous
                        and not session.effort_resuming
                        and identifier not in self._pending_restores
                        and identifier not in self._uncertain
                        and manager.sessions.get(identifier) is session
                        and session.turn_seq == source.turn_seq
                        and session.turn_id == source.turn_id
                        and session.terminal
                        and self._ended_turn(session)
                        and (identity := move_identity(session, current)) is not None
                    ):
                        raise UnsentMoveFailure(error, identity) from error
                    raise
                if not prepared.get("prepared"):
                    await self._restore_source(manager, source)
                    return {"moved": False}
                source.reservation = current, packet["transfer_id"]
                self._pending_restores[identifier] = source
                try:
                    if (client := source.client) is not None and not await client.resource.operation(
                        "transfer",
                        expected_owner=client.resource.runtime.owner,
                        new_owner=current.get("server_instance", current["generation"]),
                    ):
                        raise ActionableError(
                            Check.OWNER.explain("生I/Oの所有が既に変更された"), next_action="showで現在の所有を確認する"
                        )
                    accepted = await service_rpc.request(current, "accept", packet)
                    if not accepted.get("owned"):
                        raise RuntimeError("移譲先が制御所有を確定しませんでした")
                except Exception as error:
                    try:
                        result = await self._resolve_move(manager, source)
                    except Exception:  # noqa: BLE001  # 所有未確定の間は再送せず、巡回で同じ移譲を照合する。
                        if source.reservation is None:
                            raise
                        self._uncertain[identifier] = str(error)
                        raise ActionableError(
                            f"会話の移譲結果を確定できません: {error}",
                            next_action="queryは再送せず、showと既存登録簿・物理記録で状態を確認して再開する",
                        ) from error
                    if not result["moved"]:
                        raise
                    return result
                return await self._finish_move(manager, source)

    def _local_failed_move_is_idle(self, manager: Any, source: MoveSource) -> bool:
        session = source.session
        identifier = session.session_id
        found = self._conversation(identifier)
        tasks = getattr(source.backend, "_task_sessions", None)
        backend_tasks = tasks if isinstance(tasks, dict) else {}
        return (
            self._superseded()
            and not self._updates
            and found is not None
            and found[1].manager is manager
            and not found[1].active
            and not found[1].closing
            and self._pending_restores.get(identifier) is source
            and identifier not in self._incoming
            and identifier not in self._pending_adoptions
            and identifier not in manager._pending_resumes
            and not manager._active_sends.get(identifier)
            and identifier not in manager._resource_release_tasks
            and manager.sessions.get(identifier) is session
            and session.turn_seq == source.turn_seq
            and session.turn_id == source.turn_id
            and session.terminal
            and self._ended_turn(session)
            and not session.awaiting_auto_resume
            and not session.turn_start_ambiguous
            and not session.effort_resuming
            and session.effort_resume_turn != session.turn_seq
            and not session.registration_pending
            and not session.live_tasks
            and not session.live_child_session_ids
            and not session.codex_live_subagent_thread_ids
            and not session.pending_tool_uses
            and session.cli_turn_state in (None, "idle")
            and not any(name == identifier and not task.done() for task, name in backend_tasks.items())
            and (session.executor_process is None or not session.executor_process.exists())
            and source.client is None
            and source.descriptor is None
            and self._client(source.backend, identifier) is None
        )

    def _registry_excludes_failed_move(self, record: session_registry.SessionResolution, turn_seq: int) -> bool:
        old_instance = self.target.get("server_instance")
        if record.resume_pending or not old_instance or not record.server_instance or record.recorded_turn_seq is None:
            return False
        if record.state is session_registry.Resolution.RELEASED:
            return (
                record.recorded_turn_seq >= turn_seq and record.released_reason is not None and record.released_at is not None
            )
        return (
            record.state in (session_registry.Resolution.TERMINAL, session_registry.Resolution.RUNNING)
            and record.server_instance != old_instance
            and record.owner_process is not None
            and record.recorded_turn_seq > turn_seq
        )

    async def _can_forget_failed_move(self, manager: Any, source: MoveSource) -> bool:
        if not self._local_failed_move_is_idle(manager, source):
            return False
        session = source.session
        identifier = session.session_id
        state_root = self.directory.parent.parent
        record = await run_file_operation(session_registry.resolve, identifier, state_root=state_root)
        if not self._registry_excludes_failed_move(record, source.turn_seq):
            return False
        finalized = session.finalized_at
        if finalized is None:
            if session.result_available or session.result_delivered:
                return False
        else:
            writer = manager._status_writer
            root = writer.root_session_id if writer is not None else record.owner_root_session_id
            if root is None:
                return False
            path = shared_layout.results_directory(root, state_root) / f"{identifier}.json"
            if (
                await run_file_operation(retained_results.result_state, path, (source.turn_seq, finalized), inspect_only=True)
                != "consumed"
            ):
                return False
        fresh = await run_file_operation(session_registry.resolve, identifier, state_root=state_root)
        return (
            fresh == record
            and self._registry_excludes_failed_move(fresh, source.turn_seq)
            and session.finalized_at == finalized
            and (finalized is not None or not (session.result_available or session.result_delivered))
            and self._local_failed_move_is_idle(manager, source)
        )

    async def _resolve_move(self, manager: Any, source: MoveSource) -> dict:
        assert source.reservation is not None
        target, transfer = source.reservation
        identifier = source.session.session_id
        ticket = {"session_id": identifier, "transfer_id": transfer}
        try:
            status = await service_rpc.request(target, "move_status", ticket)
        except OSError, EOFError, RuntimeError:
            if identifier not in self._uncertain or not target.get("server_instance") or self._updates:
                raise
            alive = await run_file_operation(
                agents_generation_index.observe_generation_process, self.directory, target.get("process")
            )
            if alive is not False or self._current().get("process") == target.get("process"):
                raise
            return await self._settle_unaccepted(manager, source, target)
        abort_replied = False
        if status.get("prepared") is True and status.get("owned") is False:
            source.abort_requested = True
            status = await service_rpc.request(target, "abort_move", ticket)
            abort_replied = True
        no_reservation = status.get("prepared") is False or (abort_replied and "prepared" not in status)
        if no_reservation and status.get("owned") is True:
            return await self._finish_move(manager, source)
        if not no_reservation or not source.abort_requested or status.get("owned") is not False:
            raise RuntimeError("移譲先で引き取りも予約も確認できません")
        return await self._settle_unaccepted(manager, source, target)

    async def _settle_unaccepted(self, manager: Any, source: MoveSource, target: dict) -> dict:
        """移譲先が引き取らないと確定した会話を、所有の記録に従って手放すか旧側へ戻す。  pyfltr: allow-comment"""
        identifier = source.session.session_id
        self._drop_closed_resource(source)
        if await self._can_forget_failed_move(manager, source):
            source.reservation = None
            source.forget(manager)
            manager._service_paused.discard(identifier)
            self._uncertain.pop(identifier, None)
            self._pending_restores.pop(identifier, None)
            self._ended.pop(identifier, None)
            self._ended_sdk_clients.pop(identifier, None)
            return {"moved": True}
        if identifier in self._uncertain:
            await self._check_restore_owner(manager, source)
        return await self._return_ownership(manager, source, target)

    def _drop_closed_resource(self, source: MoveSource) -> None:
        """この世代のbrokerが閉じ終えた生I/Oの参照を外す。  pyfltr: allow-comment

        brokerは閉じ終えた資源だけを登録から消すため、登録がなければ止める実行も戻す所有もない。
        参照を残すと所有を戻す操作が`KeyError`で失敗し続け、会話を移すことも手放すこともできない
        （2026-12-18、終了した会話の移譲が約1分ごとに3時間以上失敗した）。
        別の世代が元の資源は、登録の有無をこの世代では判定できないため対象にしない。
        """
        runtime = self._runtime
        if runtime is None or source.descriptor is None:
            return
        resource = service_io.Resource.attach(runtime, source.descriptor)
        if not resource.local or runtime.broker.registered(resource.identifier):
            return
        identifier = source.session.session_id
        _LOG.warning("閉じ終えた生I/Oの参照を外して移譲を続けます: session_id=%s resource=%s", identifier, resource.identifier)
        source.release_references()
        self._ended_sdk_clients.pop(identifier, None)

    async def _return_ownership(self, manager: Any, source: MoveSource, target: dict) -> dict:
        if source.client is not None:
            await source.client.resource.operation(
                "transfer",
                expected_owner=target.get("server_instance", target["generation"]),
                new_owner=source.client.resource.runtime.owner,
            )
        source.reservation = None
        await self._restore_source(manager, source)
        return {"moved": False}

    async def _finish_move(self, manager: Any, source: MoveSource) -> dict:
        identifier = source.session.session_id
        source.reservation = None
        source.forget(manager)
        self._pending_restores.pop(identifier, None)
        self._uncertain.pop(identifier, None)
        self._ended.pop(identifier, None)
        self._ended_sdk_clients.pop(identifier, None)
        await manager.save_control_state()
        return {"moved": True}

    async def _check_restore_owner(self, manager: Any, source: MoveSource) -> None:
        identifier = source.session.session_id
        record = await run_file_operation(session_registry.resolve, identifier)
        if (
            record.state is not session_registry.Resolution.TERMINAL
            or record.inferred_terminal
            or record.resume_pending
            or identifier in manager._pending_resumes
            or not record.server_instance
            or record.server_instance != self.target.get("server_instance")
            or record.recorded_turn_seq != source.turn_seq
            or source.session.turn_seq != source.turn_seq
            or source.session.turn_id != source.turn_id
            or manager.sessions.get(identifier) is not source.session
            or not source.session.terminal
            or not self._ended_turn(source.session)
        ):
            raise PermissionError(Check.OWNER.explain("登録簿の所有世代と終了したturnを確認できません"))

    async def _restore_source(self, manager: Any, source: MoveSource) -> None:
        identifier = source.session.session_id
        self._drop_closed_resource(source)
        if source.session.engine == "codex":
            manager._service_paused.add(identifier)
        try:
            if identifier in self._uncertain:
                await self._check_restore_owner(manager, source)
            await source.confirm_owner(self._runtime)
        except (PermissionError, RuntimeError, KeyError) as error:
            self._pending_restores[identifier] = source
            self._uncertain[identifier] = str(error)
            raise
        except OSError, EOFError, asyncio.CancelledError:
            if source.session.engine == "codex":
                self._pending_restores[identifier] = source
            raise
        self._pending_restores[identifier] = source
        await source.restore()
        await self.gate.resume_session(identifier)
        self._uncertain.pop(identifier, None)
        self._pending_restores.pop(identifier, None)
        if source.session.engine == "codex":
            manager._service_paused.discard(identifier)

    def prepare_move(self, packet: dict) -> dict:
        _restore_caller(packet["caller"])
        session = service_state.restore(packet["session"])
        transfer = packet["transfer_id"]
        if not isinstance(transfer, str) or len(transfer) != 32:
            raise ValueError("移譲の識別子が不正です")
        received = self._received.get(session.session_id)
        if self._conversation(session.session_id) is not None and (received is None or received[0] != transfer):
            raise ValueError(Check.OWNER.explain("移譲先が既に同じsessionを所有しています"))
        incoming = self._incoming.get(session.session_id)
        lock = self._locks.get(session.session_id)
        if incoming is not None and incoming["transfer_id"] != transfer and lock is not None and lock.locked():
            raise ValueError(Check.OWNER.explain("先行する所有移譲が処理中です"))
        self._incoming[session.session_id] = packet
        return {"prepared": True, "session_id": session.session_id}

    def move_status(self, identifier: str, transfer: str) -> dict:
        incoming = self._incoming.get(identifier)
        received = self._received.get(identifier)
        return {
            "owned": received is not None and received[0] == transfer,
            "prepared": incoming is not None and incoming["transfer_id"] == transfer,
        }

    async def abort_move(self, identifier: str, transfer: str) -> dict:

        async with self._locks.setdefault(identifier, asyncio.Lock()):
            received = self._received.get(identifier)
            if received is not None and received[0] == transfer:
                return {"owned": True}
            incoming = self._incoming.get(identifier)
            if incoming is not None and incoming["transfer_id"] == transfer:
                self._incoming.pop(identifier, None)
            return {"owned": False}

    async def accept(self, packet: dict) -> dict:
        transfer = packet["transfer_id"]
        identifier = service_state.restore(packet["session"]).session_id
        received = self._received.get(identifier)
        if received is not None and received[0] == transfer:
            return {"owned": True}
        if self._incoming.get(identifier) != packet:
            raise ValueError(Check.OWNER.explain("移譲の受入予約がありません"))
        async with self.gate.admit(new_turn=True, session_id=identifier):
            return await self._accept(packet)

    async def _accept(self, packet: dict) -> dict:
        caller = _restore_caller(packet["caller"])
        params = CallToolRequestParams(name="list", arguments={})
        with runtime_environment.bind(caller):
            async with self.managers.scope(params, identifier_override=packet["parent"]) as manager:
                session = service_state.restore(packet["session"])
                identifier = session.session_id
                async with self._locks.setdefault(identifier, asyncio.Lock()):
                    if self._incoming.get(identifier) != packet:
                        raise ValueError(Check.OWNER.explain("移譲の受入予約は解除されています"))
                    if identifier in manager.sessions:
                        return {"owned": True}
                    owner = session_registry.owner_process()
                    if owner is None:
                        raise RuntimeError("移譲先のプロセス識別を取得できません")
                    transferred = await run_file_operation(
                        session_registry.transfer_owner,
                        identifier,
                        (packet["source"]["server_instance"], session.turn_seq),
                        owner,
                        self.target["server_instance"],
                    )
                    if not transferred:
                        raise RuntimeError("登録簿の所有が移譲元と一致しません。旧結果を保持します")
                    api_credits.merge_caller_observations(caller.credit_shortages)
                    manager.sessions[identifier] = session
                    manager._service_paused.add(identifier)
                    session.publish_registry = True
                    self._received[identifier] = packet["transfer_id"], packet["source"]
                    self._pending_adoptions[identifier] = packet
                    self._incoming.pop(identifier, None)
                    manager._schedule_session_expiry(session)
                    await self._finish_adoption(identifier)
                    return {"owned": True}
