from __future__ import annotations

import math
import time
from collections.abc import Mapping
from typing import Any

from agent_toolkit._common import claude_usage_limit, usage_forecast, usage_observation, usage_settings

THRESHOLD_PERCENT = 90
STALE_SECONDS = 300.0
_RECENT_SECONDS = 30 * 60
_MIN_SAMPLE_GAP_SECONDS = 5 * 60
type Reading = tuple[dict[str, Any] | None, usage_forecast.Forecast]


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def exceeds_threshold(prediction: usage_forecast.Forecast, *, threshold: int = THRESHOLD_PERCENT) -> bool:
    if prediction.kind in {"exhausted", "reached"}:
        return True
    return prediction.kind == "sufficient" and prediction.percent is not None and prediction.percent > threshold


def _observed_windows(current: float) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    try:
        profile = usage_settings.read_metadata("claude")
        account = profile.get("account")
        snapshot = (
            {"windows": usage_observation.latest_windows("claude", account)}
            if isinstance(account, str) and account
            else usage_observation.snapshot(now=current, include_history=False)
        )
    except OSError, ValueError:
        return {}, {}
    return snapshot, profile


def _weekly_reading(snapshot: Mapping[str, Any], profile: Mapping[str, Any], current: float) -> Reading:
    window = usage_forecast.claude_weekly_window(snapshot, profile)
    if window is None:
        return None, usage_forecast.Forecast("missing")
    return window, usage_forecast.forecast(window, now=current)


def observed(*, now: float | None = None) -> Reading:
    current = time.time() if now is None else now
    return _weekly_reading(*_observed_windows(current), current)


def _five_hour_average(window: Mapping[str, Any], current: float) -> usage_forecast.Forecast:
    return usage_forecast.forecast(
        {**window, "duration_seconds": claude_usage_limit.FIVE_HOUR_SECONDS},
        now=current,
        round_percent=False,
    )


def _five_hour_reading(window: dict[str, Any] | None, *, current: float) -> Reading:
    missing = usage_forecast.Forecast("missing")
    if window is None:
        return None, missing
    base = _five_hour_average(window, current)
    if base.kind in {"expired", "reached"}:
        return window, base
    account = window.get("account")
    reset = _number(window.get("resets_at"))
    stamp = _number(window.get("observed_at"))
    if not isinstance(account, str) or reset is None or stamp is None:
        return None, missing
    have_usage = _number(window.get("used_percent")) is not None
    start = current - _RECENT_SECONDS
    if have_usage and not start <= stamp <= current:
        return window, base

    earliest = start if have_usage else min(start, reset - claude_usage_limit.FIVE_HOUR_SECONDS)
    try:
        history = usage_observation.claude_five_hour_history(account, observed_since=earliest)
    except OSError, ValueError:
        return (window, base) if have_usage else (None, missing)
    samples = [
        row
        for row in history
        if row.get("resets_at") == reset
        and row.get("contract") == window.get("contract")
        and (sample := _number(row.get("observed_at"))) is not None
        and sample <= min(stamp, current)
        and _number(row.get("used_percent")) is not None
    ]
    if not have_usage:
        if not samples:
            return None, missing
        window = samples[0]
        base = _five_hour_average(window, current)
    return window, _recent_five_hour_forecast(window, samples, start=start, reset=reset, fallback=base)


def _recent_five_hour_forecast(
    window: Mapping[str, Any],
    samples: list[dict[str, Any]],
    *,
    start: float,
    reset: float,
    fallback: usage_forecast.Forecast,
) -> usage_forecast.Forecast:
    sample = _number(window.get("observed_at"))
    used = _number(window.get("used_percent"))
    if sample is None or used is None or fallback.kind == "reached":
        return fallback
    for previous in reversed(samples):
        stamp = _number(previous.get("observed_at"))
        prior = _number(previous.get("used_percent"))
        if stamp is not None and prior is not None and start <= stamp <= sample - _MIN_SAMPLE_GAP_SECONDS:
            pace = max(0.0, used - prior) / (sample - stamp)
            projected = used + pace * (reset - sample)
            if projected > 100:
                return usage_forecast.Forecast("exhausted", at=sample + (100 - used) / pace)
            return usage_forecast.Forecast("sufficient", percent=projected)
    return fallback


def observed_pacing(*, now: float | None = None) -> tuple[Reading, Reading]:
    current = time.time() if now is None else now
    snapshot, profile = _observed_windows(current)
    weekly = _weekly_reading(snapshot, profile, current)
    if not profile.get("account") and weekly[0] is not None:
        profile = {**profile, "account": weekly[0].get("account")}
    window = usage_forecast.claude_five_hour_window(snapshot, profile)
    return weekly, _five_hour_reading(window, current=current)


def blocking_reading(
    readings: tuple[Reading, Reading], *, fresh_at: float | None = None
) -> tuple[str, Mapping[str, Any], usage_forecast.Forecast] | None:
    for label, (window, prediction) in zip(("週次枠", "5時間枠"), readings, strict=True):
        if window is not None and (fresh_at is None or not stale(window, now=fresh_at)) and exceeds_threshold(prediction):
            return label, window, prediction
    return None


def stale(window: Mapping[str, Any] | None, *, now: float | None = None) -> bool:
    if window is None:
        return True
    current = time.time() if now is None else now
    observed_at = _number(window.get("observed_at"))
    if observed_at is None or current - observed_at > STALE_SECONDS:
        return True
    resets_at = _number(window.get("resets_at"))
    return resets_at is not None and resets_at <= current


def status(*, enabled: bool, now: float | None = None) -> dict[str, Any]:
    return _status(observed(now=now), enabled=enabled)


def pacing_status(*, enabled: bool, now: float | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    weekly, short = observed_pacing(now=now)
    return _status(weekly, enabled=enabled), _status(short, enabled=enabled)


def _status(reading: Reading, *, enabled: bool) -> dict[str, Any]:
    window, prediction = reading
    used_percent = _number(window.get("used_percent")) if window is not None else None
    resets_at = _number(window.get("resets_at")) if window is not None else None
    return {
        "enabled": enabled,
        "threshold": THRESHOLD_PERCENT,
        "forecast_kind": prediction.kind,
        "forecast": usage_forecast.format_forecast_ja(prediction),
        "projected_percent": prediction.percent,
        "used_percent": used_percent,
        "resets_at": resets_at,
        "blocked": enabled and exceeds_threshold(prediction),
    }
