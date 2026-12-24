"""`send_message`の配送IDを、呼出元の会話の状態へ未確定の間だけ覚える。

PreToolUse hookと`atk agents send-message`が使い、同じ呼出主体が同じ宛先・本文を出し直すと同じ配送IDを付ける。
成功した応答を受けたら解除し、次の同文の送信は新しい配送として扱う。
pyfltr: allow-comment
"""

from __future__ import annotations

import hashlib
import json
import secrets

from agent_toolkit._common import agents_server_tools, session_layout
from agent_toolkit._common.session_state import update_state

_PENDING_KEY = "agents_server_pending_send_deliveries"
_FINGERPRINT_KEYS = (
    "session_id",
    "prompt",
    "message",
    "instruction",
    "extra_params",
    "supplement",
    "contract_changes",
    "new_assignment",
)


def _fingerprint(actor: str, tool_input: dict) -> str | None:
    tool_input = agents_server_tools.canonical_arguments(tool_input)
    target = tool_input.get("session_id")
    if not isinstance(target, str) or not target:
        return None
    canonical = {key: tool_input.get(key) for key in _FINGERPRINT_KEYS if tool_input.get(key) is not None}
    if "message" in canonical and "prompt" not in canonical:
        canonical["prompt"] = canonical.pop("message")
    payload = json.dumps({"actor": actor, "input": canonical}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def reserve(session_id: str, tool_input: dict, actor: str) -> dict | None:
    if not session_layout.valid_session_id(session_id):
        return None
    existing_input = tool_input.get("delivery_id")
    if isinstance(existing_input, str) and existing_input.strip():
        return None
    fingerprint = _fingerprint(actor, tool_input)
    if fingerprint is None:
        return None
    selected_id: str | None = None

    def remember(state: dict) -> dict:
        nonlocal selected_id
        pending = state.get(_PENDING_KEY)
        pending_map = dict(pending) if isinstance(pending, dict) else {}
        existing = pending_map.get(fingerprint)
        delivery_id = existing if isinstance(existing, str) and existing else f"hook-{secrets.token_hex(16)}"
        selected_id = delivery_id
        pending_map.pop(fingerprint, None)
        pending_map[fingerprint] = delivery_id
        state[_PENDING_KEY] = dict(list(pending_map.items())[-128:])
        return state

    if not update_state(session_id, remember) or selected_id is None:
        return None
    return {**tool_input, "delivery_id": selected_id}


def release(session_id: str, actor: str, tool_input: dict) -> None:
    fingerprint = _fingerprint(actor, tool_input)
    observed = tool_input.get("delivery_id")

    def clear(state: dict) -> dict | None:
        pending = state.get(_PENDING_KEY)
        if not isinstance(pending, dict):
            return None
        updated = {
            key: value
            for key, value in pending.items()
            if key != fingerprint and (not isinstance(observed, str) or value != observed)
        }
        if len(updated) == len(pending):
            return None
        state[_PENDING_KEY] = updated
        return state

    update_state(session_id, clear)
