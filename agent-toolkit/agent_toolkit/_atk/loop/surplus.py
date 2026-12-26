from __future__ import annotations

import collections
import dataclasses
import math
import pathlib
import sqlite3
import time
from collections.abc import Collection, Iterable

from agent_toolkit._atk import (
    antigravity_usage,
    codex_global_resets,
    config_usage_view,
    launch_admission_port,
    launch_refresh,
)
from agent_toolkit._common import (
    agents_db,
    antigravity_cli,
    connection_limit,
    display_time,
    runtime_environment,
    usage_consumption,
    usage_forecast,
    usage_observation,
)
from agent_toolkit._common.next_action import exception_guidance
from agent_toolkit._plan import selection as plan_selection

NAMES = {"claude": "Claude", "codex": "Codex", "agy": "agy"}
TARGET = 4
"""circeの2026-12-26 09:01〜12:04は、通常の担当と調査1本前後で週の枠を毎時約0.6ポイント使い、見込みが89%から86%へ下がった。
余りを残さず使うには毎時約1.3ポイントが要り、2本では足りない。使いすぎる前に見込みが上がり、知らせが止まる。
pyfltr: allow-comment(判断の理由)
"""
LIMIT_PERCENT = 95
"""100%以上の見込みではペース保護が通常のWIのClaudeでの起動も断るため、動作中の仕事が使う分を残す。
pyfltr: allow-comment(判断の理由)
"""
UNREADABLE = (OSError, ValueError, RuntimeError, sqlite3.Error)
_STAGE = "execute"
_STALE_SECONDS = 1800.0
_RATE_DAYS = 7
_RATE_MIN_HOURS = 1.0


@dataclasses.dataclass(frozen=True)
class Surplus:
    engine: str
    percent: int
    resets_at: float
    running: int
    needed: int = TARGET
    global_reset: float | None = None

    @property
    def short(self) -> bool:
        return self.running < self.needed

    @property
    def description(self) -> str:
        if self.global_reset is not None:
            return (
                f"{NAMES[self.engine]}の週の枠は残り{100 - self.percent}%。外部の予測では、"
                f"{display_time.format_display_time(self.resets_at)}までに全体リセットかリセット権の配布がある確率は{self.global_reset:.0%}。"
                f"配布だけでは枠は戻らないため、この値は枠が戻る確率の上限。この枠だけで動く担当は{self.running}人（要るのは{self.needed}人）"
            )
        return (
            f"{NAMES[self.engine]}の週の枠は、{display_time.format_display_time(self.resets_at)}のリセット時点で"
            f"約{self.percent}%の見込み。この枠だけで動く担当は{self.running}人"
        )

    @property
    def line(self) -> str:
        action = (
            f"{self.needed}人以上になるまで、範囲の重ならない改善の仕事をこのターンで始める"
            if self.short
            else "残りが減らないなら、範囲の重ならない改善の仕事を足す"
            if self.global_reset is not None
            else "見込みが下がり続けるなら、範囲の重ならない改善の仕事を足す"
        )
        return f"- {self.description}。{action}（`--subscription-only {self.engine}`）"


def unreadable(error: BaseException) -> str:
    return f"余る見込みの枠: 確かめられない（{exception_guidance(error)}）"


def status_lines(supervisor_id: str) -> list[str]:
    try:
        found = find(supervisor_id)
    except UNREADABLE as error:
        return [unreadable(error)]
    return (
        ["余る見込みの枠と、その枠だけで動く改善の仕事:", *(f"  {item.description}" for item in found)]
        if found
        else ["余る見込みの枠: なし"]
    )


def _windows(now: float, engines: Collection[str]) -> list[usage_observation.DisplayWindow]:
    observed = usage_observation.snapshot(include_history=True)
    agy = [window["observed_at"] for window in observed["windows"] if window["engine"] == "agy"]
    # agyの枠は、ほかの製品と違って会話の応答に載らず、使わない間は観測が古いまま残る。 pyfltr: allow-comment(外部制約)
    if (
        "agy" in engines
        and agy
        and max(agy) < now - _STALE_SECONDS
        and launch_refresh.refresh_for_launch("agy", antigravity_usage.refresh_antigravity)
    ):
        observed = usage_observation.snapshot(include_history=True)
    shown = config_usage_view.display_windows(config_usage_view.profile_windows(observed), observed.get("history"))
    return [
        window
        for window in shown
        if window["scope"] == "all" and (window["duration_seconds"] or 0) >= usage_forecast.WEEK_SECONDS
    ]


def _forecast(windows: Iterable[usage_observation.DisplayWindow], now: float) -> tuple[int, float] | None:
    found: list[tuple[int, float]] = []
    for window in windows:
        result = usage_forecast.forecast(window, now)
        percent = result.percent if result.kind == "sufficient" else 0 if result.kind == "zero" else None
        if percent is None or percent >= LIMIT_PERCENT or window["resets_at"] is None:
            return None
        found.append((percent, window["resets_at"]))
    return max(found, default=None)


def _startable_models(engine: str) -> set[str]:
    caller = runtime_environment.current()
    environment = {key: value for key, value in runtime_environment.environment().items() if key != connection_limit.ENV}
    limited = connection_limit.subscription_only(engine, environment)
    with runtime_environment.bind(
        runtime_environment.CallerContext(limited, pathlib.Path.cwd())
        if caller is None
        else dataclasses.replace(caller, environment=limited)
    ):
        found = launch_admission_port.admissions().evaluate(_STAGE)
    return {item.candidate[1] for item in found if item.blocked is None}


def subscription_only_working(launcher: str) -> collections.Counter[str]:
    limits = (
        connection_limit.read({connection_limit.ENV: value})
        for value in agents_db.working_environment(launcher, connection_limit.ENV)
    )
    return collections.Counter(limit.engine for limit in limits if limit is not None and limit.kind == "subscription")


def _before_global_reset(
    windows: list[usage_observation.DisplayWindow], supervisor_id: str, now: float, running: int
) -> Surplus | None:
    """期間の平均の速さで求める見込みは使わない。始めに多く使った枠は、その後に使っていなくても、使い切る見込みになる。
    pyfltr: allow-comment(判断の理由)
    """
    used = [window["used_percent"] for window in windows if window["used_percent"] is not None and not window["rejected"]]
    if not windows or len(used) < len(windows) or max(used) >= LIMIT_PERCENT:
        return None
    if (reset := codex_global_resets.imminent(now)) is None:
        return None
    if any(window["resets_at"] is None or not reset.by < window["resets_at"] for window in windows):
        return None
    remaining = 100 - max(used)
    rate = _percent_per_agent_hour("codex", windows, supervisor_id, now)
    # 予測は時刻を示さず、期限は予測のたびに先へ延びる。残りに合わせて人数を減らし続けると使い切れない。
    # pyfltr: allow-comment(判断の理由)
    needed = TARGET if rate is None else max(TARGET, math.ceil(remaining / ((reset.by - now) / 3600) / rate))
    return Surplus(
        "codex",
        math.floor(max(used)),
        reset.by,
        running,
        min(needed, plan_selection.host_lane_cap()),
        reset.probability,
    )


def _percent_per_agent_hour(
    engine: str, windows: list[usage_observation.DisplayWindow], supervisor_id: str, now: float
) -> float | None:
    since = now - _RATE_DAYS * usage_forecast.DAY_SECONDS
    subscription = connection_limit.ConnectionLimit(engine, "subscription").to_environment()
    spans = [
        (max(start, since), end)
        for start, end in agents_db.working_spans(supervisor_id, connection_limit.ENV, subscription, now)
        if end > since
    ]
    hours = sum(end - start for start, end in spans) / 3600
    if hours < _RATE_MIN_HOURS:
        return None
    history = usage_observation.recent_history(engine, since)
    percent = 0.0
    for window in windows:
        rows = sorted(
            (
                usage_consumption.Observation(row["observed_at"], row["window_id"], row["resets_at"], row["used_percent"])
                for row in history
                if row["used_percent"] is not None
                and (row["account"], row["window_id"], row["scope"])
                == (window["account"], window["window_id"], window["scope"])
            ),
            key=lambda row: row.observed_at,
        )
        percent = max(
            percent,
            sum(
                increase.percent
                for increase in usage_consumption.increases(rows)
                if any(start <= increase.observed_at <= end for start, end in spans)
            ),
        )
    return percent / hours or None


def find(supervisor_id: str, now: float | None = None, *, idle: bool = True) -> list[Surplus]:
    """リセット直後や観測のない枠は、余るかを判断できないため数えない。
    `idle`が偽なら、割り当てる通常のWIが残っていても使う、全体リセットの近い枠だけを探す。 pyfltr: allow-comment(判断の理由)
    """
    current = time.time() if now is None else now
    engines = tuple(NAMES) if idle else ("codex",)
    windows = _windows(current, engines)
    running = subscription_only_working(supervisor_id)
    found = []
    for engine in engines:
        own = [window for window in windows if window["engine"] == engine]
        if engine == "agy":
            own = [window for window in own if window["account"] == antigravity_cli.USAGE_ACCOUNT]
        before_reset = _before_global_reset(own, supervisor_id, current, running[engine]) if engine == "codex" else None
        if before_reset is None and (not idle or (engine != "agy" and _forecast(own, current) is None)):
            continue
        if not own or not (models := _startable_models(engine)):
            continue
        if before_reset is not None:
            found.append(before_reset)
            continue
        if engine == "agy":
            # agyの枠はモデルの組ごとに分かれ、片方が尽きてももう片方は使える。 pyfltr: allow-comment(外部制約)
            groups = [window for window in own if any(antigravity_cli.in_group(model, window) for model in models)]
            forecasts = [value for window in groups if (value := _forecast([window], current)) is not None]
            forecast = min(forecasts, default=None)
        else:
            forecast = _forecast(own, current)
        if forecast is not None:
            found.append(Surplus(engine, *forecast, running[engine]))
    return found
