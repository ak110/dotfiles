from __future__ import annotations

import asyncio
from typing import Any, cast

from agent_toolkit._agents_server import (
    delivery_records,
    manager_registry_restore,
    manager_types,
    owner_lost,
    result_projection,
    session_listing,
    state,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.responses import listed_public_session
from agent_toolkit._agents_server.state import (
    TERMINAL_STATUSES,
    RegistryResumeState,
    SessionResumeState,
    SessionState,
    has_uncollected_result,
)
from agent_toolkit._common import session_registry, status_reader
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check


class ManagerRegistryDisplay(manager_registry_restore.ManagerRegistryRestore):
    _delivery_store: delivery_records.DeliveryRecords | None = None

    def _deliveries(self) -> delivery_records.DeliveryRecords:
        if self._delivery_store is None:
            writer = self._status_writer
            self._delivery_store = delivery_records.DeliveryRecords.under(
                None if writer is None else writer.root_session_id, None if writer is None else writer.state_root
            )
        return self._delivery_store

    async def list_sessions(self, *, include_terminated: bool = False) -> dict[str, Any]:
        """保持中のsessionを開始時刻順の公開項目へ射影する。

        一覧の範囲を指定しない場合も、未回収結果を持つsessionは終了済みまたは期限切れでも表示する。
        """
        loop_time = asyncio.get_running_loop().time()
        for session_id, session in tuple(self.sessions.items()):
            if session.retention_deadline is not None and loop_time >= session.retention_deadline:
                self._expire_session(session_id)

        listed: dict[str, tuple[str | None, dict[str, Any]]] = {}
        for session in self.sessions.values():
            listed[session.session_id] = (
                session.started_at,
                self._listed_session(
                    session,
                    status=session.status,
                    progress=session.progress,
                    result_available=has_uncollected_result(
                        session,
                        None
                        if self._status_writer is None
                        else (await self._status_writer.result_state_async(session.session_id, session=session)) == "consumed",
                    ),
                ),
            )
        for pending in self._pending_resumes.values():
            session = pending.state
            listed.setdefault(
                session.session_id,
                (
                    session.started_at,
                    self._listed_session(session, status="running", progress="", result_available=False),
                ),
            )
        for previous in tuple(self.expired_sessions.values()):
            try:
                session = await self._refresh_resume_state(previous)
            except ActionableError:
                continue
            listed.setdefault(
                session.session_id,
                (
                    session.started_at,
                    self._listed_session(
                        session,
                        status="expired" if session.session_id in self.expired_sessions else session.status,
                        progress="",
                        result_available=has_uncollected_result(
                            session,
                            None
                            if self._status_writer is None
                            else (await self._status_writer.result_state_async(session.session_id, session=session))
                            == "consumed",
                        ),
                    ),
                ),
            )
        for previous in tuple(self.stopped_sessions.values()):
            try:
                session = await self._refresh_resume_state(previous)
            except ActionableError:
                continue
            if (
                await run_file_operation(session_registry.resolve, session.session_id)
            ).state is not session_registry.Resolution.TERMINAL:
                continue
            listed.setdefault(
                session.session_id,
                (
                    session.started_at,
                    self._listed_session(
                        session,
                        status=session.status,
                        progress="",
                        result_available=has_uncollected_result(
                            session,
                            None
                            if self._status_writer is None
                            else (await self._status_writer.result_state_async(session.session_id, session=session))
                            == "consumed",
                        ),
                    ),
                ),
            )
        for identifier, (_started, entry) in listed.items():
            await self._apply_registry_end(identifier, cast(manager_types.Listed, entry))
        queried = session_registry.owner_server_instance()
        for identifier, (_started, entry) in listed.items():
            if identifier in self.sessions or identifier in self._pending_resumes:
                entry["owner_server_instance"] = queried
            else:
                resolution = await run_file_operation(session_registry.resolve, identifier)
                entry["owner_server_instance"] = resolution.server_instance
        sessions = [entry for _, entry in sorted(listed.values(), key=lambda item: (item[0] is None, item[0] or ""))]
        response: manager_types.SessionList
        if include_terminated:
            response = {
                "sessions": [listed_public_session(session) for session in sessions],
            }
        else:
            visible = [
                session
                for session in sessions
                if session["result_available"] or session["status"] not in TERMINAL_STATUSES | {"expired"}
            ]
            response = {"sessions": [listed_public_session(session) for session in visible]}
            omitted = len(sessions) - len(visible)
            if omitted:
                response["omitted"] = omitted
        if self._status_writer is not None:
            response["root_session_id"] = self._status_writer.root_session_id
        for entry in response["sessions"]:
            if idle := session_listing.idle_status(entry):
                entry["display_status"] = idle
        return dict(response)

    async def _apply_registry_end(self, session_id: str, entry: manager_types.Listed) -> None:
        """稼働中の表示が登録簿の同じか後のturnの確定済み終端・解放に反するとき、登録簿の終了状態を表示する。

        pyfltr: allow-comment
        """
        if entry.get("status") != "running" or session_id in self._pending_resumes:
            return
        end = await run_file_operation(status_reader.registry_end_status, session_id, entry.get("turn_seq"))
        if end is not None:
            entry["status"] = cast(manager_types.ResultStatus, end)
        else:
            await run_file_operation(session_listing.apply_owner_exit, cast(dict[str, Any], entry))

    def status_owner(self) -> tuple[str | None, str | None]:
        writer = self._status_writer
        return (None, None) if writer is None else (writer.root_session_id, writer.path.name)

    async def _show_registry_record(self, session_id: str) -> session_registry.SessionResolution | None:
        try:
            return await run_file_operation(session_registry.resolve, session_id)
        except OSError, ValueError:
            return None

    async def show_session(self, session_id: str, *, verbose: bool = False, delivery_id: str | None = None) -> dict[str, Any]:
        session: SessionState | SessionResumeState | None = self.sessions.get(session_id)
        if session is None and session_id in self._pending_resumes:
            session = self._pending_resumes[session_id].state
        locally_owned = session is not None
        if session is None:
            session = self.expired_sessions.get(session_id) or self.stopped_sessions.get(session_id)
            if session is not None:
                session = await self._refresh_resume_state(session)
        registry_resolved = False
        resolution: session_registry.SessionResolution | None = None
        if session is None:
            resolution = await run_file_operation(session_registry.resolve, session_id)
            if resolution.state is session_registry.Resolution.RUNNING:
                diagnosis = await self._diagnose_owner_lost(session_id, resolution)
                if diagnosis is not None:
                    return await self._owner_lost_show_response(diagnosis, verbose=verbose)
                raise ActionableError(
                    Check.OWNER.explain(
                        f"session {session_id} belongs to another writer's agents_server process and is still running; "
                        + manager_registry_restore.ownership_detail(resolution)
                    ),
                    next_action="そのsessionを起動したroot sessionで`atk agents wait`を実行して結果を受領する。"
                    + manager_registry_restore.OWNER_ELSEWHERE_NEXT_ACTION,
                )
            session = await self._restore_registry_session(session_id, resolution=resolution)
            if session is None:
                raise await self._unresolved_session_error(session_id, label="session", resolution=resolution)
            registry_resolved = True
        if session is None:
            raise await self._unresolved_session_error(session_id, label="session")
        if resolution is None:
            resolution = await self._show_registry_record(session_id)
        queried = session_registry.owner_server_instance()
        owner = queried if locally_owned else None
        if not locally_owned and resolution is not None and resolution.recorded_turn_seq in (None, session.turn_seq):
            owner = resolution.server_instance
        pending_reply = isinstance(session, SessionState) and session.reply_start_pending and not session.turn_start_ambiguous
        status: manager_types.ResultStatus = (
            "starting"
            if pending_reply
            else "running"
            if session_id in self._pending_resumes
            else cast(manager_types.ResultStatus, session.status)
        )
        if status == "running" and session_id not in self._pending_resumes:
            status = cast(
                manager_types.ResultStatus,
                (await run_file_operation(status_reader.registry_end_status, session_id, session.turn_seq)) or status,
            )
        result_available = bool(
            isinstance(session, SessionState) and session.result_available and not session.result_delivered
        ) or bool(
            isinstance(session, SessionResumeState) and session.status in TERMINAL_STATUSES and not session.result_delivered
        )
        if result_available and self._status_writer is not None:
            result_available = await self._status_writer.result_state_async(session_id, session=session) != "consumed"
        details: manager_types.SessionDetails = {
            "session_id": session.session_id,
            "status": status,
            "launch_kind": session.launch_kind,
            "model_type": session.model_type,
            "model_override_record": session.model_override_record,
            "label": session.label,
            "prompt": session.prompt,
            "cwd": session.cwd,
            "result_available": result_available,
            "queried_server_instance": queried,
            "owner_server_instance": owner,
            "launch_preference": session.launch_preference or {"reason": "unknown"},
        }
        response: dict[str, Any] = dict(details)
        if isinstance(session, SessionState):
            response.update(session.codex_turn_start_fields())
        activity = result_projection.activity_projection(
            updated_at=session.updated_at,
            output_updated_at=session.output_updated_at,
            started_at=session.started_at,
            api_error=getattr(session, "api_error", None) if status == "running" else None,
        )
        response.update(activity)
        if idle := session_listing.idle_status(response):
            response["display_status"] = idle
        if isinstance(session, SessionState):
            diagnostics = session.claude_connection_diagnostics + session.claude_mcp_diagnostics
            if diagnostics:
                response["warnings"] = list(diagnostics)
        if status in TERMINAL_STATUSES and result_projection.nonempty_error(session.error):
            # 失敗で終了したsessionの原因を、結果の回収とは別に照会できるようにする。
            response["error"] = result_projection.refresh_error_diagnostics(session.error)
        interrupted_turns = result_projection.interrupted_turns_projection(resolution.interrupted_turns) if resolution else []
        if interrupted_turns:
            response["interrupted_turns"] = interrupted_turns
        if status == "running" and isinstance(session, SessionState):
            active_tool_uses = session.active_tool_uses()
            if active_tool_uses:
                response["active_tool_uses"] = active_tool_uses
        if status == "running" and isinstance(session, SessionState) and session.live_child_session_ids:
            resolved: list[dict[str, str]] = []
            unresolved: list[str] = []
            for child_session_id in sorted(session.live_child_session_ids):
                try:
                    resume_info = (await run_file_operation(session_registry.resolve, child_session_id)).resume_info
                except Exception:  # noqa: BLE001  # 解決できない子はunresolvedとして表示へ出す
                    unresolved.append(child_session_id)
                    continue
                child_cwd = resume_info.cwd if resume_info is not None else ""
                if child_cwd:
                    resolved.append({"session_id": child_session_id, "cwd": child_cwd})
                else:
                    unresolved.append(child_session_id)
            response["live_child_sessions"] = resolved
            if unresolved:
                response["live_child_session_ids_without_cwd"] = unresolved
        if status == "running" and isinstance(session, SessionState) and session.awaiting_auto_resume:
            # モデルのturnは終わり、バックグラウンドタスクか孫sessionの終了、
            # または過負荷後の継続と利用上限の解除の待機のために結果を保留している。
            # 活動時刻が進まないため、委譲元が停滞と区別できるよう保留と待機対象を公開する。
            response["result_held"] = True
            if session.live_tasks:
                response["live_background_tasks"] = [
                    {
                        "task_id": task_id,
                        "task_type": task.task_type,
                        "description": task.description,
                        "seconds_since_start": result_projection.elapsed_seconds(task.started_at),
                    }
                    for task_id, task in sorted(session.live_tasks.items())
                ]
        if verbose:
            response.update(
                engine=session.engine,
                model=session.model,
                effort=session.effort,
                started_at=session.started_at,
                turn_seq=session.turn_seq,
                updated_at=session.updated_at,
                output_updated_at=session.output_updated_at,
            )
            response.update(state.fast_mode_fields(session.engine, session.fast_mode))
            if self._status_writer is not None:
                response["root_session_id"] = self._status_writer.root_session_id
        if registry_resolved or isinstance(session, RegistryResumeState):
            # 自プロセスが起動していないsessionの通知は、委譲元のサーバーが替わると旧ルートに残るため併せて回収する。
            response = self._deliver_notices(response, await self._read_registry_notices(session_id))
        if delivery_id is not None:
            response["delivery"] = await run_file_operation(self._deliveries().lookup, session_id, delivery_id)
        return response

    async def _owner_lost_show_response(self, diagnosis: owner_lost.OwnerLost, *, verbose: bool) -> dict[str, Any]:
        session_id = diagnosis.session_id
        info = diagnosis.resolution.resume_info
        assert info is not None
        details: manager_types.SessionDetails = {
            "session_id": session_id,
            "status": "running",
            "launch_kind": info.launch_kind,
            "model_type": info.model_type,
            "model_override_record": info.model_override_record,
            "label": info.launch_info.label,
            "prompt": info.launch_info.prompt,
            "cwd": info.cwd,
            "result_available": False,
            "queried_server_instance": session_registry.owner_server_instance(),
            "owner_server_instance": diagnosis.resolution.server_instance,
        }
        response: dict[str, Any] = dict(details)
        response.update(
            result_projection.activity_projection(
                updated_at=info.session_updated_at,
                output_updated_at=None,
                started_at=info.started_at,
                api_error=None,
            )
        )
        response.update(diagnosis.diagnostics())
        response["next_action"] = owner_lost.OWNER_LOST_NEXT_ACTION
        interrupted_turns = result_projection.interrupted_turns_projection(diagnosis.resolution.interrupted_turns)
        if interrupted_turns:
            response["interrupted_turns"] = interrupted_turns
        if verbose:
            response.update(
                engine=info.engine,
                model=info.model,
                effort=info.effort,
                started_at=info.started_at,
                turn_seq=info.turn_seq,
                updated_at=info.session_updated_at,
            )
            response.update(state.fast_mode_fields(info.engine, info.fast_mode))
            if self._status_writer is not None:
                response["root_session_id"] = self._status_writer.root_session_id
        return self._deliver_notices(response, await self._read_registry_notices(session_id))
