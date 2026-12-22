from __future__ import annotations

import asyncio
import copy
import dataclasses
import datetime
import json
import logging
import pathlib
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from agent_toolkit._agents_server import (
    backends,
    engine_availability,
    launch_models,
    manager_types,
    record_paths,
    resource_snapshot,
    result_projection,
    session_identity,
    shared_layout,
    shared_roots,
    status_file,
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
from agent_toolkit._agents_server.state_publication import add_lifecycle_listener, add_terminal_listener, add_touch_listener
from agent_toolkit._common import (
    record_tail,
    recorded_process,
    runtime_environment,
    runtime_identity,
    session_registry,
    unavailable_candidates,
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


_DEFAULT_STATUS_WRITER = object()


_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


class ManagerBase:
    def __init__(
        self,
        status_writer: status_file.StatusFileWriter | None | object = _DEFAULT_STATUS_WRITER,
        *,
        launcher_environment: Mapping[str, str] | None = None,
    ) -> None:
        environment = runtime_environment.environment() if launcher_environment is None else launcher_environment
        self._caller_context = runtime_environment.current()
        self._launcher_codex_thread_id = environment.get("CODEX_THREAD_ID")
        self.sessions: dict[str, SessionState] = (
            status_writer.sessions if isinstance(status_writer, status_file.StatusFileWriter) else {}
        )
        self.expired_sessions: dict[str, SessionResumeState] = (
            status_writer.expired_sessions if isinstance(status_writer, status_file.StatusFileWriter) else {}
        )
        self.stopped_sessions: dict[str, SessionResumeState] = {}
        self._pending_resumes: dict[str, PendingResume] = {}
        self._service_paused: set[str] = set()
        self._outgoing_moves: set[str] = set()
        self.release_by_owner: Callable[[str, session_registry.SessionResolution | None], Awaitable[bool]] | None = None
        self._recovery_initialized = False
        self._recovery_targets: set[str] = set()
        self._recovery_attempts: dict[str, asyncio.Task[SessionState]] = {}
        self._recovery_errors: dict[str, Exception] = {}
        self._condition = asyncio.Condition()
        self._resume_locks: dict[str, asyncio.Lock] = {}
        self._backends: dict[str, backends.Backend] = {}
        self._wait_timeouts: dict[str, float] = {}
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._auto_resume_task: asyncio.Task[None] | None = None
        self._auto_resume_in_flight: set[str] = set()
        self._retention_timers: dict[str, asyncio.TimerHandle] = {}
        self._resource_release_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_sends: dict[str, set[asyncio.Task[Any]]] = {}
        self._in_flight_starts: dict[str, asyncio.Future[manager_types.Started]] = {}
        self._completed_start_responses: dict[str, manager_types.Started] = {}
        self._force_stopping: set[str] = set()
        self._candidate_tasks: set[asyncio.Task[None]] = set()
        self._diagnostic_tasks: set[asyncio.Task[None]] = set()
        self._diagnostic_lock = asyncio.Lock()
        self._status_writer: status_file.StatusFileWriter | None
        if status_writer is _DEFAULT_STATUS_WRITER:
            identity = shared_roots.resolve_status_file_identity(environment)
            if identity is None:
                identity = shared_roots.create_process_root_identity()
            self._status_writer = status_file.StatusFileWriter(self.sessions, identity, expired_sessions=self.expired_sessions)
        else:
            assert status_writer is None or isinstance(status_writer, status_file.StatusFileWriter)
            self._status_writer = status_writer
        self._validate_session_id = session_identity.identity_validator(
            self.sessions,
            None if self._status_writer is None else self._status_writer.root_session_id,
            self.expired_sessions,
            self.stopped_sessions,
        )
        if self._status_writer is not None:
            add_touch_listener(
                self._status_writer.schedule, sessions=self.sessions, on_session=self._status_writer.schedule_session
            )
        add_terminal_listener(self._carry_over_unavailable_candidate)
        add_terminal_listener(self._schedule_session_expiry)
        add_lifecycle_listener(self._record_resources)
        add_lifecycle_listener(self._cancel_expiry_on_start)

    def _cancel_retention_timer(self, session_id: str) -> None:
        """再開・明示解放により不要になった期限通知を取り消す。"""
        timer = self._retention_timers.pop(session_id, None)
        if timer is not None:
            timer.cancel()

    async def save_control_state(self) -> None:
        if self._status_writer is not None:
            await self._status_writer.flush_async()
        else:
            await asyncio.gather(*(session.drain_registration() for session in tuple(self.sessions.values())))

    async def save_session_state(self, identifiers: set[str]) -> None:
        if self._status_writer is not None:
            await self._status_writer.flush_sessions(identifiers)
        else:
            await asyncio.gather(*(self.sessions[key].drain_registration() for key in identifiers if key in self.sessions))

    async def refresh_control_heartbeat(self) -> None:
        if self._status_writer is not None:
            await self._status_writer.flush_heartbeat()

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
        if session.reply_start_pending or session.session_id in self._outgoing_moves:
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

    def _record_resources(self, session: SessionState, event: LifecycleEvent) -> None:
        if self._status_writer is None or self.sessions.get(session.session_id) is not session:
            return
        task = asyncio.create_task(
            self._record_resource_snapshot(
                event,
                copy.copy(session),
                root_session_id=self._status_writer.root_session_id,
                sessions={key: copy.copy(value) for key, value in self.sessions.items()},
                state_root=self._status_writer.state_root,
            )
        )
        self._diagnostic_tasks.add(task)

    async def _record_resource_snapshot(self, *args: Any, **kwargs: Any) -> None:
        async with self._diagnostic_lock:
            await run_file_operation(resource_snapshot.record, *args, **kwargs)

    async def _drain_diagnostics(self) -> None:
        tasks = tuple(self._diagnostic_tasks)
        results = await asyncio.gather(*tasks, return_exceptions=True)
        self._diagnostic_tasks.difference_update(tasks)
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def _refresh_heartbeat(self) -> None:
        assert self._status_writer is not None
        while True:
            await asyncio.sleep(status_file.HEARTBEAT_INTERVAL_SECONDS)
            try:
                await self._status_writer.flush_async()
            except OSError:
                _LOG.exception(
                    "heartbeatの保存に失敗しました。次回の更新で再試行します: writer=%s sessions=%s",
                    self._status_writer.path,
                    sorted(self.sessions),
                )

    def _record_held_reply_undelivered(self, session_id: str, delivery_id: str, stage: str, reason: str) -> None:
        del session_id, delivery_id, stage, reason

    def has_held_replies(self, session_id: str | None = None) -> bool:
        for backend in self._backends.values():
            check = getattr(backend, "has_held_replies", None)
            if callable(check) and check(session_id) is True:
                return True
        return False

    def abandoned_turn(self, session: SessionState) -> bool:
        identifier = session.session_id
        if (
            session.engine != "claude"
            or session.status != "running"
            or session.hold is not None
            or session.live_tasks
            or session.live_child_session_ids
            or session.pending_tool_uses
            or session.registration_pending
            or session.turn_start_ambiguous
            or session.reply_start_pending
            or session.turn_control_lock.locked()
            or session.effort_resuming
            or session.effort_resume_turn is not None
            or identifier in self._service_paused
            or identifier in self._outgoing_moves
            or identifier in self._active_sends
            or identifier in self._pending_resumes
            or identifier in self._recovery_attempts
            or identifier in self._auto_resume_in_flight
            or self.has_held_replies(identifier)
        ):
            return False
        backend = self._backends.get(session.engine)
        tasks = getattr(backend, "_task_sessions", None)
        if tasks is None or identifier in tasks.values() or identifier in getattr(backend, "_channels", {}):
            return False
        return (result_projection.elapsed_seconds(session.updated_at) or 0) >= 1 and (
            session.executor_process is None or not session.executor_process.exists()
        )

    def needs_retention(self) -> bool:
        return bool(self.expired_sessions or self.stopped_sessions) or any(
            session.live_child_session_ids
            or session.terminal
            and not session.result_delivered
            or session.executor_process is not None
            and session.executor_process.exists()
            for session in self.sessions.values()
        )

    def interrupt_abandoned_turn(self, session: SessionState) -> None:
        if self.abandoned_turn(session):
            session.status = "interrupted"
            session.record_turn_completed()
            session.touch()

    def _backend(self, engine: str) -> backends.Backend:
        backend = self._backends.get(engine)
        if backend is None:
            backend = backends.create_backend(
                engine,
                self.sessions,
                self._condition,
                expire_session=self._expire_session,
                root_session_id=None if self._status_writer is None else self._status_writer.root_session_id,
                log_directory=self._status_writer.path.parent / "logs" if self._status_writer is not None else None,
                validate_session_id=self._validate_session_id,
                # 預かった追送の次のturnの前に、先行turnの結果を`atk agents wait`で受け取れるよう残す。  pyfltr: allow-comment
                before_held_reply=self._status_writer.retain_result_async if self._status_writer is not None else None,
                on_held_reply_undelivered=self._record_held_reply_undelivered,
            )
            self._backends[engine] = backend
        return backend

    @staticmethod
    def _unavailable_reason(session: SessionState) -> str | None:
        """終了したsessionがengineの可用性を理由に失敗した場合、その除外理由をengineのbackendから得る。"""
        backend_type = backends.backend_class(session.engine)
        return None if backend_type is None else backend_type.unavailable_reason(session)

    def _expire_session(self, session_id: str) -> None:
        """期限に到達したsession本体を解放し、再開状態と未回収結果を保持する。"""
        if session_id in self._outgoing_moves:
            return
        self._cancel_retention_timer(session_id)
        session = self.sessions.pop(session_id, None)
        if session is not None:
            resume_state = SessionResumeState.from_session(session)
            task = asyncio.create_task(self._release_expired_session(session, resume_state))
            self._resource_release_tasks[session_id] = task
            task.add_done_callback(lambda completed: self._finish_resource_release(session_id, completed))
            self.expired_sessions[session_id] = resume_state
            if self._status_writer is not None:
                self._status_writer.schedule()

    async def _release_expired_session(self, session: SessionState, resume_state: SessionResumeState) -> None:
        expected_owner = (session_registry.owner_server_instance(), session.turn_seq)
        try:
            await session.drain_registration()
            if self._status_writer is not None:
                await self._status_writer.retain_result_async(session)
            await self._backend(session.engine).release_session(session)
            if session.engine != "codex" and session.executor_process is not None and session.executor_process.exists():
                failure = await run_file_operation(recorded_process.stop_recorded_executor, session.executor_process)
                if failure is not None:
                    raise RuntimeError(f"保持期限に到達した委譲先CLIを停止できない: {failure}")
            if session.publish_registry:
                await run_file_operation(
                    session_registry.release, session.session_id, reason="retention_expired", expected_owner=expected_owner
                )
            if self.expired_sessions.get(session.session_id) is resume_state:
                self.expired_sessions[session.session_id] = SessionResumeState.from_session(session)
        except BaseException:
            # 解放に失敗したbackendを、公開stopが再試行できる所有状態へ戻す。
            # 期限の自動再発火は抑え、保存済みの結果と資源の登録を維持する。
            if self.expired_sessions.get(session.session_id) is resume_state:
                self.expired_sessions.pop(session.session_id)
                session.retention_deadline = None
                self.sessions[session.session_id] = session
                if self._status_writer is not None:
                    self._status_writer.schedule()
            raise

    def launcher_session_id(self) -> str | None:
        """作成するsessionの委譲元sessionの識別子を返す。

        状態ファイルの書込主体が射影する委譲元、所有ルート（プロセス専用ルートを除く）、
        呼び出しプロセスの環境の`CODEX_THREAD_ID`の順に解決する。
        公開`start`は通常起動の全体作業契約と専用記録先の解決にも同じ値を使う。
        """
        if self._status_writer is not None:
            launcher = self._status_writer.launcher_session_id()
            if launcher is not None:
                return launcher
        codex_thread_id = self._launcher_codex_thread_id
        return codex_thread_id if codex_thread_id and shared_layout.valid_session_id(codex_thread_id) else None

    def launcher_is_codex(self, session_id: str) -> bool:
        return session_id == self._launcher_codex_thread_id

    def launcher_record_context(self) -> manager_types.LauncherRecord:
        """`start`が委譲先へ付ける委譲元の記録（`kind="launcher-record"`）を作る。  pyfltr: allow-comment

        使う側は明示された出所や取得済みの`record`・`line`を優先し、この記録も元の発話と一致するかを確かめる。
        """
        launcher = self.launcher_session_id()
        if launcher is None:
            return {"status": "unresolved"}
        try:
            record = record_paths.find_session_record(launcher)
        except OSError as error:
            # 記録の所在を表示する公開操作も同じ探索を実行するため回復の手段にならない。
            # 失敗した探索対象のパスは例外が保持するので、それを案内に使う。
            _LOG.warning(
                "委譲元の記録を探索中に読取に失敗しました: session_id=%s、対象=%s。"
                "対象のパスの存在と読取権限を確認してください",
                launcher,
                error.filename if error.filename is not None else "不明（直後の例外を参照）",
                exc_info=True,
            )
            return {"launcher_session_id": launcher, "status": "unreadable", "reason": str(error)}
        if record is None or not record.paths:
            return {"launcher_session_id": launcher, "status": "missing"}
        if len(record.paths) != 1:
            return {
                "launcher_session_id": launcher,
                "record_engine": record.engine,
                "status": "ambiguous",
                "record_candidates": [str(p.resolve()) for p in record.paths],
            }
        return {
            "launcher_session_id": launcher,
            "record_engine": record.engine,
            "status": "resolved",
            "record_path": str(record.paths[0].resolve()),
        }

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
        context = self.launcher_record_context()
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
    unavailable_candidates.record_unavailable_candidate(
        session.model_type,
        session.launch_kind,
        candidate,
        reason,
        now=now,
        retain_until=engine_availability.limit_retained_until(session, now),
        scope=launch_models.session_scope(session) if reason == engine_availability.ENGINE_MODEL_REJECTED_REASON else None,
    )
