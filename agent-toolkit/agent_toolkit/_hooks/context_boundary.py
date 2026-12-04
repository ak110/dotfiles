from agent_toolkit._common import context_policy, context_usage_record
from agent_toolkit._common.session_state import update_state
from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload

_STATE_KEY = "context_boundary_notified"


def boundary_notice(session_id: str, payload: dict) -> str | None:
    path = payload.get("transcript_path")
    if is_antigravity_payload(payload) or not isinstance(path, str) or not path:
        return None
    engine = "codex" if is_codex_payload(payload) else "claude"
    turn_id = payload.get("turn_id")
    if engine == "codex" and (not isinstance(turn_id, str) or not turn_id):
        return None
    usage = context_usage_record.context_usage(session_id, engine, path, codex_turn_id=turn_id if engine == "codex" else None)
    tokens = usage.tokens
    if tokens is None or not context_policy.boundary_due(tokens):
        return None

    def claim(state: dict) -> dict | None:
        previous = state.get(_STATE_KEY)
        if (
            isinstance(previous, dict)
            and previous.get("session_id") == session_id
            and type(previous.get("boundary")) is int
            and previous["boundary"] >= usage.compacted_at
        ):
            return None
        return {**state, _STATE_KEY: {"session_id": session_id, "boundary": usage.compacted_at}}

    if not update_state(session_id, claim):
        return None
    return (
        f"現在の会話は約{tokens:,}トークンです。進行中の操作を終えた区切りで、"
        "agent-toolkit:atk-mode/SKILL.md「会話の容量と作業の区切り」に従って処置してください。"
    )
