from __future__ import annotations

import logging
import typing

from agent_toolkit._agents_server import (
    admission,
    configured_model,
    engine_availability,
    manager_start_lifecycle,
    resume_waits,
    state,
)
from agent_toolkit._agents_server.state import SessionState

if typing.TYPE_CHECKING:
    from agent_toolkit._agents_server.manager_start import ManagerStart

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


def configured_model_changed(session: SessionState) -> bool:
    return configured_model.is_handoff_error(session.error)


def applies(session: SessionState) -> bool:
    return (
        not session.unstarted_switch_attempted
        and session.start_request is not None
        and session.model_type is not None
        and state.selected_candidate(session) is not None
        and not session.has_started_work
        and (configured_model_changed(session) or session.claude_api_resume_pending)
    )


async def switch(manager: ManagerStart, session: SessionState) -> SessionState | None:
    """始まる前に断られた会話を、同じ依頼の新しい会話で始め直す。当たらないか失敗ならNoneを返す。  pyfltr: allow-comment

    利用上限で断られた会話は次の候補で、Claudeの接続の失敗で止まった会話は失敗した接続を除いて始める。
    """
    request = session.start_request
    candidate = state.selected_candidate(session)
    if not applies(session) or request is None or candidate is None or session.model_type is None:
        return None
    session.unstarted_switch_attempted = True
    failed = resume_waits.FailedConnections.of(session) if session.claude_api_resume_pending else None
    excluded = dict(session.unstarted_switch_excluded)
    if failed is None:
        excluded[candidate] = engine_availability.usage_limit_reason(session)
    try:
        # 最初の応答より前のやり直しのため、Claudeの週次枠の保護は起動の時に決めた区分で判定する。  pyfltr: allow-comment
        with (
            manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK.set(session.claude_quota_new_work),
            admission.REPLY_AWAITED.set(False),
            resume_waits.FAILED_CONNECTIONS.set(failed),
        ):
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
                replaces=session.session_id,
            )
    except Exception:  # noqa: BLE001  # 切替の失敗は警告に残し、元の失敗を結果にする
        _LOG.warning("起動直後の切り替えに失敗: session_id=%s", session.session_id, exc_info=True)
        return None
    successor = manager.sessions.get(response["session_id"])
    if successor is not None:
        successor.switched_from_candidates = response.get("excluded_candidates")
        successor.unstarted_switch_excluded = excluded
    await manager._abandon_unavailable_session(session)
    return successor
