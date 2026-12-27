"""式ではPlus以下が0%以下になり委譲を全く使えなくなるため、週次枠の半分を残す50%を下限とする。
公式の料金ページ https://learn.chatgpt.com/docs/pricing は倍率を示さないため、二次資料
https://nerdschalk.com/chatgpt-pro-100-vs-200-vs-500-prices-usage-limits/ と
https://vallettasoftware.com/blog/post/chatgpt-pro-max の値を使う。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Mapping
from typing import Any, Literal

from agent_toolkit._common import (
    claude_quota_guard,
    claude_usage_limit,
    display_time,
    quota_recovery,
    usage_forecast,
    usage_observation,
    usage_settings,
)

DECAY_END_FRACTION = 0.9


def effective_threshold(threshold: float, window: Mapping[str, Any] | None, *, now: float | None = None) -> float:
    """週の始めは設定どおりの余裕を残し、経過割合が`DECAY_END_FRACTION`に達すると0にする直線とする。
    リセットまでに枠を使い切りつつ、リセットまで遠いうちに速く使っても余裕を残すためである。
    pyfltr: allow-comment(判断の理由)
    """
    if window is None:
        return threshold
    resets_at = usage_forecast.finite_number(window.get("resets_at"))
    duration = usage_forecast.finite_number(window.get("duration_seconds"))
    if duration is None or duration <= 0:
        duration = claude_quota_guard.WEEK_SECONDS
    if resets_at is None:
        return threshold
    current = time.time() if now is None else now
    elapsed = min(1.0, max(0.0, (current - (resets_at - duration)) / duration))
    scale = max(0.0, (DECAY_END_FRACTION - elapsed) / DECAY_END_FRACTION)
    return round(100.0 - (100.0 - threshold) * scale, 1)


PLAN_MULTIPLIERS: Mapping[str, float] = {"promax": 50.0, "pro": 20.0, "prolite": 10.0}
_RESERVE_BASE_PLAN = "promax"
_RESERVE_PERCENT_OF_BASE = 5.0
FLOOR_THRESHOLD = 50.0
STALE_SECONDS = usage_observation.FRESH_SECONDS
REASON_PREFIX = "Codexの週の利用枠をユーザーのチャット用に残すため、Codexの委譲を止めている"
LIMIT_REASON_PREFIX = "Codexの利用枠が上限に達しているため、Codexの委譲を起動していない"


def parse_margin_percent(value: str) -> float | None:
    if value == "":
        return None
    try:
        return claude_quota_guard.parse_margin_percent(value)
    except ValueError as error:
        raise ValueError("空文字列（プランごとの値）か、0以上100以下の数値（%）で指定する") from error


def threshold(plan: str | None, margin_percent: str = "") -> float:
    margin = parse_margin_percent(margin_percent)
    if margin is not None:
        return 100.0 - margin
    name = (plan or "").strip().lower()
    multiplier = PLAN_MULTIPLIERS.get(name)
    if multiplier is None and "_" in name:
        multiplier = PLAN_MULTIPLIERS.get(name.rsplit("_", 1)[-1])
    if multiplier is None:
        return FLOOR_THRESHOLD
    value = 100.0 - _RESERVE_PERCENT_OF_BASE * (PLAN_MULTIPLIERS[_RESERVE_BASE_PLAN] / multiplier)
    return max(value, FLOOR_THRESHOLD)


@dataclasses.dataclass(frozen=True)
class Reserve:
    plan: str
    used_percent: float
    threshold: float
    resets_at: float | None
    observed_at: float

    @property
    def reached(self) -> bool:
        return self.used_percent >= self.threshold

    def describe(self) -> str:
        reset_text = display_time.format_display_time(self.resets_at, weekday=True)
        return (
            REASON_PREFIX + f"（使用率={self.used_percent:g}%、閾値={self.threshold:g}%、"
            f"プラン={self.plan or '不明'}、次回リセット={reset_text}）"
        )


def _observation() -> tuple[usage_observation.Snapshot, dict[str, Any]] | None:
    try:
        return usage_observation.snapshot(), usage_settings.read_metadata("codex")
    except OSError, ValueError:
        return None


def observed(*, now: float | None = None, margin_percent: str = "") -> Reserve | None:
    current = time.time() if now is None else now
    if (observation := _observation()) is None:
        return None
    snapshot, profile = observation
    window = usage_forecast.codex_weekly_window(snapshot, profile)
    if window is None:
        return None
    used = usage_forecast.finite_number(window.get("used_percent"))
    observed_at = usage_forecast.finite_number(window.get("observed_at"))
    resets_at = usage_forecast.finite_number(window.get("resets_at"))
    if used is None or observed_at is None or (resets_at is not None and resets_at <= current):
        return None
    plan = str(window.get("contract") or profile.get("contract") or "")
    plan = "" if plan.startswith("unknown") else plan
    effective = effective_threshold(threshold(plan, margin_percent), window, now=current)
    return Reserve(plan, used, effective, resets_at, observed_at)


def limit_reached_reset(*, now: float | None = None) -> float | None:
    current = time.time() if now is None else now
    if (observation := _observation()) is None:
        return None
    snapshot, profile = observation
    window = usage_forecast.codex_weekly_window(snapshot, profile)
    if window is None:
        return None
    resets_at = usage_forecast.finite_number(window.get("resets_at"))
    if resets_at is None or resets_at <= current:
        return None
    return resets_at if usage_forecast.forecast(window, now=current).kind == "reached" else None


type LimitType = Literal["seven_day", "five_hour"]


@dataclasses.dataclass(frozen=True)
class Limit:
    window_ids: tuple[str, ...]
    resets_at: float
    observed_at: float
    weekly_only: bool
    limit_type: LimitType | None = None

    def describe(self) -> str:
        reset_text = display_time.format_display_time(self.resets_at, weekday=True)
        return LIMIT_REASON_PREFIX + f"（観測した窓={'、'.join(self.window_ids)}、次回リセット={reset_text}）"


def limit_reached(*, now: float | None = None) -> Limit | None:
    """モデル別などの個別の枠（`scope`が`all`でないもの）は、Codex全体を止める根拠にしない。
    pyfltr: allow-comment(判断の理由)
    """
    current = time.time() if now is None else now
    if (observation := _observation()) is None:
        return None
    snapshot, profile = observation
    weekly = usage_forecast.codex_weekly_window(snapshot, profile)
    weekly_id = None if weekly is None else weekly.get("window_id")
    latest: dict[str, usage_forecast.MatchedWindow] = {}
    for window in usage_forecast.codex_windows(snapshot, profile):
        if window.get("scope", "all") == "all":
            latest.setdefault(str(window.get("window_id") or ""), window)
    reached: list[tuple[str, float, float]] = []
    kinds: set[LimitType | None] = set()
    for window_id, window in latest.items():
        resets_at = usage_forecast.finite_number(window.get("resets_at"))
        observed_at = usage_forecast.finite_number(window.get("observed_at"))
        if resets_at is None or observed_at is None or resets_at <= current:
            continue
        if usage_forecast.forecast(window, now=current).kind == "reached":
            reached.append((window_id, resets_at, observed_at))
            kinds.add(_limit_type(window, weekly=window_id == weekly_id))
    if not reached:
        return None
    return Limit(
        tuple(sorted(window_id for window_id, _, _ in reached)),
        max(resets_at for _, resets_at, _ in reached),
        min(observed_at for _, _, observed_at in reached),
        all(window_id == weekly_id for window_id, _, _ in reached),
        "seven_day" if "seven_day" in kinds else None if None in kinds else "five_hour",
    )


def recovery_observation() -> quota_recovery.Observation:
    """断られた枠を特定できないため、モデル別の枠も含めて見る。 pyfltr: allow-comment(判断の理由)"""
    if (observation := _observation()) is None:
        return quota_recovery.Observation("codex")
    snapshot, profile = observation
    latest: dict[tuple[str, str], usage_forecast.MatchedWindow] = {}
    for window in usage_forecast.codex_windows(snapshot, profile):
        latest.setdefault((str(window.get("window_id") or ""), str(window.get("scope", "all"))), window)
    windows = tuple(
        quota_recovery.window(
            quota_recovery.kind_of(window.get("duration_seconds")),
            window.get("used_percent"),
            window.get("resets_at"),
            window.get("observed_at"),
            quota_recovery.Expiry.DROPPED,
            rejected=window.get("rejected"),
        )
        for window in latest.values()
    )
    read_at = usage_forecast.finite_number(profile.get("observed_at")) or 0.0
    if profile.get("weekly_window"):
        # 5時間枠がなくなると週の枠の位置も変わり、最後の応答にない前の枠が残る。 pyfltr: allow-comment(外部制約)
        windows = tuple(window for window in windows if window.observed_at >= read_at)
    # 通知は枠だけを新しくするため、枠より古い利用の許可は使わない。 pyfltr: allow-comment(外部制約)
    allowed = profile.get("ordinaryUsageAllowed") if all(window.observed_at <= read_at for window in windows) else None
    return quota_recovery.Observation("codex", windows, allowed)


def _limit_type(window: Mapping[str, Any], *, weekly: bool) -> LimitType | None:
    if weekly:
        return "seven_day"
    duration = usage_forecast.finite_number(window.get("duration_seconds"))
    if duration is None:
        duration = usage_forecast.window_duration_seconds(window.get("window_id"))
    return "five_hour" if duration == claude_usage_limit.FIVE_HOUR_SECONDS else None


def stale(reserve: Reserve | Limit | None, *, now: float | None = None) -> bool:
    current = time.time() if now is None else now
    return reserve is None or current - reserve.observed_at > STALE_SECONDS
