from __future__ import annotations

import dataclasses
import json
import math
import pathlib
import sqlite3
import time
from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._common import display_time, file_lock, state_paths, usage_forecast, usage_observation, usage_settings
from agent_toolkit._common.atomic_file import atomic_write

# 週次枠の保護で止めたときの除外理由の書き出し。使用量の記録が利用枠による除外を見分けるのに使う。 pyfltr: allow-comment
REASON_PREFIX = "Claudeの週の利用枠の保護により新規Claudeサブスク委譲を抑制した"

STALE_SECONDS = usage_observation.FRESH_SECONDS
RECENT_SECONDS = 3 * 3600.0
"""直近の消費速度を測る最短の区間。  pyfltr: allow-comment

週の開始からの平均は、週の前半の多い消費を長く引きずり、消費が止まった後も停止を続けるため、停止の判定はこの区間の速度で行う。
"""
type Reading = tuple[usage_forecast.MatchedWindow | None, usage_forecast.ForecastResult]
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


WEEK_SECONDS = 7 * 86400.0


@dataclasses.dataclass(frozen=True)
class GuardDecision:
    blocked: bool
    reason: Literal["reached", "pace"] | None
    used_percent: float | None
    exhausted_at: float | None
    resets_at: float | None


def evaluate(prediction: usage_forecast.ForecastResult, *, window: Mapping[str, Any] | None) -> GuardDecision:
    """週次枠の上限到達と、次回リセットより前に尽きる見込みを判定する。  pyfltr: allow-comment

    サブスクリプションの週次枠は取り置かず、閾値も週の経過による解除も持たない。
    尽きる見込みで止めるかは、続ける手段と起動の種類を見る呼び出し側（`configured_model.claude_quota_block`）が決める。
    """
    used = _number(window.get("used_percent")) if window is not None else None
    reset = _number(window.get("resets_at")) if window is not None else None
    exhausted_at = prediction.at if prediction.kind == "exhausted" else None
    if prediction.kind == "reached":
        return GuardDecision(True, "reached", used, exhausted_at, reset)
    if reset is not None and exhausted_at is not None and exhausted_at < reset:
        return GuardDecision(True, "pace", used, exhausted_at, reset)
    return GuardDecision(False, None, used, exhausted_at, reset)


def format_forecast(prediction: usage_forecast.ForecastResult, decision: GuardDecision, *, enabled: bool = True) -> str:
    base = usage_forecast.format_forecast_ja(prediction)
    if enabled and decision.reason == "pace" and decision.exhausted_at is not None:
        at_text = display_time.format_display_time(decision.exhausted_at, weekday=True)
        return f"次回リセットより前に上限に達する見込み（{at_text}）"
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
    forecast_text = with_forecast_rate_assumption(usage_forecast.format_forecast_ja(prediction), forecast_kind=prediction.kind)
    return REASON_PREFIX + f"（使用率={used_text}、見込み={forecast_text}、次回リセット={reset_text}）"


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


def released_at(window: Mapping[str, Any], *, now: float) -> float | None:
    """使用率が今のまま増えないときに、尽きる見込みが次回リセットより後へ移る時刻。  pyfltr: allow-comment

    リセットの時刻を観測できなければNone。

    時間が進むほど直近の消費速度による見込みは遅れるため、判定そのものを時刻で二分探索する。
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
        return evaluate(prediction, window=window).blocked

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


def has_five_hour_window(*, now: float | None = None) -> bool:
    """観測したClaudeの契約に5時間の全体の枠があるか。  pyfltr: allow-comment

    5時間の枠が消費の速さを抑える契約では、週次のペース保護で新しい作業を止めず、週次枠を先に使い切る。
    """
    current = time.time() if now is None else now
    return usage_forecast.claude_five_hour_window(*_observed_windows(current)) is not None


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


class GuardStatus(TypedDict):
    enabled: bool
    forecast_kind: Literal["reached", "exhausted", "sufficient", "early", "expired", "missing", "zero"]
    forecast: str
    projected_percent: int | None
    used_percent: float | None
    resets_at: float | None
    blocked: bool
    release_estimate: NotRequired[str]


class QuotaBlock(TypedDict):
    start: float
    end: float
    cause: str


def status(*, enabled: bool, now: float | None = None, include_release_estimate: bool = False) -> GuardStatus:
    if include_release_estimate and now is None:
        now = time.time()
    window, prediction = observed(now=now)
    decision = evaluate(prediction, window=window)
    used_percent = _number(window.get("used_percent")) if window is not None else None
    resets_at = _number(window.get("resets_at")) if window is not None else None
    result: GuardStatus = {
        "enabled": enabled,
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
        result["release_estimate"] = format_release_estimate(released_at(window, now=now), explain=True)
    return result


_BLOCK_RECORD_FILENAME = "claude-quota-blocks.json"
_BLOCK_RETENTION_SECONDS = 7 * 86400.0
_DEFAULT_BLOCK_SPAN_SECONDS = STALE_SECONDS
BLOCK_CAUSE = "claude: Claude週次枠の保護"


def quota_blocks_path(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return (state_root or state_paths.state_dir()) / _BLOCK_RECORD_FILENAME


def _read_quota_blocks_raw(path: pathlib.Path) -> list[QuotaBlock]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return []
    if not isinstance(data, list):
        return []
    result: list[QuotaBlock] = []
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
) -> list[QuotaBlock]:
    """指定期間と重なるClaude週次枠の保護による起動拒否区間を返す。  pyfltr: allow-comment"""
    path = quota_blocks_path(state_root)
    result: list[QuotaBlock] = []
    for item in _read_quota_blocks_raw(path):
        start = max(item["start"], since)
        end = min(item["end"], until)
        if end > start:
            result.append({"start": start, "end": end, "cause": item["cause"]})
    return result
