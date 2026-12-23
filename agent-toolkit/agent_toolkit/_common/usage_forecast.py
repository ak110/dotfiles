from __future__ import annotations

import dataclasses
import datetime
import math
import time
from collections.abc import Mapping
from typing import Any, Literal, Required, TypedDict, assert_never

from agent_toolkit._common import claude_usage_limit, display_time, usage_observation

DAY_SECONDS = 86400
WEEK_SECONDS = 7 * DAY_SECONDS
SAME_WINDOW_SECONDS = usage_observation.SAME_WINDOW_SECONDS
JST = datetime.timezone(datetime.timedelta(hours=9))


@dataclasses.dataclass(frozen=True)
class LimitTime:
    kind: Literal["reached", "exhausted"]
    at: float


@dataclasses.dataclass(frozen=True)
class Sufficient:
    percent: int
    kind: Literal["sufficient"] = "sufficient"


@dataclasses.dataclass(frozen=True)
class NoProjection:
    kind: Literal["early", "expired", "missing", "zero"]


type ForecastResult = LimitTime | Sufficient | NoProjection


def finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


_CLAUDE_KIND_SECONDS = {
    "session": claude_usage_limit.FIVE_HOUR_SECONDS,
    "weekly_all": WEEK_SECONDS,
    "weekly_scoped": WEEK_SECONDS,
}


def known_window_duration_seconds(window_id: Any) -> int | None:
    """既知の窓の種類だけから窓の期間（秒）を返す。知らない種類ならNoneを返す。  pyfltr: allow-comment

    表示は、知らない種類の窓を名前の部分一致で既知の期間と見なさず「期間不明」として出すため、これを使う。
    Claudeの識別子は`REPORT_WINDOWS`で種類へ正規化してから引く（`seven_day`は週次、`five_hour`は`session`）。
    """
    kind = str(window_id or "")
    kind = claude_usage_limit.REPORT_WINDOWS.get(kind, (kind,))[0]
    return _CLAUDE_KIND_SECONDS.get(kind)


def window_duration_seconds(window_id: Any) -> int | None:
    """窓の識別子から窓の期間（秒）を返す。分からなければNoneを返す。  pyfltr: allow-comment

    観測の`duration_seconds`が欠けるか`null`のときに、選択・見込みが同じ期間を補うための対応である。
    既知の種類になければ、識別子の`weekly`・`five_hour`の部分一致で補う。
    """
    known = known_window_duration_seconds(window_id)
    if known is not None:
        return known
    kind = str(window_id or "")
    if "weekly" in kind:
        return WEEK_SECONDS
    if "five_hour" in kind:
        return claude_usage_limit.FIVE_HOUR_SECONDS
    return None


class MatchedWindow(TypedDict, total=False):
    engine: Required[str]
    window_id: str | None
    account: str
    contract: str
    scope: str
    observed_at: float | None
    usage_observed_at: float | None
    resets_at: float | None
    used_percent: float | None
    duration_seconds: float | None
    rejected: bool


def _with_duration(window: MatchedWindow, seconds: int | None) -> MatchedWindow:
    duration = finite_number(window.get("duration_seconds"))
    if (duration is None or duration <= 0) and seconds is not None:
        window["duration_seconds"] = seconds
    return window


def forecast(window: Mapping[str, Any], now: float | None = None) -> ForecastResult:
    """窓の開始からの平均の速度で見込みを返す。画面の`usage_display.js`の`forecast`と同じ値から同じ結果を出す。

    期間の分からない窓は、選ぶ側が`duration_seconds`を補う。  pyfltr: allow-comment
    """
    current = time.time() if now is None else now
    reset = finite_number(window.get("resets_at"))
    percent = finite_number(window.get("used_percent"))
    if reset is not None and reset <= current:
        return NoProjection("expired")
    if window.get("rejected") or (percent is not None and percent >= 100):
        return LimitTime("reached", at=current)
    duration = finite_number(window.get("duration_seconds"))
    if percent is None or reset is None or duration is None or duration <= 0:
        return NoProjection("missing")
    if percent == 0:
        return NoProjection("zero")
    start = reset - duration
    sample = finite_number(window.get("usage_observed_at"))
    if sample is None:
        sample = finite_number(window.get("observed_at"))
    if sample is None:
        return NoProjection("missing")
    elapsed = sample - start
    if not math.isfinite(elapsed) or elapsed < duration * 0.01 or elapsed > duration:
        return NoProjection("early")
    at = start + elapsed * 100.0 / percent
    if at < reset:
        return LimitTime("exhausted", at=at)
    return Sufficient(percent=math.floor(percent * duration / elapsed + 0.5))


def format_forecast_ja(result: ForecastResult) -> str:
    if result.kind == "reached":
        return "上限に到達"
    if result.kind == "exhausted":
        return f"上限に達する見込み（{display_time.format_display_time(result.at, weekday=True)}）"
    if result.kind == "sufficient":
        return f"リセットまでもつ見込み（リセット時点で約{result.percent}%）"
    if result.kind == "zero":
        return "使用率0%"
    if result.kind == "early":
        return "経過が短いため見込み不明"
    if result.kind == "expired":
        return "リセット済み"
    if result.kind == "missing":
        return "見込み不明"
    assert_never(result.kind)


def _matching_windows(
    observed: Mapping[str, Any],
    profile: Mapping[str, Any],
    engine: str,
) -> list[MatchedWindow]:
    account = profile.get("account")
    contract = profile.get("contract", "")
    matched: list[MatchedWindow] = []
    for raw in observed.get("windows", ()):
        if not isinstance(raw, Mapping) or raw.get("engine") != engine:
            continue
        if account and raw.get("account") != account:
            continue
        if contract and not str(contract).startswith("unknown") and raw.get("contract") != contract:
            continue
        matched.append({**raw, "engine": raw["engine"]})
    matched.sort(key=lambda item: finite_number(item.get("observed_at")) or 0.0, reverse=True)
    return matched


def _claude_kind(window: MatchedWindow) -> dict[str, Any]:
    kind = window.get("window_id")
    return {**window, "window_id": claude_usage_limit.REPORT_WINDOWS.get(kind, (kind,))[0]}


def _carried(window: MatchedWindow, matched: list[MatchedWindow]) -> MatchedWindow:
    filled = usage_observation.carry_claude_usage(
        _claude_kind(window), [_claude_kind(item) for item in matched if item is not window]
    )
    return {**filled, "engine": window["engine"], "window_id": window.get("window_id")}


def claude_weekly_window(
    observed: Mapping[str, Any],
    profile: Mapping[str, Any],
) -> MatchedWindow | None:
    matched = _matching_windows(observed, profile, "claude")
    for window in matched:
        kind = window.get("window_id")
        if kind in {"weekly_all", "seven_day"}:
            return _carried(_with_duration(window, window_duration_seconds(kind)), matched)
    return None


def claude_five_hour_window(
    observed: Mapping[str, Any],
    profile: Mapping[str, Any],
) -> MatchedWindow | None:
    matched = _matching_windows(observed, profile, "claude")
    window = next(
        (
            window
            for window in matched
            if window.get("window_id") in claude_usage_limit.FIVE_HOUR_WINDOW_IDS and window.get("scope") == "all"
        ),
        None,
    )
    if window is None:
        return None
    return _carried(_with_duration(window, window_duration_seconds(window.get("window_id"))), matched)


def codex_windows(observed: Mapping[str, Any], profile: Mapping[str, Any]) -> list[MatchedWindow]:
    """今のアカウントのCodexの窓を、観測の新しい順に返す。  pyfltr: allow-comment"""
    return _matching_windows(observed, profile, "codex")


def same_window(first: float, second: float) -> bool:
    """2つの解除予定（resetsAt）が同じ窓を指すかを返す。  pyfltr: allow-comment

    同じ窓でも観測ごとに解除予定が1秒ほど揺れる（Codexの窓で観測）。
    窓が切り替わると解除予定は前の窓が続いた時間だけずれ、10分以内に切り替わることは無いため、10分の差までを同じ窓とみなす。
    """
    return abs(first - second) <= SAME_WINDOW_SECONDS


def reset_mark(resets_at: float) -> int:
    """解除予定を`same_window`の幅で丸めた値。並べて比べられない、版やダイジェストの材料に使う。  pyfltr: allow-comment

    丸めの境目をまたぐ揺れだけは別の値になる。窓の切り替わりは幅より大きくずれるため、必ず別の値になる。
    """
    return round(resets_at / SAME_WINDOW_SECONDS)


def window_mark(resets_at: float | None, used_percent: float | None, *, rejected: bool | None) -> int | str | None:
    """窓の切り替わりだけで変わる値。  pyfltr: allow-comment

    未使用の窓の解除予定は「観測時刻＋窓の長さ」で、切り替わらなくても観測のたびに先へ動くため、解除予定を使わない。
    使い始めと、使用中の窓から未使用の窓への切り替わりでは変わる。
    """
    if resets_at is None:
        return None
    return "unused" if used_percent == 0 and not rejected else reset_mark(resets_at)


def codex_weekly_window(
    observed: Mapping[str, Any],
    profile: Mapping[str, Any],
) -> MatchedWindow | None:
    for window in _matching_windows(observed, profile, "codex"):
        duration = finite_number(window.get("duration_seconds"))
        kind = str(window.get("window_id") or "")
        if duration == WEEK_SECONDS or "secondary" in kind or "weekly" in kind:
            return _with_duration(window, WEEK_SECONDS)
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
    reset = finite_number(window.get("resets_at"))
    if reset is not None and reset <= current:
        return False
    if window.get("rejected"):
        return True
    percent = finite_number(window.get("used_percent"))
    return percent is not None and percent >= threshold
