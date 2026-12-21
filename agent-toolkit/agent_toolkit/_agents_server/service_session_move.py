from __future__ import annotations

import asyncio
import logging
import pathlib
import weakref
from abc import abstractmethod
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import psutil
from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import (
    api_credits,
    retained_results,
    service_io,
    service_move_pacing,
    service_rpc,
    service_start_requests,
    service_state,
    service_turns,
    shared_layout,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.service_move_pacing import UnsentMoveFailure, move_identity
from agent_toolkit._agents_server.service_move_source import MoveSource
from agent_toolkit._common import agents_generation_index, runtime_environment, session_launchers, session_registry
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

    def _excluded_moves(self) -> dict[str, tuple[int, str | None, str]]:
        return self.__dict__.setdefault("_move_excluded", {})

    def _dead_targets(self) -> set[str]:
        return self.__dict__.setdefault("_dead_move_targets", set())

    def _note_dead_target(self, process: str) -> None:
        dead = self._dead_targets()
        if len(dead) >= 16 and process not in dead:
            dead.clear()
        dead.add(process)

    def _active_move_target(self, identifier: str) -> dict[str, Any]:
        if (pending := self._pending_restores.get(identifier)) is not None and pending.reservation is not None:
            return pending.reservation[0]
        return self._current()

    def _ownership_status(self, identifier: str) -> str:
        if identifier in self._uncertain:
            return "uncertain(所有未確定・解放せず保持)"
        if (pending := self._pending_restores.get(identifier)) is not None and pending.reservation is not None:
            return "reserved_unconfirmed(移譲先予約あり・所有未確定・解放せず保持)"
        if self._conversation(identifier) is not None:
            return "local_confirmed(この世代の所有を確認済み)"
        return "moved_or_released(この世代の保持なし)"

    def _exclude_from_retry(
        self,
        identifier: str,
        session: Any,
        reason: str,
        *,
        target: Mapping[str, Any] | None = None,
    ) -> None:
        excluded = self._excluded_moves()
        key = (session.turn_seq, session.turn_id, reason)
        already = excluded.get(identifier) == key
        excluded[identifier] = key
        previous = self._move_backoff.pop(identifier, None)
        if not already:
            effective = target if target is not None else self._active_move_target(identifier)
            _LOG.warning(
                "会話の移譲の自動再試行を停止します: session_id=%s turn_seq=%s target_generation=%s target_process=%s "
                "failures=%d reason=%s ownership=%s",
                identifier,
                session.turn_seq,
                effective.get("generation") or "-",
                effective.get("process") or "-",
                0 if previous is None else previous.failures,
                reason,
                self._ownership_status(identifier),
            )

    async def _confirmed_successor(self, parent: str, conversation: Conversation, identifier: str) -> str | None:
        if (successor := conversation.handoff_successors.get(identifier)) is not None:
            return successor
        if not session_launchers.valid_launcher(identifier):
            return None
        state_root = self.directory.parent.parent
        if (
            registered := await run_file_operation(session_registry.handoff_successor, identifier, state_root=state_root)
        ) is not None:
            return registered
        start_requests = getattr(self, "start_requests", None)
        if start_requests is None:
            return None
        handoff_owners_fn = getattr(self, "_handoff_owners", None)
        owners = (
            await handoff_owners_fn(parent, identifier, manager=conversation.manager)
            if callable(handoff_owners_fn)
            else {parent}
        )
        record = await start_requests.read_owned_handoff(owners, identifier)
        return service_start_requests.handoff_successor(record) if record is not None else None

    def _move_waiting(self, identifier: str) -> bool:
        found = self._conversation(identifier)
        if found is None:
            self._excluded_moves().pop(identifier, None)
            self._move_backoff.pop(identifier, None)
            return False
        session = found[1].manager.sessions[identifier]
        if (excluded := self._excluded_moves().get(identifier)) is not None:
            if (session.turn_seq, session.turn_id) == excluded[:2]:
                return True
            self._excluded_moves().pop(identifier, None)
        pending = self._pending_restores.get(identifier)
        if pending is None or pending.reservation is None:
            current = self._current()
            if (
                current.get("generation") != self.generation
                and isinstance(proc := current.get("process"), str)
                and proc in self._dead_targets()
            ):
                return True
        if (backoff := self._move_backoff.get(identifier)) is None:
            return False
        target = self._active_move_target(identifier)
        identity = service_move_pacing.move_identity(session, target)
        if backoff.stopped:
            if backoff.identity is None or identity == backoff.identity:
                return True
            self._move_backoff.pop(identifier, None)
            return False
        if backoff.identity is not None and identity != backoff.identity:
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
        if identifier in self._excluded_moves():
            return
        found = self._conversation(identifier)
        target = self._active_move_target(identifier)
        identity = None if found is None else service_move_pacing.move_identity(found[1].manager.sessions[identifier], target)
        backoff = service_move_pacing.failed(self._move_backoff.get(identifier), error, service_move_pacing.now(), identity)
        self._move_backoff[identifier] = backoff
        if backoff.stopped:
            if backoff.stopped_now:
                unsent = isinstance(error, service_move_pacing.UnsentMoveFailure)
                turn_seq = identity.turn_seq if identity is not None else "-"
                target_gen = (identity.generation if identity is not None else target.get("generation")) or "-"
                target_proc = (identity.process if identity is not None else target.get("process")) or "-"
                _LOG.warning(
                    "%s移譲の自動再試行を停止します: session_id=%s turn_seq=%s target_generation=%s target_process=%s "
                    "failures=%d reason=%s detail=%s ownership=%s",
                    "未対応の会話状態の" if unsent else "失敗が続く会話の",
                    identifier,
                    turn_seq,
                    target_gen,
                    target_proc,
                    backoff.failures,
                    "unsupported_state_enum" if unsent else type(error).__name__,
                    error,
                    self._ownership_status(identifier),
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
                    await self._drop_dead_origin_resource(pending)
                    if await self._can_forget_failed_move(manager, pending):
                        return await self._finish_move(manager, pending)
                    if pending.reservation is not None:
                        try:
                            result = await self._resolve_move(manager, pending)
                        except Exception:
                            if (successor := await self._confirmed_successor(parent, conversation, identifier)) is not None:
                                reserved_target = pending.reservation[0] if pending.reservation is not None else current
                                self._exclude_from_retry(
                                    identifier,
                                    pending.session,
                                    f"handoff_succeeded:{successor}",
                                    target=reserved_target,
                                )
                            raise
                        if (
                            not result["moved"]
                            and (successor := await self._confirmed_successor(parent, conversation, identifier)) is not None
                        ):
                            self._exclude_from_retry(
                                identifier, pending.session, f"handoff_succeeded:{successor}", target=current
                            )
                        return result
                    try:
                        await self._restore_source(manager, pending)
                    except Exception:
                        if (successor := await self._confirmed_successor(parent, conversation, identifier)) is not None:
                            self._exclude_from_retry(
                                identifier, pending.session, f"handoff_succeeded:{successor}", target=current
                            )
                        raise
                    if (successor := await self._confirmed_successor(parent, conversation, identifier)) is not None:
                        self._exclude_from_retry(identifier, pending.session, f"handoff_succeeded:{successor}", target=current)
                    return {"moved": False}
                if not source_is_current and not self._ended_turn(session):
                    return {"moved": False}
                client = self._client(backend, identifier)
                if source_is_current and (client is None or not client.transferred):
                    return {"moved": False}
                if not source_is_current:
                    probe = MoveSource(client, backend, session)
                    if await self._can_forget_transferred_move(manager, probe):
                        return await self._finish_move(manager, probe)
                    if (successor := await self._confirmed_successor(parent, conversation, identifier)) is not None:
                        self._exclude_from_retry(identifier, session, f"handoff_succeeded:{successor}", target=current)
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
                sending_prepare = False
                try:
                    await source.save_control_state(manager)
                    caller = _caller_payload(conversation.caller)
                    preparing_packet = True
                    packet = await source.packet(self.target, parent, caller)
                    preparing_packet = False
                    sending_prepare = True
                    prepared = await service_rpc.request(current, "prepare_move", packet)
                    sending_prepare = False
                except (Exception, asyncio.CancelledError) as error:
                    if (
                        sending_prepare
                        and isinstance(error, (OSError, EOFError))
                        and isinstance(target_proc := current.get("process"), str)
                        and target_proc
                        and await run_file_operation(
                            agents_generation_index.observe_generation_process, self.directory, target_proc
                        )
                        is False
                    ):
                        self._note_dead_target(target_proc)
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
                    ):
                        raise UnsentMoveFailure(error, move_identity(session, current)) from error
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

    def _source_resource(self, source: MoveSource) -> service_io.Resource | None:
        runtime = self._runtime
        if runtime is None:
            return None
        if source.descriptor is not None:
            return service_io.Resource.attach(runtime, source.descriptor)
        client = source.client or self._client(source.backend, source.session.session_id)
        resource = getattr(client, "resource", None)
        return resource if isinstance(resource, service_io.Resource) else None

    def _raw_resource_held_locally(self, source: MoveSource) -> bool:
        self._drop_closed_resource(source)
        resource = self._source_resource(source)
        if resource is None:
            return False
        runtime = self._runtime
        if runtime is not None and resource.local:
            if not runtime.broker.registered(resource.identifier):
                return False
            owner = runtime.broker.owners().get(resource.identifier)
            return owner is None or owner == runtime.owner
        return True

    def _local_failed_move_is_idle(self, manager: Any, source: MoveSource, *, require_pending: bool = True) -> bool:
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
            and (not require_pending or self._pending_restores.get(identifier) is source)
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
            and not self._raw_resource_held_locally(source)
        )

    def _registry_confirms_transferred(self, record: session_registry.SessionResolution, turn_seq: int) -> bool:
        old_instance = self.target.get("server_instance")
        if record.resume_pending or not old_instance or not record.server_instance or record.recorded_turn_seq is None:
            return False
        if record.server_instance == old_instance or record.recorded_turn_seq < turn_seq:
            return False
        if record.state is session_registry.Resolution.RELEASED:
            return record.released_reason is not None and record.released_at is not None
        return record.state in (session_registry.Resolution.TERMINAL, session_registry.Resolution.RUNNING) and (
            record.owner_process is not None or record.inferred_terminal
        )

    def _registry_excludes_failed_move(self, record: session_registry.SessionResolution, turn_seq: int) -> bool:
        if self._registry_confirms_transferred(record, turn_seq):
            return True
        old_instance = self.target.get("server_instance")
        if record.resume_pending or not old_instance or not record.server_instance or record.recorded_turn_seq is None:
            return False
        return (
            record.state is session_registry.Resolution.RELEASED
            and record.recorded_turn_seq >= turn_seq
            and record.released_reason is not None
            and record.released_at is not None
        )

    async def _can_forget_transferred_move(self, manager: Any, source: MoveSource) -> bool:
        identifier = source.session.session_id
        state_root = self.directory.parent.parent
        record = await run_file_operation(session_registry.resolve, identifier, state_root=state_root)
        if not self._registry_confirms_transferred(record, source.turn_seq):
            return False
        await self._drop_dead_origin_resource(source)
        if not self._local_failed_move_is_idle(manager, source, require_pending=False):
            return False
        fresh = await run_file_operation(session_registry.resolve, identifier, state_root=state_root)
        return (
            fresh == record
            and self._registry_confirms_transferred(fresh, source.turn_seq)
            and self._local_failed_move_is_idle(manager, source, require_pending=False)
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
        transferred = self._registry_confirms_transferred(record, source.turn_seq)
        finalized = session.finalized_at
        if not transferred:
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
                    await run_file_operation(
                        retained_results.result_state, path, (source.turn_seq, finalized), inspect_only=True
                    )
                    != "consumed"
                ):
                    return False
        fresh = await run_file_operation(session_registry.resolve, identifier, state_root=state_root)
        return (
            fresh == record
            and self._registry_excludes_failed_move(fresh, source.turn_seq)
            and session.finalized_at == finalized
            and (transferred or finalized is not None or not (session.result_available or session.result_delivered))
            and self._local_failed_move_is_idle(manager, source)
        )

    async def _resolve_move(self, manager: Any, source: MoveSource) -> dict:
        assert source.reservation is not None
        target, transfer = source.reservation
        identifier = source.session.session_id
        ticket = {"session_id": identifier, "transfer_id": transfer}
        abort_replied = False
        try:
            status = await service_rpc.request(target, "move_status", ticket)
            if status.get("prepared") is True and status.get("owned") is False:
                source.abort_requested = True
                status = await service_rpc.request(target, "abort_move", ticket)
                abort_replied = True
        except OSError, EOFError, RuntimeError:
            if identifier not in self._uncertain or not target.get("server_instance") or self._updates:
                raise
            alive = await run_file_operation(
                agents_generation_index.observe_generation_process, self.directory, target.get("process")
            )
            if alive is not False:
                raise
            if isinstance(target_proc := target.get("process"), str) and target_proc:
                self._note_dead_target(target_proc)
            return await self._settle_unaccepted(manager, source, target)
        no_reservation = status.get("prepared") is False or (abort_replied and "prepared" not in status)
        if no_reservation and status.get("owned") is True:
            return await self._finish_move(manager, source)
        if not no_reservation or not source.abort_requested or status.get("owned") is not False:
            raise RuntimeError("移譲先で引き取りも予約も確認できません")
        return await self._settle_unaccepted(manager, source, target)

    async def _settle_unaccepted(self, manager: Any, source: MoveSource, target: dict) -> dict:
        """未引き取り・移譲先消失の会話を最新の所有記録に従い確定・手放し・旧側復帰で決着させる。  pyfltr: allow-comment"""
        identifier = source.session.session_id
        await self._drop_dead_origin_resource(source)
        if await self._can_forget_failed_move(manager, source):
            return await self._finish_move(manager, source)
        if identifier in self._uncertain:
            await self._check_restore_owner(manager, source)
        return await self._return_ownership(manager, source, target)

    def _drop_closed_resource(self, source: MoveSource) -> None:
        """この世代のbrokerが閉じ終えた生I/Oの参照を、descriptor作成前も含めて外す。  pyfltr: allow-comment

        brokerは閉じ終えた資源だけを登録から消すため、登録がなければ止める実行も戻す所有もない。
        参照を残すと所有を戻す操作やacknowledgeが`KeyError`で失敗し続け、会話を移すことも手放すこともできない
        （2026-12-18・2026-12-21、終了した会話の移譲が約1分ごとに失敗し続けた）。
        """
        runtime = self._runtime
        resource = self._source_resource(source)
        if runtime is None or resource is None:
            return
        if not resource.local or runtime.broker.registered(resource.identifier):
            return
        identifier = source.session.session_id
        _LOG.warning("閉じ終えた生I/Oの参照を外して移譲を続けます: session_id=%s resource=%s", identifier, resource.identifier)
        source.release_references()
        self._ended_sdk_clients.pop(identifier, None)

    async def _drop_dead_origin_resource(self, source: MoveSource) -> None:
        """元世代のプロセスと実行中CLIがともに終了した別世代起源の生I/O参照を外す。  pyfltr: allow-comment"""
        self._drop_closed_resource(source)
        resource = self._source_resource(source)
        if resource is None or resource.local:
            return
        if (source.session.executor_process is not None and source.session.executor_process.exists()) or not self._ended_turn(
            source.session
        ):
            return
        origin_alive = await run_file_operation(
            agents_generation_index.observe_generation_process, self.directory, resource.origin.get("process")
        )
        if origin_alive is not False:
            return
        pid = source.descriptor.get("pid") if isinstance(source.descriptor, dict) else None
        if isinstance(pid, int) and await run_file_operation(psutil.pid_exists, pid):
            return
        identifier = source.session.session_id
        _LOG.warning(
            "終了済みの元世代の生I/O参照を外して移譲を続けます: session_id=%s resource=%s origin_generation=%s",
            identifier,
            resource.identifier,
            resource.origin.get("generation"),
        )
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
        manager._service_paused.discard(identifier)
        self._pending_restores.pop(identifier, None)
        self._uncertain.pop(identifier, None)
        self._ended.pop(identifier, None)
        self._ended_sdk_clients.pop(identifier, None)
        self._move_backoff.pop(identifier, None)
        self._excluded_moves().pop(identifier, None)
        await manager.save_control_state()
        return {"moved": True}

    async def _check_restore_owner(self, manager: Any, source: MoveSource) -> None:
        identifier = source.session.session_id
        record = await run_file_operation(session_registry.resolve, identifier, state_root=self.directory.parent.parent)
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
        await self._drop_dead_origin_resource(source)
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
