from typing import Literal

from agent_toolkit._common import session_state
from agent_toolkit._hooks.agent_id import is_main_agent_context
from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload

_FIELD = "deferred_stop_notices"
type Kind = Literal["throughput", "language"]


def remember(state: dict, kind: Kind, value: str) -> dict:
    pending = state.get(_FIELD)
    entries = dict(pending) if isinstance(pending, dict) else {}
    entries[kind] = value
    return {**state, _FIELD: entries}


def take(payload: dict, kind: Kind) -> str | None:
    session = payload.get("session_id")
    if (
        not isinstance(session, str)
        or not session
        or is_codex_payload(payload)
        or is_antigravity_payload(payload)
        or not is_main_agent_context(payload)
    ):
        return None
    pending = session_state.read_state(session).get(_FIELD)
    if not isinstance(pending, dict) or kind not in pending:
        return None
    value = None

    def claim(state: dict) -> dict | None:
        nonlocal value
        pending = state.get(_FIELD)
        if not isinstance(pending, dict) or not isinstance(entry := pending.get(kind), str):
            return None
        value = entry
        del pending[kind]
        if not pending:
            del state[_FIELD]
        return state

    return value if session_state.update_state(session, claim) else None
