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
STALE_SECONDS = 1800.0
_RECENT_WINDOW_SECONDS = 1800.0
"""1時間幅では集中した消費の直後（約30分後）も高消費が混ざり「なし」が続くため、30分幅で直近の減速を捉える。
pyfltr: allow-comment(判断の理由)
"""
_MIN_RECENT_SPAN_SECONDS = 900.0
_MAX_RECENT_SPAN_SECONDS = 6 * 3600.0
_RECENT_ONLY_SECONDS = 86400.0
"""調査の合間は消費が止まるため、直近の速さだけで決めると、週の前半に執筆分まで使い切る。
5時間枠の8割までに抑えて週の枠を使い切るには約25時間かかるため、更新までこの時間を切ってからは直近の速さだけで決める。
pyfltr: allow-comment(判断の理由)
"""
_GEMINI_SHORT_LIMIT_PERCENT = 80
"""Geminiの5時間枠は日本語の執筆分として2割を残し、80%以上なら余りの調査を増やさない。
pyfltr: allow-comment(判断の理由)
"""
_RECOVERY_DROP_PERCENT = 3.0


@dataclasses.dataclass(frozen=True)
class Surplus:
    engine: str
    percent: int
    resets_at: float
    running: int
    needed: int = TARGET
    recent: bool = False
    notify: bool = True

    @property
    def short(self) -> bool:
        return self.running < self.needed

    @property
    def description(self) -> str:
        if self.engine == "codex":
            return (
                f"Codexの週の枠は残り{100 - self.percent}%。この枠だけで動く担当は{self.running}人（要るのは{self.needed}人）"
            )
        basis = "直近の速さだと" if self.recent else ""
        return (
            f"{NAMES[self.engine]}の週の枠は、{basis}{display_time.format_display_time(self.resets_at)}のリセット時点で"
            f"約{self.percent}%の見込み。この枠だけで動く担当は{self.running}人"
        )

    @property
    def condition(self) -> str:
        return "" if self.engine == "codex" else "通常のWI（`low`を除く）を全部割り当てた後"

    @property
    def line(self) -> str:
        after = f"{self.condition}、" if self.condition else ""
        action = (
            f"{self.needed}人になるまで、範囲の重ならない改善の仕事をこのターンで始める"
            if self.short
            else "1人終わったらすぐ始められるよう、範囲の重ならない次の仕事を用意しておく"
            if self.engine == "codex"
            else "見込みが下がり続けるなら、範囲の重ならない改善の仕事を足す"
        )
        return f"- {self.description}。{after}{action}（`--subscription-only {self.engine}`）"

    @property
    def status_line(self) -> str:
        return f"  {self.description}" + (f"。改善の仕事を始めるのは、{self.condition}" if self.condition else "")


def unreadable(error: BaseException) -> str:
    return f"余る見込みの枠: 確かめられない（{exception_guidance(error)}）"


def status_lines(supervisor_id: str) -> list[str]:
    try:
        found = find(supervisor_id, idle=True)
    except UNREADABLE as error:
        return [unreadable(error)]
    return (
        ["余る見込みの枠と、その枠だけで動く改善の仕事:", *(item.status_line for item in found)]
        if found
        else ["余る見込みの枠: なし"]
    )


def observed_windows(
    now: float, engines: Collection[str]
) -> tuple[list[usage_observation.DisplayWindow], list[usage_observation.StoredWindow]]:
    observed = usage_observation.snapshot(include_history=True)
    agy = [window["observed_at"] for window in observed["windows"] if window["engine"] == "agy"]
    # agyの枠は、ほかの製品と違って会話の応答に載らず、使わない間は観測が古いまま残る。 pyfltr: allow-comment(外部制約)
    if (
        "agy" in engines
        and agy
        and max(agy) < now - STALE_SECONDS
        and launch_refresh.refresh_for_launch("agy", antigravity_usage.refresh_antigravity)
    ):
        observed = usage_observation.snapshot(include_history=True)
    shown = config_usage_view.display_windows(config_usage_view.profile_windows(observed), observed.get("history"))
    return [window for window in shown if window["scope"] == "all"], observed.get("history", [])


def is_weekly(window: usage_observation.DisplayWindow) -> bool:
    return (window["duration_seconds"] or 0) >= usage_forecast.WEEK_SECONDS


def _gemini_writing_reserve_ok(
    weekly: usage_observation.DisplayWindow,
    short_windows: Iterable[usage_observation.DisplayWindow],
    now: float,
) -> bool:
    used = weekly["used_percent"]
    if weekly["rejected"] or used is None or used >= LIMIT_PERCENT:
        return False
    family = antigravity_cli.quota_family(weekly["window_id"])
    for window in short_windows:
        if antigravity_cli.quota_family(window["window_id"]) != family:
            continue
        if window["resets_at"] is not None and window["resets_at"] <= now:
            continue
        if window["rejected"] or (window["used_percent"] is not None and window["used_percent"] >= _GEMINI_SHORT_LIMIT_PERCENT):
            return False
    return True


def recent_rate(
    window: usage_observation.DisplayWindow,
    history: Iterable[usage_observation.StoredWindow],
    now: float,
) -> float | None:
    resets_at = window["resets_at"]
    end_used = window["used_percent"]
    end_at = window["usage_observed_at"]
    if (
        resets_at is None
        or resets_at <= now
        or window["rejected"]
        or end_used is None
        or end_used >= 100
        or now - end_at > STALE_SECONDS
    ):
        return None
    started_at = window.get("started_at")
    min_at = end_at - _MAX_RECENT_SPAN_SECONDS
    max_at = end_at - _MIN_RECENT_SPAN_SECONDS
    prior = [
        row
        for row in history
        if row["engine"] == window["engine"]
        and row["account"] == window["account"]
        and row["window_id"] == window["window_id"]
        and row["scope"] == window["scope"]
        and row["used_percent"] is not None
        and row["resets_at"] is not None
        and usage_forecast.same_window(row["resets_at"], resets_at)
        and min_at <= row["observed_at"] <= max_at
        and (started_at is None or row["observed_at"] >= started_at)
    ]
    if not prior:
        return None
    target_at = end_at - _RECENT_WINDOW_SECONDS
    older = [row for row in prior if row["observed_at"] <= target_at]
    baseline = max(older, key=lambda row: row["observed_at"]) if older else min(prior, key=lambda row: row["observed_at"])
    start_used = baseline["used_percent"]
    assert start_used is not None
    if end_used < start_used - _RECOVERY_DROP_PERCENT:
        return None
    return max(0.0, end_used - start_used) / (end_at - baseline["observed_at"])


def _recent_forecast(
    window: usage_observation.DisplayWindow,
    history: Iterable[usage_observation.StoredWindow],
    now: float,
) -> int | None:
    rate, used, resets_at = recent_rate(window, history, now), window["used_percent"], window["resets_at"]
    if rate is None or used is None or resets_at is None:
        return None
    return math.floor(used + rate * max(0.0, resets_at - window["usage_observed_at"]) + 0.5)


def _agy_group_surplus(
    window: usage_observation.DisplayWindow,
    short_windows: list[usage_observation.DisplayWindow],
    history: list[usage_observation.StoredWindow],
    now: float,
) -> tuple[int, float, bool, bool] | None:
    average = _forecast([window], now)
    if antigravity_cli.quota_family(window["window_id"]) != "gemini":
        return None if average is None else (average[0], average[1], False, True)
    if not _gemini_writing_reserve_ok(window, short_windows, now):
        return None
    if average is None and (window["resets_at"] or 0) - now > _RECENT_ONLY_SECONDS:
        return None
    recent = _recent_forecast(window, history, now)
    if recent is not None:
        resets_at = window["resets_at"]
        if recent >= LIMIT_PERCENT or resets_at is None:
            return None
        return recent, resets_at, True, average is not None
    return None if average is None else (average[0], average[1], False, True)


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


def _codex(windows: list[usage_observation.DisplayWindow], now: float, running: int) -> Surplus | None:
    """全体リセットは予測より早く来ることも、予測なしに来ることもある。通常のWIと並べて残りの枠を上限の人数で使う。
    pyfltr: allow-comment(判断の理由)
    """
    used = [window["used_percent"] for window in windows if window["used_percent"] is not None and not window["rejected"]]
    if not windows or len(used) < len(windows) or max(used) >= LIMIT_PERCENT:
        return None
    resets_at = min(window["resets_at"] or 0 for window in windows)
    if resets_at <= now:
        return None
    return Surplus("codex", math.floor(max(used)), resets_at, running, plan_selection.host_lane_cap())


def find(supervisor_id: str, now: float | None = None, *, idle: bool) -> list[Surplus]:
    current = time.time() if now is None else now
    engines = tuple(NAMES) if idle else ("codex",)
    all_windows, history = observed_windows(current, engines)
    weekly = [window for window in all_windows if is_weekly(window)]
    running = subscription_only_working(supervisor_id)
    found = []
    for engine in engines:
        own = [window for window in weekly if window["engine"] == engine]
        if engine == "codex":
            item = _codex(own, current, running[engine])
            if item is not None and _startable_models(engine):
                found.append(item)
            continue
        if engine == "agy":
            own = [window for window in own if window["account"] == antigravity_cli.USAGE_ACCOUNT]
            if not own or not (models := _startable_models(engine)):
                continue
            short_windows = [
                window
                for window in all_windows
                if window["engine"] == "agy"
                and window["account"] == antigravity_cli.USAGE_ACCOUNT
                and 0 < (window["duration_seconds"] or 0) < usage_forecast.WEEK_SECONDS
            ]
            # agyの枠はモデルの組ごとに分かれ、片方が尽きてももう片方は使える。 pyfltr: allow-comment(外部制約)
            groups = [window for window in own if any(antigravity_cli.in_group(model, window) for model in models)]
            candidates = [
                value for window in groups if (value := _agy_group_surplus(window, short_windows, history, current)) is not None
            ]
            chosen = min(candidates, key=lambda item: (not item[3], item[0], item[1]), default=None)
            if chosen is not None:
                percent, resets_at, recent, notify = chosen
                found.append(Surplus(engine, percent, resets_at, running[engine], recent=recent, notify=notify))
            continue
        forecast = _forecast(own, current)
        if forecast is not None and _startable_models(engine):
            found.append(Surplus(engine, *forecast, running[engine]))
    return found
