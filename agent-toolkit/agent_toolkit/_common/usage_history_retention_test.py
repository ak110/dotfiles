"""利用枠の履歴が、見積もりに要る期間だけ残ることの試験。  pyfltr: allow-comment"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from agent_toolkit._common import usage_demand, usage_observation, usage_pacing

_DAY = 86400
_NOW = 2_000_000_000 // 1800 * 1800 + 1000.0
_RESET = float((int(_NOW) // 60) * 60 + 3 * 3600)


@pytest.fixture(name="clock", autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch, tmp_path) -> list[float]:
    clock = [_NOW]
    monkeypatch.setattr(usage_observation, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(usage_observation.time, "time", lambda: clock[0])
    return clock


def _weekly(stamp: float, used: float | None, reset: float = _RESET) -> usage_observation.QuotaWindow:
    return usage_observation.QuotaWindow(
        "claude", "a", "weekly_all", used, reset, stamp, contract="max", duration_seconds=7 * _DAY
    )


def _short(stamp: float, used: float | None, *, rejected: bool = False) -> usage_observation.QuotaWindow:
    reset = (int(stamp) // 18000 + 1) * 18000.0
    return usage_observation.QuotaWindow(
        "claude", "a", "session", used, reset, stamp, contract="max", duration_seconds=18000, rejected=rejected
    )


def _stored() -> list[usage_observation.StoredWindow]:
    return usage_observation.snapshot(include_history=True)["history"]


def test_notifications_of_unchanged_values_do_not_push_out_four_weeks(clock: list[float]) -> None:
    """同時に動く担当の通知が1日5000行の速さで届いても、4週前の同じ時間帯の消費を見積もれる。  pyfltr: allow-comment

    2026-12-24のcirceでは、値が変わらない通知が履歴の1万行を2日で使い切った。
    """
    past = _NOW - 7 * _DAY
    old_reset = _RESET - 7 * _DAY
    slot = int(past) // 1800
    usage_observation.observe([_weekly(past + step * 60, 10 + step, old_reset) for step in range(10)])
    rows = [_short(_NOW - 2 * _DAY + step * (2 * _DAY / 10000), None) for step in range(10000)]
    usage_observation.observe(rows)
    usage_observation.observe([_weekly(_NOW - 60, 50), _weekly(_NOW, 50)])

    history = usage_observation.claude_weekly_history("a", observed_since=_NOW - 28 * _DAY)
    report = usage_demand.estimate([slot], history, clock[0])

    assert report["manual_window_percent"] == 9
    assert len(_stored()) < 200


def test_steady_use_is_measured_in_every_half_hour() -> None:
    """使用率が長く変わらない間も、30分ごとの区間が「測った結果0%」として残る。  pyfltr: allow-comment"""
    past = _NOW - 7 * _DAY
    old_reset = _RESET - 7 * _DAY
    slot = int(past) // 1800
    usage_observation.observe([_weekly(past + step * 290, 20, old_reset) for step in range(30)])
    usage_observation.observe([_weekly(past + 30 * 290, 23, old_reset), _weekly(_NOW, 50)])

    history = usage_observation.claude_weekly_history("a", observed_since=_NOW - 28 * _DAY)
    report = usage_demand.estimate(list(range(slot, slot + 6)), history, _NOW)

    assert report["manual_window_percent"] == 3


def test_latest_unchanged_observation_ends_the_history() -> None:
    """履歴へ足さなかった最新の観測も、見積もりの最新値として新しい時刻で読める。  pyfltr: allow-comment"""
    usage_observation.observe([_weekly(_NOW - 600, 50), _weekly(_NOW - 300, 50), _weekly(_NOW, 50)])

    history = usage_observation.claude_weekly_history("a", observed_since=_NOW - 28 * _DAY)
    assert [row["observed_at"] for row in history] == [_NOW, _NOW - 600]
    assert usage_demand.estimate([], history, _NOW)["other_window_percent"] == 0
    assert [row["observed_at"] for row in usage_observation.pacing_history(_NOW)] == [_NOW - 600, _NOW]
    assert [row["observed_at"] for row in _stored()] == [_NOW - 600, _NOW]
    assert usage_observation.snapshot()["windows"][0]["observed_at"] == _NOW


@pytest.mark.parametrize(
    "change",
    [
        {"used_percent": 51.0},
        {"used_percent": None},
        {"rejected": True},
        {"contract": "team"},
        {"resets_at": _RESET + 7 * _DAY},
    ],
)
def test_every_change_is_kept(change: dict) -> None:
    window = _weekly(_NOW - 20, 50)
    changed = replace(window, observed_at=_NOW - 10, **change)
    usage_observation.observe([window, changed, replace(window, observed_at=_NOW)])
    assert [row["observed_at"] for row in _stored()] == [_NOW - 20, _NOW - 10, _NOW]


def test_jitter_of_the_reset_time_is_not_a_change() -> None:
    """Codexの解除予定は観測ごとに数秒揺れる。  pyfltr: allow-comment"""
    window = usage_observation.QuotaWindow("codex", "a", "codex:primary", 5, _RESET, _NOW - 90, contract="pro")
    usage_observation.observe(
        [replace(window, observed_at=_NOW - 90 + step, resets_at=_RESET + step % 3) for step in range(90)]
    )
    assert len(_stored()) == 2


def test_capacity_counts_the_increase_from_the_start_of_the_short_window() -> None:
    """短い枠の開始の前後で値が同じでも、枠の中の増え方を開始の値から数える。  pyfltr: allow-comment"""
    start = (int(_NOW) // 18000 - 2) * 18000.0 + 600
    reset = start + 18000
    weekly = [(start - 9000, 7), (start - 200, 10), (start + 100, 10), (start + 300, 11), (start + 9000, 14), (reset - 100, 16)]
    usage_observation.observe([_weekly(stamp, used) for stamp, used in weekly])
    usage_observation.observe([replace(_short(reset - 60, 100), resets_at=reset)])

    ((_, pace),) = usage_pacing.by_account(_NOW).items()
    assert pace["S"] == 6


def test_history_limit_removes_the_oldest_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_observation, "HISTORY_LIMIT", 50)
    usage_observation.observe([_weekly(_NOW - 100 + step, step) for step in range(60)])
    assert [row["used_percent"] for row in _stored()] == list(range(10, 60))
    assert json.dumps(_stored())
