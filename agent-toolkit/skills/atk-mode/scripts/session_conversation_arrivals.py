"""会話圧縮後の要約へ載せる、委譲先の結果と他のセッションからの連絡の到着を記録から取り出す。

実行環境が挿入した本文は発話から除かれ、`atk agents wait`の結果はツールの結果に入るため、
到着を別の種類のイベントとして示さないと、要約から結果が届いたことも処理の進み具合も読み取れない。  pyfltr: allow-comment
"""

from __future__ import annotations

import json
import re
from typing import Any

from session_evidence_extract import _Record, _text_blocks
from session_evidence_wait import wait_arrivals, wait_result_events

ARRIVAL_KIND = "arrival"

_AGENT_HANDBACK_PREFIX = "Another Claude session sent a message:"
_REPORT_FOLLOWS = "The report follows:"
_FROM_ATTRIBUTE = re.compile(r"""\bfrom=["']([^"']+)["']""")


def runtime_arrival(text: str) -> dict[str, str] | None:
    stripped = text.strip()
    if stripped.startswith("<task-notification>"):
        return {
            "source": "task-notification",
            "who": _tag(stripped, "task-id") or "不明",
            "status": _tag(stripped, "status") or "不明",
            "text": " ".join(
                part
                for part in (
                    _tag(stripped, "summary"),
                    _tag(stripped, "result"),
                    f"出力: {_tag(stripped, 'output-file')}" if _tag(stripped, "output-file") else "",
                )
                if part
            ),
        }
    if stripped.startswith("<subagent_notification>"):
        return _subagent_notification(stripped)
    if stripped.startswith(_AGENT_HANDBACK_PREFIX):
        return _agent_handback(stripped)
    if stripped.startswith("<cross-session-message"):
        opening, _, rest = stripped.partition(">")
        sender = _FROM_ATTRIBUTE.search(opening)
        return {
            "source": "cross-session-message",
            "who": sender[1] if sender else "不明",
            "status": "連絡",
            "text": rest.removesuffix("</cross-session-message>"),
        }
    return None


def completion_arrival(text: str) -> dict[str, str]:
    who, separator, summary = text.partition(": ")
    if not separator or "\n" in who or len(who) > 80:
        return {"source": "完了報告", "who": "不明", "status": "completed", "text": text}
    return {"source": "Agent", "who": who, "status": "completed", "text": summary}


def task_notification_events(records: list[_Record]) -> list[dict[str, Any]]:
    """Claude Codeのバックグラウンドの処理とAgentツールの完了・失敗の通知を、状態によらず到着のイベントにする。

    抽出の共通イベントは完了した通知だけを完了報告として残すため、
    失敗や停止の通知はここで記録から直接読む。  pyfltr: allow-comment
    """
    events: list[dict[str, Any]] = []
    for record in records:
        entry = record.entry
        message = entry.get("message")
        if entry.get("type") != "user" or not isinstance(message, dict):
            continue
        for text in _text_blocks(message.get("content")):
            if text.lstrip().startswith("<task-notification>") and (arrival := runtime_arrival(text)):
                events.append({"kind": ARRIVAL_KIND, "line": record.line, "timestamp": entry.get("timestamp"), **arrival})
    return events


def wait_arrival_events(records: list[_Record]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for event, _bodies in wait_result_events(records):
        events.extend(
            {
                "kind": ARRIVAL_KIND,
                "source": "agents wait",
                "line": event["line"],
                "timestamp": event.get("timestamp"),
                **arrival,
            }
            for arrival in wait_arrivals(event["text"])
        )
    return events


def _tag(text: str, name: str) -> str:
    matched = re.search(rf"<{name}>(.*?)</{name}>", text, flags=re.DOTALL)
    return matched[1].strip() if matched else ""


def _subagent_notification(text: str) -> dict[str, str]:
    body = text.removeprefix("<subagent_notification>").removesuffix("</subagent_notification>").strip()
    arrival = {"source": "subagent_notification", "who": "不明", "status": "不明", "text": body}
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return arrival
    if not isinstance(payload, dict):
        return arrival
    arrival["who"] = str(payload.get("agent_path") or payload.get("agent_id") or "不明")
    status = payload.get("status")
    if isinstance(status, dict) and status:
        key, value = next(iter(status.items()))
        arrival["status"] = str(key)
        arrival["text"] = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    elif isinstance(status, str):
        arrival["status"] = status
        arrival["text"] = ""
    return arrival


def _agent_handback(text: str) -> dict[str, str]:
    sender = _FROM_ATTRIBUTE.search(text)
    body = text.removeprefix(_AGENT_HANDBACK_PREFIX)
    body = body.split(_REPORT_FOLLOWS, 1)[1] if _REPORT_FOLLOWS in body else re.sub(r"^\s*<agent-message[^>]*>", "", body)
    body = body.strip().removesuffix("</agent-message>").strip()
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    return {
        "source": "agent hand-back",
        "who": sender[1] if sender else "不明",
        # 委譲先の返却は先頭行に状態（`状態: completed`や役割文書の固定行）を置く。  pyfltr: allow-comment
        "status": lines[0] if lines else "不明",
        "text": " ".join(lines[1:]),
    }
