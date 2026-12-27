from __future__ import annotations

import asyncio
import dataclasses
import datetime
import logging
import pathlib
from typing import Any

from agent_toolkit._agents_server import (
    backends,
    engine_availability,
    gemini,
    launch_models,
    launcher_records,
    manager_types,
    session_identity,
    turn_state,
)
from agent_toolkit._agents_server.file_operations import finish_task, run_file_operation
from agent_toolkit._agents_server.state import (
    LifecycleEvent,
    ModelCandidate,
    ResumePrompt,
    SessionResumeState,
    SessionState,
    selected_candidate,
)
from agent_toolkit._agents_server.state_publication import add_lifecycle_listener, add_terminal_listener
from agent_toolkit._atk import claude_connection_plan
from agent_toolkit._common import (
    record_rows,
    record_tail,
    recorded_process,
    runtime_identity,
    session_registry,
    stop_reasons,
)


@dataclasses.dataclass
class PendingResume:
    state: SessionResumeState
    task: asyncio.Task[SessionState]
    prompt: ResumePrompt
    previous_result: manager_types.StoppedResult | None = None

    @property
    def delivery(self) -> str:
        return self.prompt.delivery

    def discard_previous_result(self) -> None:
        self.previous_result = None

    def take_previous_result(self) -> manager_types.StoppedResult | None:
        result = self.previous_result
        self.discard_previous_result()
        return result


_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


class ManagerBase:
    def __init__(
        self, *, launcher: str | None = None, root_session_id: str | None = None, log_directory: pathlib.Path | None = None
    ) -> None:
        self._launcher = launcher
        self._root_session_id = root_session_id
        self._log_directory = log_directory
        self.sessions: dict[str, SessionState] = {}
        self.expired_sessions: dict[str, SessionResumeState] = {}
        self._pending_resumes: dict[str, PendingResume] = {}
        self._condition = asyncio.Condition()
        self._resume_locks: dict[str, asyncio.Lock] = {}
        self._backends: dict[str, backends.Backend] = {}
        self._auto_resume_in_flight: set[str] = set()
        self._recovery_checks: dict[
            str, tuple[turn_state.ResultHold, asyncio.Task[claude_connection_plan.Decision | None]]
        ] = {}
        self._waiting_checks: dict[str, float] = {}
        self._connection_waits: dict[str, float] = {}
        self._retention_timers: dict[str, asyncio.TimerHandle] = {}
        self._resource_release_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_sends: dict[str, set[asyncio.Task[Any]]] = {}
        self._force_stopping: set[str] = set()
        self._candidate_tasks: set[asyncio.Task[None]] = set()
        self._validate_session_id = session_identity.identity_validator(self.sessions, None, self.expired_sessions)
        add_terminal_listener(self._carry_over_unavailable_candidate)
        add_terminal_listener(self._schedule_session_expiry)
        add_lifecycle_listener(self._cancel_expiry_on_start)

    def _cancel_retention_timer(self, session_id: str) -> None:
        timer = self._retention_timers.pop(session_id, None)
        if timer is not None:
            timer.cancel()

    def _cancel_expiry_on_start(self, session: SessionState, event: LifecycleEvent) -> None:
        if event == "start" and self.sessions.get(session.session_id) is session:
            self._cancel_retention_timer(session.session_id)

    def _schedule_session_expiry(self, session: SessionState) -> None:
        if self.sessions.get(session.session_id) is not session or session.retention_deadline is None:
            return
        self._cancel_retention_timer(session.session_id)
        self._retention_timers[session.session_id] = asyncio.get_running_loop().call_at(
            session.retention_deadline, self._expire_retained_session, session
        )

    def _expire_retained_session(self, session: SessionState) -> None:
        if self.sessions.get(session.session_id) is not session:
            return
        if session.reply_start_pending:
            self._retention_timers[session.session_id] = asyncio.get_running_loop().call_later(
                1.0, self._expire_retained_session, session
            )
            return
        if session.retention_deadline is None:
            return
        if asyncio.get_running_loop().time() < session.retention_deadline:
            self._schedule_session_expiry(session)
            return
        self._expire_session(session.session_id)

    def _finish_resource_release(self, session_id: str, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOG.error("保持期限に到達したセッションの資源解放に失敗しました: %s", error, exc_info=error)
        elif self._resource_release_tasks.get(session_id) is task:
            del self._resource_release_tasks[session_id]

    async def _wait_for_resource_release(self, session_id: str) -> None:
        task = self._resource_release_tasks.get(session_id)
        if task is not None:
            try:
                await finish_task(task)
            finally:
                if task.done() and self._resource_release_tasks.get(session_id) is task:
                    del self._resource_release_tasks[session_id]

    def _backend(self, engine: str) -> backends.Backend:
        backend = self._backends.get(engine)
        if backend is None:
            backend = backends.create_backend(
                engine,
                self.sessions,
                self._condition,
                expire_session=self._expire_session,
                root_session_id=self._root_session_id,
                log_directory=self._log_directory,
                validate_session_id=self._validate_session_id,
            )
            self._backends[engine] = backend
        return backend

    @staticmethod
    def _unavailable_reason(session: SessionState) -> str | None:
        backend_type = backends.backend_class(session.engine)
        return None if backend_type is None else backend_type.unavailable_reason(session)

    def _expire_session(self, session_id: str) -> None:
        self._cancel_retention_timer(session_id)
        session = self.sessions.pop(session_id, None)
        if session is not None:
            resume_state = SessionResumeState.from_session(session)
            task = asyncio.create_task(self._release_expired_session(session, resume_state))
            self._resource_release_tasks[session_id] = task
            task.add_done_callback(lambda completed: self._finish_resource_release(session_id, completed))
            self.expired_sessions[session_id] = resume_state

    async def _release_expired_session(self, session: SessionState, resume_state: SessionResumeState) -> None:
        try:
            await self._backend(session.engine).release_session(session)
            if session.engine != "codex" and session.executor_process is not None and session.executor_process.exists():
                failure = await run_file_operation(recorded_process.stop_recorded_executor, session.executor_process)
                if failure is not None:
                    raise RuntimeError(f"保持期限に到達した委譲先CLIを停止できない: {failure}")
            if self.expired_sessions.get(session.session_id) is resume_state:
                self.expired_sessions[session.session_id] = SessionResumeState.from_session(session)
        except BaseException:
            if self.expired_sessions.get(session.session_id) is resume_state:
                self.expired_sessions.pop(session.session_id)
                session.retention_deadline = None
                self.sessions[session.session_id] = session
            raise

    def launcher_session_id(self) -> str | None:
        return self._launcher

    def launcher_model(self) -> tuple[str, str] | None:
        launcher = self.launcher_session_id()
        if launcher is None:
            return None
        resolution = session_registry.resolve_conversation(launcher)
        info = resolution.resume_info or resolution.handoff_info
        if info is not None:
            return (info.engine, info.model) if info.model else None
        if resolution.state != session_registry.Resolution.MISSING:
            return None
        context = launcher_records.launcher_record(launcher)
        if context["status"] != "resolved":
            return None
        engine = context["record_engine"]
        try:
            for line in record_tail.lines_from_end(pathlib.Path(context["record_path"])):
                entry = record_rows.decode_row(line)
                if entry is not None and (model := runtime_identity.observed_model(entry, engine)):
                    return engine, model
        except OSError:
            _LOG.warning(
                "助言依頼用の委譲元モデルを解決できないため、この起動では助言依頼の通知を省きます: session_id=%s。"
                "記録%sの読取権限を確認してください",
                launcher,
                context["record_path"],
                exc_info=True,
            )
        return None

    def _carry_over_unavailable_candidate(self, session: SessionState) -> None:
        """終了時の結果が確定した時点の通知として`SessionState.touch`から呼ぶ。
        結果本文の受領、`stop`による破棄、保持期限切れのいずれの場合も記録を保存できるよう、記録の契機を終了の確定点
        だけに置く。 pyfltr: allow-comment(判断の理由)
        """
        if self.sessions.get(session.session_id) is not session:
            return
        candidate = selected_candidate(session)
        reason = self._unavailable_reason(session)
        if reason is None or candidate is None or session.model_type is None:
            return
        task = asyncio.create_task(run_file_operation(_record_carried_over, session, candidate, reason))
        self._candidate_tasks.add(task)
        task.add_done_callback(self._finish_candidate_record)

    def _finish_candidate_record(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOG.error("候補除外記録の保存に失敗しました", exc_info=error)
        else:
            self._candidate_tasks.discard(task)

    async def _drain_candidate_records(self) -> None:
        tasks = tuple(self._candidate_tasks)
        try:
            if tasks:
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
        finally:
            self._candidate_tasks.difference_update(task for task in tasks if task.done())

    async def _notify_waiters(self) -> None:
        async with self._condition:
            self._condition.notify_all()


def _record_carried_over(session: SessionState, candidate: ModelCandidate, reason: str) -> None:
    assert session.model_type is not None
    if gemini.credits_depleted(session.gemini_connection, reason):
        return
    if engine_availability.is_unstarted_connection_failure(
        engine=session.engine,
        status=session.status,
        error=session.error,
        turn_seq=session.turn_seq,
        model_output_observed=session.model_output_observed,
    ):
        return
    now = datetime.datetime.now(datetime.UTC)
    stop_reasons.record(
        session.model_type,
        session.launch_kind,
        candidate,
        reason,
        now=now,
        retain_until=engine_availability.limit_retained_until(session, now),
        scope=launch_models.session_scope(session) if reason == engine_availability.ENGINE_MODEL_REJECTED_REASON else None,
    )
