from __future__ import annotations

import logging
import typing

from agent_toolkit._agents_server import engine_availability, launch_requests, manager_start_lifecycle, state
from agent_toolkit._agents_server.state import SessionState

if typing.TYPE_CHECKING:
    from agent_toolkit._agents_server.manager_start import ManagerStart

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


def configured_model_changed(session: SessionState) -> bool:
    return isinstance(session.error, dict) and session.error.get("configuredModelChanged") is True


async def switch(manager: ManagerStart, session: SessionState) -> bool:
    request = session.start_request
    candidate = state.selected_candidate(session)
    if (
        session.unstarted_switch_attempted
        or request is None
        or candidate is None
        or session.model_type is None
        or session.has_started_work
        or not configured_model_changed(session)
    ):
        return False
    session.unstarted_switch_attempted = True
    excluded = {**session.unstarted_switch_excluded, candidate: engine_availability.usage_limit_reason(session)}
    try:
        pace_exempt = launch_requests.pace_exempt_role(session.task_role) or launch_requests.supervisor_launch(
            session.launch_kind, session.model_type, session.label
        )
        with manager_start_lifecycle.SUPERVISOR_LAUNCH.set(pace_exempt):
            response = await manager._start_with_admission(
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
            )
    except Exception:  # noqa: BLE001  # 切替の失敗は警告に残し、呼び出し元へ偽で返す
        _LOG.warning("起動直後の利用上限の切り替えに失敗: session_id=%s", session.session_id, exc_info=True)
        return False
    successor = manager.sessions.get(response["session_id"])
    if successor is not None:
        successor.switched_from_candidates = response.get("excluded_candidates")
        successor.unstarted_switch_excluded = excluded
    await manager._abandon_unavailable_session(session)
    return True
