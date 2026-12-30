from __future__ import annotations

from agent_toolkit._hooks.notice import block_formatter as _block_notice_formatter
from agent_toolkit._hooks.notice import formatter as _notice_formatter
lazy from agent_toolkit._common.session_state import update_state

_HOOK_ID = "pretooluse"

_llm_notice = _notice_formatter(_HOOK_ID)
_block_notice = _block_notice_formatter(_HOOK_ID)


def _first_for_actor(session_id: str, key: str, actor: str) -> bool:
    def claim(state: dict) -> dict | None:
        actors = state.get(key, [])
        return None if actor in actors else {**state, key: [*actors, actor]}

    return bool(update_state(session_id, claim))
