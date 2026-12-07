from __future__ import annotations

import math
import time
from collections.abc import Mapping
from typing import Any

from agent_toolkit._common import usage_forecast, usage_observation, usage_settings

# 週次枠の保護で止めた時の除外理由の書き出し。使用量の記録が利用枠による除外を見分けるのに使う。 pyfltr: allow-comment
REASON_PREFIX = "Claude週次枠の保護により新規Claudeサブスク委譲を抑制した"

STALE_SECONDS = 300.0
type Reading = tuple[dict[str, Any] | None, usage_forecast.Forecast]


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def parse_margin_percent(value: str) -> float:
    try:
        margin = float(value)
    except ValueError:
        margin = math.nan
    if not math.isfinite(margin) or not 0 <= margin < 100:
        raise ValueError("0以上100未満の数値（%）で指定する")
    return margin


def threshold_percent(margin: str) -> float:
    return 100 - parse_margin_percent(margin)


def exceeds_threshold(prediction: usage_forecast.Forecast, *, threshold: float) -> bool:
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


def stale(window: Mapping[str, Any] | None, *, now: float | None = None) -> bool:
    if window is None:
        return True
    current = time.time() if now is None else now
    observed_at = _number(window.get("observed_at"))
    if observed_at is None or current - observed_at > STALE_SECONDS:
        return True
    resets_at = _number(window.get("resets_at"))
    return resets_at is not None and resets_at <= current


def status(*, enabled: bool, threshold: float, now: float | None = None) -> dict[str, Any]:
    window, prediction = observed(now=now)
    used_percent = _number(window.get("used_percent")) if window is not None else None
    resets_at = _number(window.get("resets_at")) if window is not None else None
    return {
        "enabled": enabled,
        "threshold": threshold,
        "forecast_kind": prediction.kind,
        "forecast": usage_forecast.format_forecast_ja(prediction),
        "projected_percent": prediction.percent,
        "used_percent": used_percent,
        "resets_at": resets_at,
        "blocked": enabled and exceeds_threshold(prediction, threshold=threshold),
    }
