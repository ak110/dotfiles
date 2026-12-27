from __future__ import annotations

import asyncio
import logging
from typing import Any, Self

from agent_toolkit._agents_server import (
    backends,
    effort_control,
    lifetime,
    logging_config,
    manager_send,
    manager_types,
    responses,
    resume_waits,
    state,
)
from agent_toolkit._agents_server.delivery_uncertainty import DEFAULT_SEND_MESSAGE_TIMEOUT
from agent_toolkit._agents_server.file_operations import finish_task, run_file_operation
from agent_toolkit._agents_server.session_errors import (
    KILL_NOT_DELIVERED_NEXT_ACTION,
    ActionableTimeoutError,
    SessionOwnerGoneError,
)
from agent_toolkit._agents_server.state import (
    DEFAULT_KILL_TIMEOUT,
    SessionState,
)
from agent_toolkit._agents_server.state_publication import (
    remove_lifecycle_listener,
    remove_terminal_listener,
)
from agent_toolkit._common import (
    process_tree,
    recorded_process,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")

START_AVAILABILITY_TIMEOUT = state.START_AVAILABILITY_TIMEOUT


def _drop_reserved_resume(session: SessionState) -> None:
    """残すと、止めた後に次のターンを始める。 pyfltr: allow-comment(判断の理由)"""
    if session.effort_resume_turn is not None:
        session.cancel_pending_effort_resume()
        session.touch()


class AgentsServerManager(manager_send.ManagerSend):
    _close_task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exception: object) -> None:
        await self.close()

    async def _process_auto_resume(self) -> None:
        await effort_control.resume_changed(self.sessions, self._send_auto)
        for session in [session for session in self.sessions.values() if session.awaiting_auto_resume]:
            await self._advance_child_session_wait(session)

    async def _await_start_outcome(self, session: SessionState, timeout: float | None = None) -> None:
        if timeout is None:
            timeout = START_AVAILABILITY_TIMEOUT
            if session.engine == "agy":
                timeout = min(timeout, state.AGY_START_AVAILABILITY_TIMEOUT)
        await super()._await_start_outcome(session, timeout)

    async def _kill_result_response_async(self, session: SessionState, *, kill_requested: bool) -> manager_types.Kill:
        response: dict[str, Any] = await self._result_response_async(session, include_progress=False)
        if "agent_message" in response and session.finalized_at is not None:
            if session.result_delivered:
                response = {"status": response["status"]}
            else:
                session.result_delivered = True
                session.touch()
        return {**response, "status": response["status"], "kill_requested": kill_requested}

    async def _force_kill(self, session_id: str, timeout: float) -> manager_types.Kill:
        if session_id in self._force_stopping:
            raise ActionableError(Check.OWNER.explain("強制停止の処理中です"), next_action="先行した停止の結果を確認する")
        session = self.sessions.get(session_id)
        pending = self._pending_resumes.get(session_id)
        sends = set(self._active_sends.get(session_id, ()))
        if session is None and pending is None and not sends:
            return await self._kill_with_interrupt(session_id, timeout)
        self._force_stopping.add(session_id)
        operations = sends
        if pending is not None:
            operations.add(pending.task)
            pending.prompt.close()
        if session is not None and session.auto_resume is not None and session.auto_resume.task is not None:
            session.auto_resume.cancelled = True
            operations.add(session.auto_resume.task)
        for task in operations:
            task.cancel()
        try:
            requested = bool(operations) or session is not None and (not session.terminal or not session.turn_completed)
            if requested or session is not None:
                owned = session
                if owned is None and pending is not None:
                    owned = SessionState(session_id, pending.state.cwd, engine=pending.state.engine)
                if owned is not None:
                    owned.interrupt_requested = True
                    _drop_reserved_resume(owned)
                    await self._release_force_target(owned)
                if operations:
                    await asyncio.gather(*operations, return_exceptions=True)
                session = self.sessions.get(session_id)
                # 取り消せずに終わった始め直しが、新しいエンジンを残していることがある。 pyfltr: allow-comment(判断の理由)
                if session is not None and (session is not owned or operations):
                    await self._release_force_target(session)
                finished = not operations and session is not None and session.status == "completed" and session.turn_completed
                if requested and session is not None and not finished:
                    session.clear_hold()
                    resume_waits.clear_usage_limit_wait(session)
                    session.status = "interrupted"
                    session.api_error = None
                    session.record_turn_completed()
                    session.touch()
            if session is None:
                if pending is not None and self._pending_resumes.get(session_id) is pending:
                    self._pending_resumes.pop(session_id, None)
                    self.expired_sessions.setdefault(session_id, pending.state)
                return {"status": "interrupted", "kill_requested": requested}
            return await self._kill_result_response_async(session, kill_requested=requested)
        finally:
            if current := self.sessions.get(session_id):
                current.interrupt_requested = False
            self._force_stopping.discard(session_id)
            await self._notify_waiters()

    async def _release_force_target(self, session: SessionState) -> None:
        executor = session.executor_process
        if session.engine != "codex" and executor is not None:
            failure = await run_file_operation(recorded_process.stop_recorded_executor, executor)
            if failure is not None:
                raise ActionableError(failure, next_action="停止できない理由を解消してforce付きkillを再試行する")
        await self._backend(session.engine).release_session(session)

    async def kill(
        self,
        session_id: str,
        timeout: float = DEFAULT_KILL_TIMEOUT,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout < 0:
            raise ActionableError(
                Check.MISTAKE.explain("timeout must be non-negative"),
                next_action="`timeout`を省略して270秒で待つか、0以上の秒数を指定する",
            )
        if force:
            with process_tree.FORCE_STOP.set(True):
                return dict(await self._force_kill(session_id, timeout))
        return dict(await self._kill_with_interrupt(session_id, timeout))

    async def _kill_with_interrupt(self, session_id: str, timeout: float) -> manager_types.Kill:
        observed_session = self.sessions.get(session_id)
        observed_turn = (
            None
            if observed_session is None
            else (observed_session.turn_seq, observed_session.terminal, observed_session.interrupt_requested)
        )
        await self._wait_for_resource_release(session_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout) if timeout > 0 else None
        delivery_deadline = deadline if deadline is not None else loop.time() + DEFAULT_SEND_MESSAGE_TIMEOUT
        pending = self._pending_resumes.get(session_id)
        if pending is not None:
            try:
                session, interrupt_requested = await self._cancel_pending_resume(
                    pending,
                    max(0.0, delivery_deadline - loop.time()),
                )
            except TimeoutError as exc:
                raise ActionableTimeoutError(
                    f"kill timed out: {session_id}; the interrupt request was not delivered",
                    next_action=KILL_NOT_DELIVERED_NEXT_ACTION,
                ) from exc
            if interrupt_requested:
                return await self._kill_result_response_async(session, kill_requested=True)
        else:
            if self._resolve_expired_session(session_id) is not None:
                return {"status": "expired", "kill_requested": False, "next_action": responses.EXPIRED_KILL_NEXT_ACTION}
            session = await self._get_session(session_id)
        if observed_session is session and observed_turn is not None and observed_turn[0] == session.turn_seq:
            _, started_terminal, requested_before_call = observed_turn
        else:
            started_terminal = session.terminal
            requested_before_call = session.interrupt_requested
        _drop_reserved_resume(session)
        if started_terminal and session.unstarted_auto_resume is None and not session.turn_control_lock.locked():
            return await self._kill_result_response_async(session, kill_requested=False)

        requested = requested_before_call
        backend = self._backend(session.engine)
        try:
            await asyncio.wait_for(
                session.turn_control_lock.acquire(),
                timeout=max(0.0, delivery_deadline - loop.time()),
            )
        except TimeoutError as exc:
            raise ActionableTimeoutError(
                f"kill timed out: {session_id}; the interrupt request was not delivered",
                next_action=KILL_NOT_DELIVERED_NEXT_ACTION,
            ) from exc
        try:
            _drop_reserved_resume(session)
            if (resume := session.unstarted_auto_resume) is not None:
                resume.cancel()
                requested = True
            if session.terminal:
                requested = requested or requested_before_call or session.interrupt_requested
            elif session.interrupt_requested:
                requested = True
            else:
                if backends.interrupt_requires_turn_id(session.engine) and not session.turn_id:
                    if timeout == 0:
                        raise ActionableError(
                            "the active Codex turn has no turn_id",
                            next_action="`timeout`へ正の秒数を指定して`atk agents kill`を再発行するか、"
                            "`atk agents wait`で終了を観測する",
                        )
                    assert deadline is not None
                    try:
                        async with self._condition:
                            await asyncio.wait_for(
                                self._condition.wait_for(lambda: bool(session.turn_id) or session.terminal),
                                timeout=max(0.0, deadline - loop.time()),
                            )
                    except TimeoutError as exc:
                        raise ActionableTimeoutError(
                            f"kill timed out: {session_id}; the interrupt request was not delivered",
                            next_action=KILL_NOT_DELIVERED_NEXT_ACTION,
                        ) from exc
                    if session.terminal:
                        return await self._kill_result_response_async(session, kill_requested=False)
                session.interrupt_requested = True
                session.touch()
                try:
                    await asyncio.wait_for(
                        backend.interrupt(session),
                        timeout=max(0.0, delivery_deadline - loop.time()),
                    )
                except SessionOwnerGoneError:
                    if not session.terminal:
                        session.clear_hold()
                        session.status = "interrupted"
                        session.error = None
                        session.record_turn_completed()
                    session.interrupt_requested = False
                    session.touch()
                    await self._notify_waiters()
                except TimeoutError:
                    session.interrupt_requested = False
                    session.touch()
                    await self._notify_waiters()
                    raise ActionableTimeoutError(
                        f"kill timed out: {session_id}; interrupt delivery is undetermined",
                        next_action=KILL_NOT_DELIVERED_NEXT_ACTION,
                    ) from None
                except Exception:
                    session.interrupt_requested = False
                    session.touch()
                    await self._notify_waiters()
                    raise
                requested = True
        finally:
            session.turn_control_lock.release()

        if not requested:
            return await self._kill_result_response_async(session, kill_requested=False)
        if timeout > 0:
            assert deadline is not None
            try:
                async with self._condition:
                    await asyncio.wait_for(
                        self._condition.wait_for(lambda: session.result_available),
                        timeout=max(0.0, deadline - loop.time()),
                    )
            except TimeoutError as exc:
                raise ActionableTimeoutError(
                    f"kill timed out: {session_id}; the interrupt request was delivered but the turn did not terminate",
                    next_action=(
                        "二重中断による状態不整合を防ぐため中断要求配送済みの`atk agents kill`は再発行せず、"
                        "`atk agents wait`で終了を観測する"
                    ),
                ) from exc
        return await self._kill_result_response_async(session, kill_requested=True)

    async def close(self) -> None:
        task = self._close_task
        if task is None or task.done() and (task.cancelled() or task.exception() is not None):
            task = self._close_task = asyncio.create_task(self._close())
        await finish_task(task)

    async def _close(self) -> None:
        remove_terminal_listener(self._schedule_session_expiry)
        remove_lifecycle_listener(self._cancel_expiry_on_start)
        for timer in self._retention_timers.values():
            timer.cancel()
        self._retention_timers.clear()
        for _, check in self._recovery_checks.values():
            check.cancel()
        backend_tasks = [asyncio.create_task(backend.close()) for backend in tuple(self._backends.values())]
        errors: list[Exception] = []
        if self._resource_release_tasks:
            outcomes = await lifetime.wait_for_shutdown(self._resource_release_tasks.values())
            errors.extend(outcome for outcome in outcomes if isinstance(outcome, Exception))
            self._resource_release_tasks.clear()
        pending_resumes = tuple(self._pending_resumes.values())
        for pending in pending_resumes:
            pending.discard_previous_result()
        resume_tasks = tuple(pending.task for pending in pending_resumes)
        for task in resume_tasks:
            if not task.done():
                task.cancel()
        if resume_tasks:
            await lifetime.wait_for_shutdown(resume_tasks)
        try:
            if backend_tasks:
                outcomes = await lifetime.wait_for_shutdown(backend_tasks)
                errors.extend(outcome for outcome in outcomes if isinstance(outcome, Exception))
        finally:
            remove_terminal_listener(self._carry_over_unavailable_candidate)
            try:
                await self._drain_candidate_records()
            except Exception as error:  # noqa: BLE001  # 失敗を集めて停止後にまとめて再送出する
                if errors:
                    errors[0].add_note(f"候補除外記録の保存にも失敗しました: {error}")
                else:
                    errors.append(error)
        if errors:
            for error in errors[1:]:
                errors[0].add_note(f"停止時の別の失敗: {error!r}")
            raise errors[0]
        await run_file_operation(logging_config.flush_logging)
