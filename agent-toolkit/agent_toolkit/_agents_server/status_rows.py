"""sessionの状態を、状態ファイルと終了結果へ書く行へ変換する。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime

from agent_toolkit._agents_server import (
    context_usage,
    result_projection,
    result_types,
    turn_state,
)
from agent_toolkit._agents_server.state import (
    SessionResumeState,
    SessionState,
    fast_mode_fields,
)
from agent_toolkit._common import display_time, quota_failure, session_registry


def _serialize_session(session: SessionState | SessionResumeState) -> result_types.SessionRow:
    if isinstance(session, SessionResumeState):
        return {**_serialize_retained_session(session), "progress": "", "last_action": session.last_action}
    serialized: result_types.SessionRow = {
        **_serialize_retained_session(session),
        "progress": session.progress,
        "last_action": session.last_action,
        **session.codex_turn_start_fields(),
    }
    if serialized.get("turn_start") == "pending":
        serialized["status"] = "starting"
    if session.status == "running" and session.api_error is not None:
        serialized["api_error"] = session.api_error
        if session.engine == "claude" and session.usage_limit_resume_at is not None:
            serialized["claude_usage_limit_waiting"] = True
    if session.status == "running" and isinstance(session.hold, turn_state.BackgroundWait):
        # 利用上限と過負荷の保留は、追送すると解除待ちを打ち切るため示さない。  # pyfltr: allow-comment
        serialized["result_held"] = True
    return serialized


def _serialize_retained_session(session: SessionState | SessionResumeState) -> result_types.RetainedSession:
    """表示期限後もCLIの詳細表示へ必要な起動情報を結果と共に残す。  pyfltr: allow-comment"""
    return {
        "session_id": session.session_id,
        "turn_seq": session.turn_seq,
        "finalized_at": session.finalized_at,
        "cwd": session.cwd,
        "engine": session.engine,
        "model": session.model,
        "effort": session.effort,
        **({"launch_preference": session.launch_preference} if session.launch_preference is not None else {}),
        **fast_mode_fields(session.engine, session.fast_mode),
        "connection": session_registry.connection_label(session),
        "model_type": session.model_type,
        "launch_kind": session.launch_kind,
        "prompt": session.prompt,
        "status": session.status,
        "label": session.label,
        "created_at": session.created_at,
        "started_at": session.started_at,
        "updated_at": session.updated_at,
        "output_updated_at": session.output_updated_at,
        **context_usage.fields(session.context_tokens, session.context_window),
        **quota_failure.status_field(session.status, session.error, session.engine),
        **result_projection.terminal_error_field(session.status, session.error),
    }


def _updated_at(sessions: list[SessionState | SessionResumeState]) -> str:
    updated = [session.updated_at for session in sessions if session.updated_at is not None]
    if updated:
        return max(updated, key=display_time.iso_sort_key)
    return datetime.datetime.now().astimezone().isoformat()
