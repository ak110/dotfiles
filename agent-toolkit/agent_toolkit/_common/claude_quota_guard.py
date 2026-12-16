from __future__ import annotations

import dataclasses
import json
import math
import pathlib
import sqlite3
import time
from collections.abc import Mapping
from typing import Any, Literal

from agent_toolkit._common import display_time, file_lock, state_paths, usage_forecast, usage_observation, usage_settings
from agent_toolkit._common.atomic_file import atomic_write

# 週次枠の保護で止めたときの除外理由の書き出し。使用量の記録が利用枠による除外を見分けるのに使う。 pyfltr: allow-comment
REASON_PREFIX = "Claude週次枠の保護により新規Claudeサブスク委譲を抑制した"

STALE_SECONDS = usage_observation.FRESH_SECONDS
RECENT_SECONDS = 3 * 3600.0
"""直近の消費速度を測る最短の区間。  pyfltr: allow-comment

週の開始からの平均は、週の前半の多い消費を長く引きずり、消費が止まった後も停止を続けるため、停止の判定はこの区間の速度で行う。
"""
type Reading = tuple[dict[str, Any] | None, usage_forecast.ForecastResult]
type Point = tuple[float, float]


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


@dataclasses.dataclass(frozen=True)
class GuardDecision:
    blocked: bool
    reason: Literal["reached", "threshold", "pace"] | None
    threshold: float
    used_percent: float | None
    exhausted_at: float | None
    decay_end_at: float | None


def decay_end_at(window: Mapping[str, Any] | None) -> float | None:
    if window is None:
        return None
    reset = _number(window.get("resets_at"))
    if reset is None:
        return None
    duration = _number(window.get("duration_seconds"))
    if duration is None or duration <= 0:
        duration = WEEK_SECONDS
    return reset - (1.0 - DECAY_END_FRACTION) * duration


def evaluate(
    prediction: usage_forecast.ForecastResult, *, threshold: float, window: Mapping[str, Any] | None, now: float | None = None
) -> GuardDecision:
    used = _number(window.get("used_percent")) if window is not None else None
    reset = _number(window.get("resets_at")) if window is not None else None
    duration = _number(window.get("duration_seconds")) if window is not None else None
    if duration is None or duration <= 0:
        duration = WEEK_SECONDS
    end_at = decay_end_at(window)
    exhausted_at = prediction.at if prediction.kind == "exhausted" else None
    if prediction.kind == "reached":
        return GuardDecision(True, "reached", threshold, used, exhausted_at, end_at)
    if window is None or reset is None or prediction.kind == "expired":
        return GuardDecision(False, None, threshold, used, exhausted_at, end_at)
    current = time.time() if now is None else now
    elapsed = 1.0 - (reset - current) / duration
    if elapsed >= DECAY_END_FRACTION:
        return GuardDecision(False, None, threshold, used, exhausted_at, end_at)
    if used is not None and used >= threshold:
        return GuardDecision(True, "threshold", threshold, used, exhausted_at, end_at)
    if exhausted_at is not None and end_at is not None and exhausted_at < end_at:
        return GuardDecision(True, "pace", threshold, used, exhausted_at, end_at)
    return GuardDecision(False, None, threshold, used, exhausted_at, end_at)


def exceeds_threshold(
    prediction: usage_forecast.ForecastResult, *, threshold: float, window: Mapping[str, Any] | None, now: float | None = None
) -> bool:
    return evaluate(prediction, threshold=threshold, window=window, now=now).blocked


def format_forecast(prediction: usage_forecast.ForecastResult, decision: GuardDecision, *, enabled: bool = True) -> str:
    base = usage_forecast.format_forecast_ja(prediction)
    if not enabled:
        return base
    if decision.reason == "pace" and decision.exhausted_at is not None and decision.decay_end_at is not None:
        at_text = display_time.format_display_time(decision.exhausted_at, weekday=True)
        end_text = display_time.format_display_time(decision.decay_end_at, weekday=True)
        return f"上限に達する見込み（{at_text}、余裕幅が0になる時刻={end_text}より前）"
    if decision.reason == "threshold" and decision.used_percent is not None:
        return f"{base}（使用率={decision.used_percent:g}%、閾値={decision.threshold:g}%以上）"
    if (
        not decision.blocked
        and prediction.kind == "exhausted"
        and decision.exhausted_at is not None
        and decision.decay_end_at is not None
    ):
        at_text = display_time.format_display_time(decision.exhausted_at, weekday=True)
        end_text = display_time.format_display_time(decision.decay_end_at, weekday=True)
        return f"上限に達する見込み（{at_text}、余裕幅が0になる時刻={end_text}以降のため停止していない）"
    return base


def format_release_estimate(released: float | None, *, explain: bool) -> str:
    if released is None:
        return ""
    stamp = display_time.format_display_time(released, weekday=True)
    assumption = "（使用率がこれ以上増えない場合。増えると再び停止することがある）" if explain else ""
    return f"解除見込み {stamp}{assumption}"


def with_forecast_rate_assumption(text: str, *, forecast_kind: str) -> str:
    return f"{text}（見込みに使った消費速度が続く場合）" if forecast_kind == "exhausted" else text


def format_block_reason(window: Mapping[str, Any], prediction: usage_forecast.ForecastResult, decision: GuardDecision) -> str:
    used = decision.used_percent
    used_text = f"{used:g}%" if used is not None else "不明"
    reset_text = display_time.format_display_time(window.get("resets_at"), weekday=True)
    if decision.reason == "pace" and decision.exhausted_at is not None and decision.decay_end_at is not None:
        at_text = with_forecast_rate_assumption(
            display_time.format_display_time(decision.exhausted_at, weekday=True),
            forecast_kind=prediction.kind,
        )
        end_text = display_time.format_display_time(decision.decay_end_at, weekday=True)
        return REASON_PREFIX + (
            f"（到達見込み={at_text}、余裕幅が0になる時刻={end_text}、使用率={used_text}、次回リセット={reset_text}）"
        )
    forecast_text = with_forecast_rate_assumption(usage_forecast.format_forecast_ja(prediction), forecast_kind=prediction.kind)
    return (
        REASON_PREFIX
        + f"（使用率={used_text}、閾値={decision.threshold:g}%、見込み={forecast_text}、次回リセット={reset_text}）"
    )


def _sampled_at(window: Mapping[str, Any]) -> float | None:
    sampled = _number(window.get("usage_observed_at"))
    return sampled if sampled is not None else _number(window.get("observed_at"))


def weekly_history(window: Mapping[str, Any], now: float) -> list[Point]:
    """同じ週次窓の観測（観測時刻、使用率）。読めなければ空。  pyfltr: allow-comment

    観測は起動の判定などで取り直した時だけ増えるため、間が空いても基準を失わないよう窓の開始から読む。
    """
    account = window.get("account")
    resets_at = _number(window.get("resets_at"))
    if not isinstance(account, str) or not account or resets_at is None:
        return []
    try:
        rows = usage_observation.claude_weekly_history(account, observed_since=min(now, resets_at) - WEEK_SECONDS)
    except OSError, ValueError, sqlite3.Error:
        return []
    points = []
    for row in rows:
        row_reset = _number(row.get("resets_at"))
        used = _number(row.get("used_percent"))
        sampled = _sampled_at(row)
        if row_reset is None or used is None or sampled is None or not usage_forecast.same_window(row_reset, resets_at):
            continue
        points.append((sampled, used))
    return points


def recent_forecast(window: Mapping[str, Any], history: list[Point], now: float) -> usage_forecast.ForecastResult:
    """直近の消費速度による見込み。  pyfltr: allow-comment

    `RECENT_SECONDS`以上前の最も新しい観測を基準に速度を求める。
    基準がなければ週の開始からの平均の見込み（`usage_forecast.forecast`）を使う。
    """
    base = usage_forecast.forecast(window, now=now)
    used = _number(window.get("used_percent"))
    sampled = _sampled_at(window)
    resets_at = _number(window.get("resets_at"))
    if base.kind not in {"exhausted", "sufficient"} or used is None or sampled is None or resets_at is None:
        return base
    baselines = [point for point in history if point[0] <= sampled - RECENT_SECONDS]
    if not baselines:
        return base
    then, before = max(baselines)
    rate = max(0.0, (used - before) / (sampled - then))
    if rate <= 0:
        return usage_forecast.Sufficient(percent=round(used))
    limit = sampled + (100.0 - used) / rate
    if limit < resets_at:
        return usage_forecast.LimitTime("exhausted", at=limit)
    return usage_forecast.Sufficient(percent=round(used + rate * (resets_at - sampled)))


def released_at(window: Mapping[str, Any], *, threshold: float, now: float) -> float | None:
    """使用率が今のまま増えないときに保護が解ける時刻。リセットの時刻を観測できなければNone。  pyfltr: allow-comment

    `threshold`は設定の閾値。週が進むほど直近の速度と見込みは下がり閾値は上がるため、停止の判定そのものを時刻で二分探索する。
    """
    resets_at = _number(window.get("resets_at"))
    if resets_at is None or resets_at <= now:
        return None
    history = weekly_history(window, now)
    used = _number(window.get("used_percent"))
    sampled = _sampled_at(window)
    if used is not None and sampled is not None:
        history.append((sampled, used))

    def blocked(at: float) -> bool:
        prediction = recent_forecast({**window, "observed_at": at, "usage_observed_at": at}, history, at)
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
    return window, recent_forecast(window, weekly_history(window, current), current)


def observed(*, now: float | None = None) -> Reading:
    current = time.time() if now is None else now
    return _weekly_reading(*_observed_windows(current), current)


def limit_reached_reset(*, now: float | None = None) -> float | None:
    """週次か5時間の全体の枠の上限到達を観測していれば、到達した枠のうち最も遅いリセット時刻を返す。  pyfltr: allow-comment"""
    current = time.time() if now is None else now
    observation = _observed_windows(current)
    resets = [
        resets_at
        for window in (usage_forecast.claude_weekly_window(*observation), usage_forecast.claude_five_hour_window(*observation))
        if window is not None
        and (resets_at := _number(window.get("resets_at"))) is not None
        and usage_forecast.forecast(window, now=current).kind == "reached"
    ]
    return max(resets, default=None)


def stale(window: Mapping[str, Any] | None, *, now: float | None = None) -> bool:
    if window is None:
        return True
    current = time.time() if now is None else now
    observed_at = _number(window.get("observed_at"))
    if observed_at is None or current - observed_at > STALE_SECONDS:
        return True
    resets_at = _number(window.get("resets_at"))
    return resets_at is not None and resets_at <= current


def status(
    *, enabled: bool, threshold: float, now: float | None = None, include_release_estimate: bool = False
) -> dict[str, Any]:
    if include_release_estimate and now is None:
        now = time.time()
    window, prediction = observed(now=now)
    configured = threshold
    threshold = effective_threshold(configured, window, now=now)
    decision = evaluate(prediction, threshold=threshold, window=window, now=now)
    used_percent = _number(window.get("used_percent")) if window is not None else None
    resets_at = _number(window.get("resets_at")) if window is not None else None
    result: dict[str, Any] = {
        "enabled": enabled,
        "threshold": threshold,
        "configured_threshold": configured,
        "forecast_kind": prediction.kind,
        "forecast": format_forecast(prediction, decision, enabled=enabled),
        "projected_percent": prediction.percent if prediction.kind == "sufficient" else None,
        "used_percent": used_percent,
        "resets_at": resets_at,
        "blocked": enabled and decision.blocked,
    }
    if (
        include_release_estimate
        and enabled
        and decision.blocked
        and now is not None
        and window is not None
        and not stale(window, now=now)
    ):
        result["release_estimate"] = format_release_estimate(released_at(window, threshold=configured, now=now), explain=True)
    return result


_BLOCK_RECORD_FILENAME = "claude-quota-blocks.json"
_BLOCK_RETENTION_SECONDS = 7 * 86400.0
_DEFAULT_BLOCK_SPAN_SECONDS = STALE_SECONDS
BLOCK_CAUSE = "claude: Claude週次枠の保護"


def quota_blocks_path(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return (state_root or state_paths.state_dir()) / _BLOCK_RECORD_FILENAME


def _read_quota_blocks_raw(path: pathlib.Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return []
    if not isinstance(data, list):
        return []
    result: list[dict[str, Any]] = []
    for item in data:
        if (
            isinstance(item, dict)
            and isinstance(item.get("start"), int | float)
            and isinstance(item.get("end"), int | float)
            and isinstance(item.get("cause"), str)
            and item["end"] > item["start"]
        ):
            result.append({"start": float(item["start"]), "end": float(item["end"]), "cause": item["cause"]})
    return result


def record_quota_block(
    now: float,
    released_at: float | None,
    *,
    cause: str = BLOCK_CAUSE,
    state_root: pathlib.Path | None = None,
) -> None:
    """Claude週次枠の保護で担当の起動を拒んだ区間を効率の点検用に記録する。  pyfltr: allow-comment"""
    end = released_at if (released_at is not None and released_at > now) else now + _DEFAULT_BLOCK_SPAN_SECONDS
    path = quota_blocks_path(state_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        file_lock.acquire_lock(lock_file)
        try:
            cutoff = now - _BLOCK_RETENTION_SECONDS
            records = [item for item in _read_quota_blocks_raw(path) if item["end"] > cutoff]
            if records and records[-1]["cause"] == cause and records[-1]["start"] <= now <= records[-1]["end"]:
                if end > records[-1]["end"]:
                    records[-1]["end"] = end
                else:
                    return
            else:
                records.append({"start": float(now), "end": float(end), "cause": cause})
            atomic_write(path, json.dumps(records, ensure_ascii=False))
        finally:
            file_lock.release_lock(lock_file)


def load_quota_blocks(
    since: float,
    until: float,
    *,
    state_root: pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    """指定期間と重なるClaude週次枠の保護による起動拒否区間を返す。  pyfltr: allow-comment"""
    path = quota_blocks_path(state_root)
    result: list[dict[str, Any]] = []
    for item in _read_quota_blocks_raw(path):
        start = max(item["start"], since)
        end = min(item["end"], until)
        if end > start:
            result.append({"start": start, "end": end, "cause": item["cause"]})
    return result
