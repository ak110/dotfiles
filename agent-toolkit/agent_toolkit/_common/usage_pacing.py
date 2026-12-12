from __future__ import annotations

import bisect
import math
import statistics
from collections import defaultdict
from typing import Any

from agent_toolkit._common import usage_forecast, usage_observation


def _capacity(weekly: list[dict[str, Any]], hits: dict[float, float], duration: float) -> float | None:
    values = [row for row in weekly if row["used_percent"] is not None]
    stamps = [row["observed_at"] for row in values]
    increases = []
    for reset, hit in sorted(hits.items(), reverse=True):
        first = bisect.bisect_left(stamps, reset - duration)
        last = bisect.bisect_right(stamps, hit) - 1
        if first >= last or values[first]["resets_at"] != values[last]["resets_at"]:
            continue
        increase = values[last]["used_percent"] - values[first]["used_percent"]
        if increase >= 0:
            increases.append(increase)
        if len(increases) == 5:
            break
    return statistics.median(increases) if increases else None


def estimate(rows: list[dict[str, Any]], now: float) -> dict[str, Any]:
    weekly = []
    short = []
    for row in rows:
        seconds = row.get("duration_seconds") or usage_forecast.window_duration_seconds(row["window_id"])
        if seconds == usage_forecast.WEEK_SECONDS:
            weekly.append(row)
        elif seconds and 0 < seconds < usage_forecast.WEEK_SECONDS:
            short.append((seconds, row))
    latest = weekly[-1] if weekly else {}
    remaining = 100 - latest["used_percent"] if latest.get("used_percent") is not None else None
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
                and (row["rejected"] or row["used_percent"] == 100)
            ):
                hits.setdefault(float(reset), min(float(reset), float(row["observed_at"])))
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
    }


def by_account(now: float) -> dict[tuple[str, str], dict[str, Any]]:
    groups = defaultdict(list)
    for row in usage_observation.pacing_history(now):
        if row["scope"] == "all":
            groups[row["engine"], row["account"]].append(row)
    return {
        key: estimate([row for row in rows if row.get("contract") == rows[-1].get("contract")], now)
        for key, rows in groups.items()
    }
