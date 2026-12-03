from __future__ import annotations

import dataclasses
import datetime
import math
import time
from collections.abc import Mapping
from typing import Any

from agent_toolkit._common import claude_usage_limit, display_time

DAY_SECONDS = 86400
WEEK_SECONDS = 7 * DAY_SECONDS
JST = datetime.timezone(datetime.timedelta(hours=9))


@dataclasses.dataclass(frozen=True)
class Forecast:
    kind: str
    at: float | None = None
    percent: float | None = None


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def forecast(window: Mapping[str, Any], now: float | None = None, *, round_percent: bool = True) -> Forecast:
    current = time.time() if now is None else now
    reset = _finite_number(window.get("resets_at"))
    percent = _finite_number(window.get("used_percent"))
    if reset is not None and reset <= current:
        return Forecast("expired")
    if window.get("rejected") or (percent is not None and percent >= 100):
        return Forecast("reached", at=current)
    duration = _finite_number(window.get("duration_seconds"))
    if duration is None or duration <= 0:
        window_id = str(window.get("window_id") or "")
        if "weekly" in window_id:
            duration = 7 * 86400.0
        elif "five_hour" in window_id:
            duration = float(claude_usage_limit.FIVE_HOUR_SECONDS)
    if percent is None or reset is None or duration is None or duration <= 0:
        return Forecast("missing")
    if percent == 0:
        return Forecast("zero")
    start = reset - duration
    sample = _finite_number(window.get("usage_observed_at"))
    if sample is None:
        sample = _finite_number(window.get("observed_at"))
    if sample is None:
        return Forecast("missing")
    elapsed = sample - start
    if not math.isfinite(elapsed) or elapsed < duration * 0.01 or elapsed > duration:
        return Forecast("early")
    at = start + elapsed * 100.0 / percent
    if at < reset:
        return Forecast("exhausted", at=at)
    projected = percent * duration / elapsed
    return Forecast("sufficient", percent=round(projected) if round_percent else projected)


def format_forecast_ja(result: Forecast) -> str:
    if result.kind == "reached":
        return "上限に到達"
    if result.kind == "exhausted":
        return f"上限に達する見込み（{display_time.format_display_time(result.at, weekday=True)}）"
    if result.kind == "sufficient" and result.percent is not None:
        return f"リセットまでもつ見込み（リセット時点で約{result.percent:.0f}%）"
    if result.kind == "zero":
        return "使用率0%"
    if result.kind == "early":
        return "経過が短いため見込み不明"
    if result.kind == "expired":
        return "リセット済み"
    return "見込み不明"


def _matching_windows(
    observed: Mapping[str, Any],
    profile: Mapping[str, Any],
    engine: str,
) -> list[dict[str, Any]]:
    account = profile.get("account")
    contract = profile.get("contract", "")
    matched: list[dict[str, Any]] = []
    for raw in observed.get("windows", ()):
        if not isinstance(raw, Mapping) or raw.get("engine") != engine:
            continue
        if account and raw.get("account") != account:
            continue
        if contract and not str(contract).startswith("unknown") and raw.get("contract") != contract:
            continue
        matched.append(dict(raw))
    matched.sort(key=lambda item: _finite_number(item.get("observed_at")) or 0.0, reverse=True)
    return matched


def claude_weekly_window(
    observed: Mapping[str, Any],
    profile: Mapping[str, Any],
) -> dict[str, Any] | None:
    for window in _matching_windows(observed, profile, "claude"):
        kind = window.get("window_id")
        if kind in {"weekly_all", "seven_day"}:
            window.setdefault("duration_seconds", WEEK_SECONDS)
            return window
    return None


def claude_five_hour_window(
    observed: Mapping[str, Any],
    profile: Mapping[str, Any],
) -> dict[str, Any] | None:
    return next(
        (
            window
            for window in _matching_windows(observed, profile, "claude")
            if window.get("window_id") in claude_usage_limit.FIVE_HOUR_WINDOW_IDS and window.get("scope") == "all"
        ),
        None,
    )


def codex_weekly_window(
    observed: Mapping[str, Any],
    profile: Mapping[str, Any],
) -> dict[str, Any] | None:
    for window in _matching_windows(observed, profile, "codex"):
        duration = _finite_number(window.get("duration_seconds"))
        kind = str(window.get("window_id") or "")
        if duration == WEEK_SECONDS or "secondary" in kind or "weekly" in kind:
            window.setdefault("duration_seconds", WEEK_SECONDS)
            return window
    return None


def is_high_utilization(
    window: Mapping[str, Any] | None,
    *,
    threshold: float = 90.0,
    now: float | None = None,
) -> bool:
    if window is None:
        return False
    current = time.time() if now is None else now
    reset = _finite_number(window.get("resets_at"))
    if reset is not None and reset <= current:
        return False
    if window.get("rejected"):
        return True
    percent = _finite_number(window.get("used_percent"))
    return percent is not None and percent >= threshold
