from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from typing import Any

from agent_toolkit._agents_server import session_errors
from agent_toolkit._common import delivery_class
from agent_toolkit._common.next_action import ActionableError

DELIVERED = {"delivery": "steered", "label": ""}
"""その追送でターンが始まったかは確かめられない。`reply_started`にすると、同じターンが先に受け取った追送を交代で落とす。
pyfltr: allow-comment(判断の理由)
"""
STOPPED = "担当が中断か破棄を頼まれたため、始まる前の追送を取りやめた"
REPLACEMENT_STOPPED = {"type": "OpeningStopped", "message": "担当が中断を頼まれたため、始まる前の交代を取りやめた"}
FAILED = "担当のターンが失敗で終わったため、読まれる前の追送を渡せなかった"


def error_payload(error: BaseException) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": type(error).__name__, "message": str(error) or type(error).__name__}
    if isinstance(error, ActionableError):
        payload["next_action"] = error.next_action
        payload["delivery_class"] = delivery_class.classify(error)
    if (failure := session_errors.start_failure(error)) is not None:
        payload[session_errors.START_FAILURE_KEY] = failure
    if (evidence := session_errors.start_not_created_evidence(error)) is not None:
        payload[session_errors.START_NOT_CREATED_KEY] = evidence[0]
    return payload


def undelivered(
    agent_id: str,
    reason: str,
    next_action: str = "渡らなかった理由を確かめ、まだ必要な時だけ`atk agents send-message`で送り直す",
) -> dict[str, Any]:
    error = ActionableError(f"{reason}。追送は届いていない: {agent_id}", next_action=next_action)
    delivery_class.mark(error, delivery_class.RESENDABLE)
    return {"error": error_payload(error)}


def unavailable(agent_id: str, reason: str) -> dict[str, Any]:
    return undelivered(
        agent_id,
        f"担当のターンが利用枠の上限などで終わり、同じ会話を続けられない（{reason}）",
        f"`atk agents start --handoff-from {agent_id}`で後任へ交代し、この追送のうちまだ必要な内容を依頼に書く",
    )


def unfinished(
    request: sqlite3.Row, refusal: Mapping[str, Any], recorded: Callable[[int], bool | None] | None
) -> Mapping[str, Any]:
    if request["kind"] != "send" or request["taken_by"] is None or recorded is None:
        return refusal
    try:
        found = recorded(request["id"])
    except OSError, sqlite3.Error:
        return refusal
    if found is None:
        return refusal
    return DELIVERED if found else {"error": {**refusal["error"], "delivery_class": delivery_class.RESENDABLE}}


def without_session(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        **{key: row.get(key) for key in ("status", "turn_seq", "finalized_at", "engine", "model", "effort", "model_type")},
        "agent_message": "",
        "label": row.get("label", ""),
    }
