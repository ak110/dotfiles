from typing import Any, cast

from agent_toolkit._agents_server import codex_types
from agent_toolkit._agents_server.turn_state import TERMINAL_STATUSES


def matching_turn(response: dict[str, Any], thread_id: str, correlation: str, prompt: str) -> codex_types.ObservedTurn | None:
    thread = response.get("thread")
    if not isinstance(thread, dict) or thread.get("id") != thread_id or not isinstance(thread.get("turns"), list):
        return None
    matches = []
    for turn in thread["turns"]:
        if not isinstance(turn, dict) or not isinstance(turn.get("items"), list):
            return None
        for item in turn["items"]:
            if isinstance(item, dict) and item.get("type") == "userMessage" and item.get("clientId") == correlation:
                matches.append((turn, item.get("content")))
    if len(matches) != 1:
        return None
    turn, content = matches[0]
    if not isinstance(turn.get("id"), str) or not turn["id"] or not isinstance(turn.get("status"), str):
        return None
    if not isinstance(content, list) or len(content) != 1 or not isinstance(text := content[0], dict):
        return None
    return cast(codex_types.ObservedTurn, turn) if text.get("type") == "text" and text.get("text") == prompt else None


def is_terminal(turn: codex_types.ObservedTurn) -> bool:
    status = turn["status"]
    return status in TERMINAL_STATUSES


def completed_turn(response: dict[str, Any], thread_id: str, turn_id: str) -> codex_types.ObservedTurn | None:
    thread = response.get("thread")
    if not isinstance(thread, dict) or thread.get("id") != thread_id or not isinstance(thread.get("turns"), list):
        return None
    matches = [turn for turn in thread["turns"] if isinstance(turn, dict) and turn.get("id") == turn_id]
    if len(matches) != 1 or matches[0].get("status") not in TERMINAL_STATUSES or not isinstance(matches[0].get("items"), list):
        return None
    return cast(codex_types.ObservedTurn, matches[0])
