from __future__ import annotations

import bisect
import math
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from agent_toolkit._common import antigravity_cli, usage_forecast, usage_observation


def _same(first: float | None, second: float | None) -> bool:
    return first == second or (first is not None and second is not None and usage_forecast.same_window(first, second))


def _capacity(weekly: Sequence[Mapping[str, Any]], hits: dict[float, float], duration: float) -> float | None:
    values = [row for row in weekly if row["used_percent"] is not None]
    stamps = [row["observed_at"] for row in values]
    increases = []
    for reset, hit in sorted(hits.items(), reverse=True):
        first = bisect.bisect_left(stamps, reset - duration)
        last = bisect.bisect_right(stamps, hit) - 1
        if first >= last or not _same(values[first]["resets_at"], values[last]["resets_at"]):
            continue
        increase = values[last]["used_percent"] - values[first]["used_percent"]
        if increase >= 0:
            increases.append(increase)
        if len(increases) == 5:
            break
    return statistics.median(increases) if increases else None


class Pace(TypedDict):
    W: float | None
    N: int | None
    S: float | None
    P: float | None
    will_leave_unused: bool | None
    unused_percent: float | None
    weekly_exhausted_at: float | None


def estimate(rows: Sequence[Mapping[str, Any]], now: float) -> Pace:
    weekly = []
    short = []
    for row in rows:
        seconds = row.get("duration_seconds") or usage_forecast.window_duration_seconds(row["window_id"])
        if seconds == usage_forecast.WEEK_SECONDS:
            weekly.append(row)
        elif seconds and 0 < seconds < usage_forecast.WEEK_SECONDS:
            short.append((seconds, row))
    latest = weekly[-1] if weekly else {}
    if latest.get("resets_at") is not None and latest["resets_at"] <= now:
        latest = {}
    remaining = 100 - latest["used_percent"] if latest.get("used_percent") is not None else None
    exhausted_at = next(
        (
            row["observed_at"]
            for row in weekly
            if row["resets_at"] is not None
            and latest.get("resets_at") is not None
            and usage_forecast.same_window(row["resets_at"], latest["resets_at"])
            and (row.get("rejected") or (row["used_percent"] or 0) >= 100)
        ),
        None,
    )
    count = capacity = possible = unused = None
    if short:
        duration = short[-1][0]
        if latest.get("resets_at") is not None:
            count = max(0, math.ceil((latest["resets_at"] - now) / duration))
        hits: dict[float, float] = {}
        for seconds, row in short:
            reset = row["resets_at"]
            if (
                seconds == duration
                and reset is not None
                and row["observed_at"] >= now - usage_forecast.WEEK_SECONDS
                and (row.get("rejected") or (row["used_percent"] or 0) >= 100)
            ):
                key = next((known for known in hits if usage_forecast.same_window(known, reset)), float(reset))
                hits.setdefault(key, min(float(reset), float(row["observed_at"])))
        capacity = _capacity(weekly, hits, duration)
        if remaining is not None and count is not None and capacity is not None:
            possible = min(remaining, count * capacity)
            unused = remaining - possible
    return {
        "W": remaining,
        "N": count,
        "S": capacity,
        "P": possible,
        "will_leave_unused": unused > 0 if unused is not None else None,
        "unused_percent": unused,
        "weekly_exhausted_at": exhausted_at,
    }


def by_quota(now: float) -> dict[tuple[str, str, str | None], Pace]:
    groups = defaultdict(list)
    for row in usage_observation.pacing_history(now):
        if row["scope"] == "all":
            family = antigravity_cli.quota_family(row["window_id"]) if row["engine"] == "agy" else None
            groups[row["engine"], row["account"], family].append(row)
    return {
        key: estimate([row for row in rows if row.get("contract") == rows[-1].get("contract")], now)
        for key, rows in groups.items()
    }
