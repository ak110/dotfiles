"""管理サービスが残した、`send_message`の配送IDの記録を読む。担当のDBの配送と同じ形と案内で返す。  pyfltr: allow-comment

記録は委譲のルートの状態ディレクトリに会話ごとに置かれ、`reserved`（予約のまま）・`accepted`・`unconfirmed`・`not_delivered`を持つ。
確定した段階と根拠があれば`{"mark", "stage", "reason"}`の形になる。
起こしの記録は、予約時の試行識別子が一致する時だけ、更新できなかった確証のファイルで補う。
"""

from __future__ import annotations

import json
import pathlib
from typing import Any, Literal, cast

from agent_toolkit._agents_server import shared_layout
from agent_toolkit._common import delivery_class
from agent_toolkit._common.diagnostic_redaction import redact_secrets

type Mark = Literal["reserved", "accepted", "unconfirmed", "not_delivered"]

_MARKS = frozenset({"reserved", "accepted", "unconfirmed", "not_delivered"})
RESEND_ACTION = "同じ本文と配送IDで`send_message`を再実行する"
_CHECK_ACTION = "同じ指示を再送せず、`show`と`atk agents wait`で受理の根拠を確認する"
RECEIPT_ACTION: dict[Mark, str] = {
    "accepted": "同じ指示を再送せず、`atk agents wait`で結果を受け取る",
    "not_delivered": RESEND_ACTION,
    "unconfirmed": _CHECK_ACTION,
    "reserved": _CHECK_ACTION,
}


def absent(delivery_id: str) -> dict[str, str]:
    return {
        "delivery_id": delivery_id,
        "mark": "not_delivered",
        "stage": "not_received",
        "reason": "この配送IDの記録がありません",
        "next_action": RESEND_ACTION,
    }


def before_send_error(stage: str, error: BaseException | str) -> dict[str, Any]:
    reason = error if isinstance(error, str) else f"{type(error).__name__}: {error}"
    detail = redact_secrets(f"{stage}: {reason}")
    return {"requestNotSent": True, "beforeSendReason": " ".join(detail.splitlines())[:500]}


def _mark(value: object) -> Mark:
    if isinstance(value, dict):
        value = value.get("mark")
    if isinstance(value, str) and value.startswith("reserved:"):
        return "reserved"
    return cast("Mark", value) if isinstance(value, str) and value in _MARKS else "unconfirmed"


def _read(path: pathlib.Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError("配送管理表の書式を解釈できない")
    return value


def receipt(
    root_session_id: str | None, session_id: str, delivery_id: str, state_root: pathlib.Path | None = None
) -> dict[str, str] | None:
    """確定区分・根拠・次の操作を返す。記録がなければNoneを返す。  pyfltr: allow-comment"""
    if root_session_id is None:
        return None
    directory = shared_layout.status_directory(root_session_id, state_root) / "deliveries"
    value = _read(directory / f"{session_id}.json").get(delivery_id)
    attempt = delivery_class.wake_attempt(delivery_id)
    if attempt and value == f"reserved:{attempt}":
        saved = _read(directory / f"{session_id}.{attempt}.receipt")
        if (saved.get("session"), saved.get("delivery_id"), saved.get("attempt")) == (session_id, delivery_id, attempt):
            value = saved
    if value is None:
        return None
    mark = _mark(value)
    found = {"mark": mark, "next_action": RECEIPT_ACTION[mark]}
    if isinstance(value, dict):
        found.update({key: value[key] for key in ("stage", "reason", "attempt") if isinstance(value.get(key), str)})
        if mark == "not_delivered" and "attempt" in found:
            found["next_action"] = "手動で再送せず、スーパーバイザーの次の点検で新しい配送IDによる再試行を待つ"
    return found


def lookup(
    root_session_id: str | None, session_id: str, delivery_id: str, state_root: pathlib.Path | None = None
) -> dict[str, str]:
    """`show`向けに配送IDの照会結果を返す。未記録は未到達（`not_delivered`）として返す。  pyfltr: allow-comment"""
    found = receipt(root_session_id, session_id, delivery_id, state_root)
    return absent(delivery_id) if found is None else {"delivery_id": delivery_id, **found}
