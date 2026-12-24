from __future__ import annotations

import dataclasses
import math
import pathlib
import time
from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._common import display_time, stop_reasons, usage_forecast, usage_observation, usage_settings

# 週次枠の保護で止めたときの除外理由の書き出し。使用量の記録が利用枠による除外を見分けるのに使う。 pyfltr: allow-comment
REASON_PREFIX = "Claudeの週の利用枠の保護により新規Claudeサブスク委譲を抑制した"

STALE_SECONDS = usage_observation.FRESH_SECONDS
BLOCK_CAUSE = "claude: Claude週次枠の保護"
type Reading = tuple[usage_forecast.MatchedWindow | None, usage_forecast.ForecastResult]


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
    """週次枠の上限到達と、尽きる見込み（使用率が前回のリセットからの経過の割合を超えている）を判定する。  pyfltr: allow-comment

    見込みは前回のリセットからの平均の消費速度（`usage_forecast.forecast`）で求める。
    次回リセットより前に尽きる見込みは、使用率が経過の割合を超えていることと同じである。
    尽きる見込みで止めるかは`blocks_new_work`が決める。
    """
    used = usage_forecast.finite_number(window.get("used_percent")) if window is not None else None
    reset = usage_forecast.finite_number(window.get("resets_at")) if window is not None else None
    exhausted_at = prediction.at if prediction.kind == "exhausted" else None
    if prediction.kind == "reached":
        return GuardDecision(True, "reached", used, exhausted_at, reset)
    if reset is not None and exhausted_at is not None and exhausted_at < reset:
        return GuardDecision(True, "pace", used, exhausted_at, reset)
    return GuardDecision(False, None, used, exhausted_at, reset)


def blocks_new_work(decision: GuardDecision, *, payg_available: bool) -> bool:
    """process-loopの新しい作業のClaudeでの起動を止めるか。表示と起動の判定で共有する。  pyfltr: allow-comment

    上限到達ではいつも止める。尽きる見込みでは、Claudeの従量課金の接続（週予算の残りがあるもの）がない時だけ止める。
    従量課金の週予算がある環境では、サブスクリプションの週次枠を先に使い切り、ペースの配分は週予算で行うためである。
    """
    if decision.reason == "reached":
        return True
    return decision.reason == "pace" and not payg_available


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


def released_at(window: Mapping[str, Any], *, now: float) -> float | None:
    """使用率が今のまま増えないときに、経過の割合が使用率に並んで尽きる見込みが消える時刻。  pyfltr: allow-comment

    リセットの時刻か使用率を観測できなければNone。
    """
    resets_at = usage_forecast.finite_number(window.get("resets_at"))
    used = usage_forecast.finite_number(window.get("used_percent"))
    if resets_at is None or resets_at <= now or used is None:
        return None
    duration = usage_forecast.finite_number(window.get("duration_seconds"))
    if duration is None or duration <= 0:
        fallback = usage_forecast.window_duration_seconds(window.get("window_id"))
        duration = WEEK_SECONDS if fallback is None else float(fallback)
    return max(now, min(resets_at, resets_at - duration + duration * min(used, 100.0) / 100.0))


def _observed_windows() -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    try:
        profile = usage_settings.read_metadata("claude")
        account = profile.get("account")
        snapshot = (
            {"windows": usage_observation.latest_windows("claude", account)}
            if isinstance(account, str) and account
            else usage_observation.snapshot()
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
    return _weekly_reading(*_observed_windows(), current)


def limit_reached_reset(*, now: float | None = None) -> float | None:
    """週次か5時間の全体の枠の上限到達を観測していれば、到達した枠のうち最も遅いリセット時刻を返す。  pyfltr: allow-comment"""
    current = time.time() if now is None else now
    observation = _observed_windows()
    resets = [
        resets_at
        for window in (usage_forecast.claude_weekly_window(*observation), usage_forecast.claude_five_hour_window(*observation))
        if window is not None
        and (resets_at := usage_forecast.finite_number(window.get("resets_at"))) is not None
        and usage_forecast.forecast(window, now=current).kind == "reached"
    ]
    return max(resets, default=None)


def stale(window: Mapping[str, Any] | None, *, now: float | None = None) -> bool:
    if window is None:
        return True
    current = time.time() if now is None else now
    observed_at = usage_forecast.finite_number(window.get("observed_at"))
    if observed_at is None or current - observed_at > STALE_SECONDS:
        return True
    resets_at = usage_forecast.finite_number(window.get("resets_at"))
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


def status(*, enabled: bool, blocked: bool, now: float | None = None, include_release_estimate: bool = False) -> GuardStatus:
    """週次枠の見込みを返す。  pyfltr: allow-comment

    `blocked`は起動の判定（`launch_admission.claude_new_work_block`）の結果を渡す。
    """
    if include_release_estimate and now is None:
        now = time.time()
    window, prediction = observed(now=now)
    decision = evaluate(prediction, window=window)
    used_percent = usage_forecast.finite_number(window.get("used_percent")) if window is not None else None
    resets_at = usage_forecast.finite_number(window.get("resets_at")) if window is not None else None
    result: GuardStatus = {
        "enabled": enabled,
        "forecast_kind": prediction.kind,
        "forecast": format_forecast(prediction, decision, enabled=enabled),
        "projected_percent": prediction.percent if prediction.kind == "sufficient" else None,
        "used_percent": used_percent,
        "resets_at": resets_at,
        "blocked": enabled and blocked,
    }
    if include_release_estimate and result["blocked"] and now is not None and window is not None and not stale(window, now=now):
        result["release_estimate"] = format_release_estimate(released_at(window, now=now), explain=True)
    return result


def record_quota_block(now: float, released_at: float | None, *, state_root: pathlib.Path | None = None) -> None:
    """週次枠の保護で担当の起動を拒んだ期間を、効率の点検用に残す。  pyfltr: allow-comment"""
    end = released_at if released_at is not None and released_at > now else now + STALE_SECONDS
    stop_reasons.record_guard_block(now, end, BLOCK_CAUSE, state_root=state_root)
