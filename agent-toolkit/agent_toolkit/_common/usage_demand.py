from __future__ import annotations

import hashlib
import math
import time
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, TypedDict

from agent_toolkit._common import usage_consumption, usage_observation, usage_settings

_SLOT = usage_observation.HISTORY_SLOT_SECONDS
_WEEK = 7 * 86400
_HISTORY = 4 * _WEEK
_TABLE = """CREATE TABLE IF NOT EXISTS manual_activity(
    account TEXT NOT NULL, slot INTEGER NOT NULL, PRIMARY KEY(account,slot)
)"""


def _key() -> str | None:
    profile = usage_settings.read_metadata("claude")
    identity = profile.get("account_key")
    if not identity or str(identity).startswith("unknown"):
        return None
    return hashlib.sha256(f"{usage_settings.context_id()}:{identity}".encode()).hexdigest()


def record_manual() -> None:
    """同じ30分内の手動入力を1回の活動として扱い、発話や会話IDを保存しない。 pyfltr: allow-comment"""
    key = _key()
    if key is None:
        return
    slot = int(time.time()) // _SLOT
    with usage_observation.allocation_database(usage_observation.state_dir(), write=True, best_effort=True) as db:
        if db is None:
            return
        db.execute(_TABLE)
        db.execute("DELETE FROM manual_activity WHERE slot<?", (slot - _HISTORY // _SLOT,))
        db.execute("INSERT OR IGNORE INTO manual_activity VALUES (?,?)", (key, slot))


def activity() -> list[int]:
    key = _key()
    if not key:
        return []
    with usage_observation.allocation_database(usage_observation.state_dir(), write=False) as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='manual_activity'").fetchone():
            return []
        return [row[0] for row in db.execute("SELECT slot FROM manual_activity WHERE account=? ORDER BY slot", (key,))]


class Demand(TypedDict):
    manual_half_hours_last_day: int
    observed_at: float | None
    resets_at: float | None
    matching_half_hours: int | None
    manual_window_percent: float | None
    other_window_percent: float | None


def _increases(history: Sequence[Mapping[str, Any]], contract: str | None) -> Iterator[tuple[float, float, float]]:
    """直前の観測時刻、観測時刻、その間に増えた使用率を、古い順に返す。 pyfltr: allow-comment"""
    observations = (
        usage_consumption.Observation(row["observed_at"], row.get("window_id"), row["resets_at"], row["used_percent"])
        for row in reversed(history)
        # 使用率のない通知は消費を示さない。使用率のある観測どうしの間隔で、途切れを判定する。  pyfltr: allow-comment
        if row.get("used_percent") is not None and row.get("resets_at") and row.get("contract") == contract
    )
    spans: dict[int, tuple[float | None, float]] = {}
    for stamp, window, percent, restarted in usage_consumption.increases(observations):
        before, latest = spans.get(window, (None, stamp))
        if stamp > latest:
            before, latest = latest, stamp
        spans[window] = before, latest
        if before is not None and stamp - before <= _SLOT:
            # 期間の最初と回復の直後の値は、識別子ごとのずれを含むため、需要に数えない。  pyfltr: allow-comment
            yield before, stamp, 0.0 if restarted else percent


def estimate(slots: list[int], history: Sequence[Mapping[str, Any]], now: float) -> Demand:
    """4週分の同じ時間帯を比べる。手動と自動が混ざる区間の消費は手動需要の上側に使う。 pyfltr: allow-comment"""
    latest = history[0] if history else {}
    reset = latest.get("resets_at")
    current = int(now) // _SLOT
    recent = {slot for slot in slots if 0 <= current - slot <= _HISTORY // _SLOT}
    today = sum(current - slot < 86400 // _SLOT for slot in recent)
    result: Demand = {
        "manual_half_hours_last_day": today,
        "observed_at": latest.get("observed_at"),
        "resets_at": reset,
        "matching_half_hours": None,
        "manual_window_percent": None,
        "other_window_percent": None,
    }
    if (
        not reset
        or not now < reset <= now + _WEEK + 60
        or not 0 <= now - latest["observed_at"] <= usage_observation.FRESH_SECONDS
    ):
        return result
    comparable = [
        {slot for slot in recent if current <= slot + offset < math.ceil(reset / _SLOT)}
        for offset in range(_WEEK // _SLOT, _HISTORY // _SLOT + 1, _WEEK // _SLOT)
    ]
    result["matching_half_hours"] = max(map(len, comparable)) if recent else None
    manual: dict[int, float] = {}
    other = 0.0
    measured = False
    for before, stamp, delta in _increases(history, latest.get("contract")):
        measured = True
        slot = int(before) // _SLOT
        if slot in recent:
            manual[slot] = manual.get(slot, 0.0) + delta
        elif 0 <= now - stamp < 86400:
            other += delta
    if measured:
        result["other_window_percent"] = round(other, 2)
    matches = [sum(manual[s] for s in row) for row in comparable if row and row <= manual.keys()]
    if matches:
        result["manual_window_percent"] = round(max(matches), 2)
    return result


def forecast() -> Demand:
    now = time.time()
    account = usage_settings.read_metadata("claude").get("account")
    history = usage_observation.claude_weekly_history(account, observed_since=now - _HISTORY) if account else []
    return estimate(activity(), history, now)
