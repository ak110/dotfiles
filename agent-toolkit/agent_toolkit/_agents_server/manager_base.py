from __future__ import annotations

import asyncio
import dataclasses
import datetime
import json
import logging
import pathlib
from typing import Any

from agent_toolkit._agents_server import (
    backends,
    caller_conversation,
    engine_availability,
    launch_models,
    manager_types,
    session_identity,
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
from agent_toolkit._common import (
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
    """担当の会話を動かす処理の土台。状態はメモリーにだけ持ち、保存は`runner`が担う。  pyfltr: allow-comment"""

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
        self._retention_timers: dict[str, asyncio.TimerHandle] = {}
        self._resource_release_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_sends: dict[str, set[asyncio.Task[Any]]] = {}
        self._in_flight_starts: dict[str, asyncio.Future[manager_types.Started]] = {}
        self._completed_start_responses: dict[str, manager_types.Started] = {}
        self._force_stopping: set[str] = set()
        self._candidate_tasks: set[asyncio.Task[None]] = set()
        self._validate_session_id = session_identity.identity_validator(self.sessions, None, self.expired_sessions)
        add_terminal_listener(self._carry_over_unavailable_candidate)
        add_terminal_listener(self._schedule_session_expiry)
        add_lifecycle_listener(self._cancel_expiry_on_start)

    def _cancel_retention_timer(self, session_id: str) -> None:
        """再開・明示解放により不要になった期限通知を取り消す。"""
        timer = self._retention_timers.pop(session_id, None)
        if timer is not None:
            timer.cancel()

    def _cancel_expiry_on_start(self, session: SessionState, event: LifecycleEvent) -> None:
        """同じsessionで次のturnを始めたら、旧turnの保持期限を取り消す。"""
        if event == "start" and self.sessions.get(session.session_id) is session:
            self._cancel_retention_timer(session.session_id)

    def _schedule_session_expiry(self, session: SessionState) -> None:
        """終了の確定時に期限通知を登録し、ツール照会のないsessionも解放する。"""
        if self.sessions.get(session.session_id) is not session or session.retention_deadline is None:
            return
        self._cancel_retention_timer(session.session_id)
        self._retention_timers[session.session_id] = asyncio.get_running_loop().call_at(
            session.retention_deadline, self._expire_retained_session, session
        )

    def _expire_retained_session(self, session: SessionState) -> None:
        """期限通知が指す同じ終了状態だけを解放し、再開後のturnを解放しない。"""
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
        """解放taskの失敗を記録し、成功済みのtaskを保持しない。"""
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOG.error("保持期限に到達したsessionの資源解放に失敗しました: %s", error, exc_info=error)
        elif self._resource_release_tasks.get(session_id) is task:
            del self._resource_release_tasks[session_id]

    async def _wait_for_resource_release(self, session_id: str) -> None:
        """期限解放が進行中なら完了を待ち、再開したthreadを遅れて解放する競合を防ぐ。"""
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
        """終了したsessionがengineの可用性を理由に失敗した場合、その除外理由をengineのbackendから得る。"""
        backend_type = backends.backend_class(session.engine)
        return None if backend_type is None else backend_type.unavailable_reason(session)

    def _expire_session(self, session_id: str) -> None:
        """期限に到達したsession本体を解放し、再開状態を保持する。  pyfltr: allow-comment"""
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
            # 解放に失敗したbackendを、閉じる時に再試行できる所有状態へ戻し、期限の自動再発火は抑える。  pyfltr: allow-comment
            if self.expired_sessions.get(session.session_id) is resume_state:
                self.expired_sessions.pop(session.session_id)
                session.retention_deadline = None
                self.sessions[session.session_id] = session
            raise

    def launcher_session_id(self) -> str | None:
        """起動する担当の委譲元の会話を返す。  pyfltr: allow-comment"""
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
        context = caller_conversation.launcher_record(launcher)
        if context["status"] != "resolved":
            return None
        engine = context["record_engine"]
        try:
            # 数百MBになる記録を、起動のたびに全て読まない。最新のモデルは末尾の近くにある。  pyfltr: allow-comment
            for line in record_tail.lines_from_end(pathlib.Path(context["record_path"])):
                entry = json.loads(line)
                if isinstance(entry, dict) and (model := runtime_identity.observed_model(entry, engine)):
                    return engine, model
        except OSError, UnicodeError, json.JSONDecodeError:
            _LOG.warning(
                "助言依頼用の委譲元モデルを解決できないため、この起動では助言依頼の通知を省きます: session_id=%s。"
                "記録%sの読取権限と、UTF-8のJSON Linesとして読めるかを確認してください",
                launcher,
                context["record_path"],
                exc_info=True,
            )
        return None

    def _carry_over_unavailable_candidate(self, session: SessionState) -> None:
        """可用性を理由に終了した候補を、同じ起動条件の次回へ引き継ぐ。

        終了時の結果が確定した時点の通知として`SessionState.touch`から呼ぶ。
        結果本文の受領、`stop`による破棄、保持期限切れのいずれの場合も記録を保存できるよう、
        記録の契機を終了の確定点だけに置く。共有の通知先は全managerへ届くため、
        自身が保持するsessionだけを記録の対象とする。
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
        """保存失敗も呼出元へ渡し、観測済みのtaskを保持し続けない。"""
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
    if session.gemini_connection == "credits" and "HTTP 402" in reason:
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
