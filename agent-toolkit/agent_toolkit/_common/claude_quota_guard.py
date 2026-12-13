from __future__ import annotations

import math
import time
from collections.abc import Mapping
from typing import Any

from agent_toolkit._common import usage_forecast, usage_observation, usage_settings

# 週次枠の保護で止めたときの除外理由の書き出し。使用量の記録が利用枠による除外を見分けるのに使う。 pyfltr: allow-comment
REASON_PREFIX = "Claude週次枠の保護により新規Claudeサブスク委譲を抑制した"

STALE_SECONDS = usage_observation.FRESH_SECONDS
type Reading = tuple[dict[str, Any] | None, usage_forecast.ForecastResult]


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
    if not math.isfinite(margin) or not 0 <= margin <= 100:
        raise ValueError("0以上100以下の数値（%）で指定する")
    return margin


def threshold_percent(margin: str) -> float:
    return 100 - parse_margin_percent(margin)


DECAY_END_FRACTION = 0.9
WEEK_SECONDS = 7 * 86400.0


def effective_threshold(threshold: float, window: Mapping[str, Any] | None, *, now: float | None = None) -> float:
    """週の経過に合わせて余裕幅（100 − 閾値）を減らした閾値を返す。  pyfltr: allow-comment

    週の始めは設定どおりの余裕を残し、経過割合が`DECAY_END_FRACTION`に達すると0にする直線とする。
    リセットまでに枠を使い切りつつ、リセットまで遠いうちに速く使っても余裕を残すためである。
    リセットの時刻を観測できなければ減らさない。
    """
    if window is None:
        return threshold
    resets_at = _number(window.get("resets_at"))
    duration = _number(window.get("duration_seconds"))
    if duration is None or duration <= 0:
        duration = WEEK_SECONDS
    if resets_at is None:
        return threshold
    current = time.time() if now is None else now
    elapsed = min(1.0, max(0.0, (current - (resets_at - duration)) / duration))
    scale = max(0.0, (DECAY_END_FRACTION - elapsed) / DECAY_END_FRACTION)
    # 表示と判定がわずかな時刻の差で揺れないよう、0.1%単位に丸める。  # pyfltr: allow-comment
    return round(100.0 - (100.0 - threshold) * scale, 1)


def exceeds_threshold(
    prediction: usage_forecast.ForecastResult, *, threshold: float, window: Mapping[str, Any] | None, now: float | None = None
) -> bool:
    if prediction.kind == "reached":
        return True
    if window is None or prediction.kind not in {"exhausted", "sufficient"}:
        return False
    reset = _number(window.get("resets_at"))
    used = _number(window.get("used_percent"))
    duration = _number(window.get("duration_seconds")) or WEEK_SECONDS
    if reset is None or used is None:
        return False
    elapsed = 1 - (reset - (time.time() if now is None else now)) / duration
    if elapsed >= DECAY_END_FRACTION:
        return False
    # 前半は従来のペースを保ち、後半は週の90%で使い切れるように許容する消費割合を直線で増やす。 pyfltr: allow-comment
    allowed = elapsed if elapsed <= 0.5 else 0.5 + 0.5 * (elapsed - 0.5) / (DECAY_END_FRACTION - 0.5)
    return used > threshold * allowed


def released_at(window: Mapping[str, Any], *, threshold: float, now: float) -> float | None:
    """使用率が今のまま増えないときに保護が解ける時刻。リセットの時刻を観測できなければNone。  pyfltr: allow-comment

    `threshold`は設定の閾値。週が進むほど見込みは下がり閾値は上がるため、停止の判定そのものを時刻で二分探索する。
    """
    resets_at = _number(window.get("resets_at"))
    if resets_at is None or resets_at <= now:
        return None

    def blocked(at: float) -> bool:
        prediction = usage_forecast.forecast({**window, "observed_at": at, "usage_observed_at": at}, now=at)
        return exceeds_threshold(prediction, threshold=effective_threshold(threshold, window, now=at), window=window, now=at)

    low, high = now, resets_at
    while high - low > 1.0:
        middle = (low + high) / 2
        low, high = (middle, high) if blocked(middle) else (low, middle)
    return high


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
        return None, usage_forecast.NoProjection("missing")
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
    configured = threshold
    threshold = effective_threshold(configured, window, now=now)
    used_percent = _number(window.get("used_percent")) if window is not None else None
    resets_at = _number(window.get("resets_at")) if window is not None else None
    return {
        "enabled": enabled,
        "threshold": threshold,
        "configured_threshold": configured,
        "forecast_kind": prediction.kind,
        "forecast": usage_forecast.format_forecast_ja(prediction),
        "projected_percent": prediction.percent if prediction.kind == "sufficient" else None,
        "used_percent": used_percent,
        "resets_at": resets_at,
        "blocked": enabled and exceeds_threshold(prediction, threshold=threshold, window=window, now=now),
    }
