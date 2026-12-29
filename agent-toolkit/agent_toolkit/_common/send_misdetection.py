from __future__ import annotations

import hashlib
import json
import re
import time
from collections import defaultdict
from typing import NotRequired, TypedDict

lazy from agent_toolkit._common import session_record_paths, session_state
lazy from agent_toolkit._common.file_lock import locked_rotate_and_append


class Claim(TypedDict):
    check: str
    reason: str


RETRY = frozenset(
    {
        "response-language",
        "decision-request",
    }
)


def parse(value: object) -> tuple[list[Claim], str | None]:
    if value is None:
        return [], None
    if not isinstance(value, list) or not value:
        return [], "misdetectionには判定名と理由の組を1件以上指定する。"
    claims: list[Claim] = []
    for item in value:
        if not isinstance(item, dict) or set(item) - {"check", "reason"}:
            return [], "申告はcheckとreasonだけで指定する。"
        check, reason = item.get("check"), item.get("reason")
        if not isinstance(check, str) or check not in RETRY:
            return [], f"申告できる判定: {', '.join(sorted(RETRY))}。"
        if not isinstance(reason, str) or not reason.strip() or len(reason.splitlines()) != 1:
            return [], "申告のreasonには、誤検出と判断した理由を1行で書く。"
        if any(claim["check"] == check for claim in claims):
            return [], "同じ判定を重ねて指定できない。"
        claims.append({"check": check, "reason": reason.strip()})
    return claims, None


def retry_checks(claims: list[Claim]) -> set[str]:
    return {claim["check"] for claim in claims}


def retry_hint(check: str) -> str:
    return f" 判定名は `{check}`。"


def rejection_check(reason: str) -> str | None:
    return next((check for check in sorted(RETRY) if f"判定名は `{check}`。" in reason), None)


def _body_key(message: str) -> str:
    return hashlib.sha256(message.encode(errors="surrogatepass")).hexdigest()


_REJECTIONS = "send_misdetection_body_rejections"


class _Rejection(TypedDict):
    status: str
    sources: dict[str, str]
    reservation_id: NotRequired[str]


def remember_rejection(session_id: str, check: str, message: str, location: str) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        return False
    key = _body_key(message)

    def update(state: dict) -> dict:
        seen: dict[str, _Rejection] = state.setdefault(_REJECTIONS, {})
        entry = seen.pop(key, None)
        if entry is None or entry["status"] != "pending":
            entry = _Rejection(status="pending", sources={})
        entry["sources"][check] = location
        seen[key] = entry
        if len(seen) > 200:
            oldest = next((item for item, value in seen.items() if value["status"] != "reserved"), None)
            if oldest is not None:
                seen.pop(oldest)
        return state

    return session_state.update_state(session_id, update)


def rejection_sources(session_id: str, checks: set[str], message: object) -> dict[str, str]:
    if not checks or not isinstance(message, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        return {}
    entry = session_state.read_state(session_id).get(_REJECTIONS, {}).get(_body_key(message), {})
    if entry.get("status") != "pending":
        return {}
    return {check: source for check, source in entry["sources"].items() if check in checks}


class RejectionStateError(RuntimeError):
    pass


def take_rejections(session_id: str, checks: set[str], message: str, reservation_id: str) -> dict[str, str] | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        return None if checks else {}
    key = _body_key(message)
    current = session_state.read_state(session_id).get(_REJECTIONS, {}).get(key)
    if current is None:
        return None if checks else {}
    taken: dict[str, str] = {}
    evaluated = False

    def update(state: dict) -> dict | None:
        nonlocal evaluated
        evaluated = True
        entry = state.get(_REJECTIONS, {}).get(key)
        if entry is None or entry["status"] != "pending" or checks - entry["sources"].keys():
            return None
        taken.update(entry["sources"])
        entry["status"] = "reserved"
        entry["reservation_id"] = reservation_id
        return state

    if session_state.update_state(session_id, update):
        return taken
    if not evaluated or taken:
        raise RejectionStateError("未送達記録を更新できない。")
    return None


def finish_rejection(session_id: str, message: str, reservation_id: str, *, failed: bool) -> None:
    def update(state: dict) -> dict | None:
        entry = state.get(_REJECTIONS, {}).get(_body_key(message))
        if entry is None or entry["status"] != "reserved" or entry.get("reservation_id") != reservation_id:
            return None
        del entry["reservation_id"]
        entry["status"] = "pending" if failed else "sent"
        return state

    session_state.update_state(session_id, update)


def record(session_id: str, claims: list[Claim], delivery_id: str | None, *, sources: dict[str, str] | None = None) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        return False
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
    for item in claims:
        logged = json.dumps(
            {
                **item,
                "source": (sources or {}).get(item["check"], delivery_id),
                "session_id": session_id,
            },
            ensure_ascii=False,
        )
        locked_rotate_and_append(
            session_record_paths.stop_log_path(session_id),
            f"{timestamp} decision=send_misdetection claim={logged}\n",
            1_000_000,
        )
    return True


def summary(session_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        return ""
    active = session_record_paths.stop_log_path(session_id)
    grouped: dict[str, list[dict]] = defaultdict(list)
    for path in (active.with_suffix(active.suffix + ".1"), active):
        try:
            rows = path.read_text(encoding="utf-8").splitlines()
        except OSError, UnicodeError:
            continue
        for row in rows:
            _, marker, data = row.partition(" decision=send_misdetection claim=")
            if not marker:
                continue
            try:
                claim = json.loads(data)
            except ValueError:
                continue
            if isinstance(claim, dict) and isinstance(claim.get("check"), str) and claim["check"] in RETRY:
                grouped[claim["check"]].append(claim)
    if not grouped:
        return ""
    lines = [
        "",
        "## 送達本文の判定に対する誤検出の申告",
        "",
        "対象セッションの取得できた判定ログにある申告件数であり、誤検出を確認した件数ではない。多い判定から修正・撤去の要否を検討する。",
    ]
    for check, claims in sorted(grouped.items(), key=lambda item: (-len(item[1]), item[0])):
        lines.append(f"- {check}: {len(claims)}件")
        lines.extend(f"  - {claim.get('source')}: {claim.get('reason')}" for claim in claims)
    return "\n".join(lines) + "\n"
