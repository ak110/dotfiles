from __future__ import annotations

from agent_toolkit._agents_server.state import SessionResumeState, SessionState


def user_instruction_was_recorded(session: SessionState | SessionResumeState, *, phase: str | None = None) -> bool:
    record = session.model_override_record or ""
    prefix = "モデル設定の上書き: 工程="
    if not record.startswith(prefix):
        return False
    recorded_phase, _, details = record.removeprefix(prefix).partition("; ")
    if phase is not None and recorded_phase != phase:
        return False
    designation = f"指定値={session.model_type}; 区分=user_instruction"
    return details == designation + "。" or details.startswith(designation + "; ")
