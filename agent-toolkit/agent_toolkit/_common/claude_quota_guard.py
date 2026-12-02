from __future__ import annotations

import math
import time
from collections.abc import Mapping
from typing import Any

from agent_toolkit._common import usage_forecast, usage_observation, usage_settings

THRESHOLD_PERCENT = 90
STALE_SECONDS = 300.0


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def exceeds_threshold(prediction: usage_forecast.Forecast, *, threshold: int = THRESHOLD_PERCENT) -> bool:
    if prediction.kind in {"exhausted", "reached"}:
        return True
    return prediction.kind == "sufficient" and prediction.percent is not None and prediction.percent > threshold


def observed(*, now: float | None = None) -> tuple[dict[str, Any] | None, usage_forecast.Forecast]:
    current = time.time() if now is None else now
    try:
        snapshot = usage_observation.snapshot(now=current, include_history=False)
        profile = usage_settings.read_metadata("claude")
    except OSError, ValueError:
        return None, usage_forecast.Forecast("missing")
    window = usage_forecast.claude_weekly_window(snapshot, profile)
    if window is None:
        return None, usage_forecast.Forecast("missing")
    return window, usage_forecast.forecast(window, now=current)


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
    window, prediction = observed(now=now)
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
