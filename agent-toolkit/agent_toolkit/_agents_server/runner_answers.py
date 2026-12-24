"""担当のプロセスが、依頼した側へ返す返答の形。  pyfltr: allow-comment"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from typing import Any

from agent_toolkit._agents_server import session_errors
from agent_toolkit._common import delivery_class
from agent_toolkit._common.next_action import ActionableError

DELIVERED = {"delivery": "steered", "label": ""}
"""返答の前に落ちたが、会話の記録にある追送の返答。  pyfltr: allow-comment

その追送でturnが始まったかは確かめられない。`reply_started`にすると、同じturnが先に受け取った追送を交代で落とす。
"""
STOPPED = "担当が中断か破棄を頼まれたため、始まる前の追送を取りやめた"
FAILED = "担当のturnが失敗で終わったため、読まれる前の追送を渡せなかった"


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


def undelivered(agent_id: str, reason: str) -> dict[str, Any]:
    """渡さずに終えた追送の返答を作る。  pyfltr: allow-comment"""
    error = ActionableError(
        f"{reason}。追送は届いていない: {agent_id}",
        next_action="渡らなかった理由を確かめ、まだ必要な時だけ`send_message`で送り直す",
    )
    delivery_class.mark(error, delivery_class.RESENDABLE)
    return {"error": error_payload(error)}


def unfinished(
    request: sqlite3.Row, refusal: Mapping[str, Any], recorded: Callable[[int], bool | None] | None
) -> Mapping[str, Any]:
    """失敗で終える担当に残る依頼の返答を、追送だけは会話の記録に照らして決める。  pyfltr: allow-comment"""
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
    """会話を動かさずに終える担当の結果を、保存した行から作る。  pyfltr: allow-comment"""
    return {
        **{key: row.get(key) for key in ("status", "turn_seq", "finalized_at", "engine", "model", "effort", "model_type")},
        "agent_message": "",
        "label": row.get("label", ""),
    }
