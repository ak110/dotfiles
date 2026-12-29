from __future__ import annotations

import logging
import typing

from agent_toolkit._agents_server import (
    configured_model,
    connection_plan,
    engine_availability,
    manager_start_lifecycle,
    state,
)
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._common import startup_features

if typing.TYPE_CHECKING:
    from agent_toolkit._agents_server.manager_start import ManagerStart

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


def configured_model_changed(session: SessionState) -> bool:
    return configured_model.is_handoff_error(session.error)


def unstarted_connection_failed(session: SessionState) -> bool:
    return engine_availability.is_unstarted_connection_failure(
        engine=session.engine,
        status=session.status,
        error=session.error,
        turn_seq=session.turn_seq,
        model_output_observed=session.model_output_observed,
    )


def _unstarted(session: SessionState) -> bool:
    if not session.has_started_work:
        return True
    if not unstarted_connection_failed(session):
        return False
    return not (
        session.model_output_observed
        or session.turn_seq > 1
        or session.diff_changed
        or session.plan
        or session.followup_prompts
        or session.live_tasks
        or session.children.working
        or session.children.ended
        or session.pending_tool_uses
        or session.codex_subagent_thread_ids
    )


def applies(session: SessionState) -> bool:
    return (
        not session.unstarted_switch_attempted
        and session.start_request is not None
        and session.model_type is not None
        and state.selected_candidate(session) is not None
        and _unstarted(session)
        and (configured_model_changed(session) or session.claude_api_resume_pending or unstarted_connection_failed(session))
    )


async def switch(manager: ManagerStart, session: SessionState) -> SessionState | None:
    request = session.start_request
    candidate = state.selected_candidate(session)
    if not applies(session) or request is None or candidate is None or session.model_type is None:
        return None
    session.unstarted_switch_attempted = True
    failed = dict(session.claude_blocks) if session.claude_api_resume_pending else None
    excluded = {**request.excluded_candidates, **session.unstarted_switch_excluded}
    if failed is None:
        excluded[candidate] = (
            manager._unavailable_reason(session) or "Claude接続候補が全て不成立"
            if unstarted_connection_failed(session)
            else engine_availability.usage_limit_reason(session)
        )
    try:
        with (
            manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK.set(session.claude_quota_new_work),
            manager_start_lifecycle.PAYG_ONLY_ENGINES.set(request.payg_only_engines),
            state.MODEL_OVERRIDE_RECORD.set(session.model_override_record),
            startup_features.selection(session.startup_profile),
            connection_plan.STARTING_BLOCKS.set(failed),
        ):
            response = await manager._start_conversation(
                session.model_type,
                request.prompt,
                session.cwd,
                launch_kind=session.launch_kind,
                label=session.label or None,
                excluded_candidates=excluded,
                startup_document=request.startup_document,
                startup_inputs=request.startup_inputs,
                explicit_role_model=bool(session.explicit_role_model),
                task_role=session.task_role,
                replaces=session.session_id,
            )
    except Exception:  # noqa: BLE001  # 切替の失敗は警告に残し、元の失敗を結果にする
        _LOG.warning("起動直後の切り替えに失敗: session_id=%s", session.session_id, exc_info=True)
        return None
    successor = manager.sessions.get(response["session_id"])
    if successor is not None:
        successor.switched_from_candidates = response.get("excluded_candidates")
        successor.unstarted_switch_excluded = excluded
    try:
        await manager._abandon_unavailable_session(session)
    except Exception:  # noqa: BLE001  # 起動済みの後任へ切り替え、旧セッションの解放失敗を残す
        if successor is None:
            raise
        if manager.sessions.get(session.session_id) is session:
            manager.sessions.pop(session.session_id)
        _LOG.warning("切り替え前のセッションの解放に失敗: session_id=%s", session.session_id, exc_info=True)
    return successor
