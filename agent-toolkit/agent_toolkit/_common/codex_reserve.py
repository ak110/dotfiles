"""Codexの週次枠をユーザーのチャット用に残すため、委譲を止める使用率の閾値を契約プランから決める。

ユーザーの分としてpromaxの週次枠の5%に相当する量を残し、閾値（%）を「100 − 5 ×（promaxの倍率 ÷ そのプランの倍率）」とする。
式ではPlus以下が0%以下になり委譲を全く使えなくなるため、週次枠の半分を残す50%を下限とする。
Plusを1とした倍率は2026-12-01に取得した。公式の料金ページ https://learn.chatgpt.com/docs/pricing は倍率を示さないため、
二次資料 https://nerdschalk.com/chatgpt-pro-100-vs-200-vs-500-prices-usage-limits/ と
https://vallettasoftware.com/blog/post/chatgpt-pro-max の値を使う。
2026-10-29以降、Pro 100が10倍、Pro 200が20倍、Pro 500が50倍である。
`planType`の値はCodex 0.172.0の`PlanType`（go・pro・prolite・promaxなど）で確かめた。
観測は起動・継続の前に古ければ取り直す。turn中の通知で更新されるため、使用中は通常新しい。 pyfltr: allow-comment
余裕幅（`codex_worker_quota_margin_percent`）を数値で指定すると、閾値を「100 − 余裕幅」で上書きする。
空文字列はプランごとの値を使う。
どちらの閾値も、週の経過に合わせて余裕幅を減らす（`claude_quota_guard.effective_threshold`）。
"""

from __future__ import annotations

import dataclasses
import math
import time
from collections.abc import Mapping
from typing import Any

from agent_toolkit._common import claude_quota_guard, display_time, usage_forecast, usage_observation, usage_settings

PLAN_MULTIPLIERS: Mapping[str, float] = {"promax": 50.0, "pro": 20.0, "prolite": 10.0}
_RESERVE_BASE_PLAN = "promax"
_RESERVE_PERCENT_OF_BASE = 5.0
FLOOR_THRESHOLD = 50.0
STALE_SECONDS = 300.0
# 取り置きで止めた時の除外理由の書き出し。使用量の記録が利用枠による除外を見分けるのに使う。 pyfltr: allow-comment
REASON_PREFIX = "Codexの週次枠をユーザーのチャット用に残すため、Codexの委譲を止めている"


def parse_margin_percent(value: str) -> float | None:
    if value == "":
        return None
    try:
        return claude_quota_guard.parse_margin_percent(value)
    except ValueError as error:
        raise ValueError("空文字列（プランごとの値）か、0以上100未満の数値（%）で指定する") from error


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


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def observed(*, now: float | None = None, margin_percent: str = "") -> Reserve | None:
    current = time.time() if now is None else now
    try:
        snapshot = usage_observation.snapshot(now=current, include_history=False)
        profile = usage_settings.read_metadata("codex")
    except OSError, ValueError:
        return None
    window = usage_forecast.codex_weekly_window(snapshot, profile)
    if window is None:
        return None
    used = _number(window.get("used_percent"))
    observed_at = _number(window.get("observed_at"))
    resets_at = _number(window.get("resets_at"))
    if used is None or observed_at is None or (resets_at is not None and resets_at <= current):
        return None
    plan = str(window.get("contract") or profile.get("contract") or "")
    plan = "" if plan.startswith("unknown") else plan
    effective = claude_quota_guard.effective_threshold(threshold(plan, margin_percent), window, now=current)
    return Reserve(plan, used, effective, resets_at, observed_at)


def limit_reached_reset(*, now: float | None = None) -> float | None:
    """週次枠の上限到達（取り置きの閾値ではない）を観測していれば次回のリセット時刻を返す。  pyfltr: allow-comment"""
    current = time.time() if now is None else now
    try:
        snapshot = usage_observation.snapshot(now=current, include_history=False)
        profile = usage_settings.read_metadata("codex")
    except OSError, ValueError:
        return None
    window = usage_forecast.codex_weekly_window(snapshot, profile)
    if window is None:
        return None
    resets_at = _number(window.get("resets_at"))
    if resets_at is None or resets_at <= current:
        return None
    return resets_at if usage_forecast.forecast(window, now=current).kind == "reached" else None


def stale(reserve: Reserve | None, *, now: float | None = None) -> bool:
    current = time.time() if now is None else now
    return reserve is None or current - reserve.observed_at > STALE_SECONDS
