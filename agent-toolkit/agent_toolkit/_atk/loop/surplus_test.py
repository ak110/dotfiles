from __future__ import annotations

import time
from typing import Any

import pytest

from agent_toolkit._atk import config, config_settings
from agent_toolkit._atk.loop import surplus
from agent_toolkit._common import antigravity_cli, usage_observation, usage_settings
from agent_toolkit._testing.config_support import observe_stopping_subscriptions

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_WEEK = 7 * 86400
_ACCOUNTS = {"claude": "fixture", "codex": "fixture", "agy": antigravity_cli.USAGE_ACCOUNT}


def _observe(engine: str, window_id: str, percent: float, *, elapsed: float = 0.5, **fields: Any) -> None:
    now = time.time()
    window = usage_observation.QuotaWindow(
        engine, _ACCOUNTS[engine], window_id, percent, now + _WEEK * (1 - elapsed), now, duration_seconds=_WEEK, **fields
    )
    usage_observation.observe([window])


def _found() -> dict[str, int]:
    return {item.engine: item.percent for item in surplus.find("sup", idle=True)}


@pytest.fixture(autouse=True)
def _candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    usage_settings.record_metadata("claude", {"account": "fixture", "contract": "team"})
    candidates = [("claude", "opus", "medium"), ("agy", "gemini-4-neon", "medium"), ("agy", "claude-opus-5-5", "medium")]
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_k: candidates)


@pytest.mark.parametrize(
    ("percent", "elapsed", "forecast"),
    [(43, 0.5, 86), (0, 0.5, 0), (48, 0.5, None), (60, 0.5, None), (0.1, 0.001, None)],
    ids=["left_over", "unused", "nearly_used_up", "running_out", "just_reset"],
)
def test_claude_is_surplus_only_when_quota_will_be_left_at_the_reset(
    percent: float, elapsed: float, forecast: int | None
) -> None:
    assert not _found()
    _observe("claude", "weekly_all", percent, elapsed=elapsed, contract="team")
    assert _found() == ({} if forecast is None else {"claude": forecast})


def test_an_exhausted_agy_group_does_not_hide_the_other_group() -> None:
    _observe("agy", "3p-weekly", 100, group="claude-opus-5-5,claude-sonnet-5-5")
    assert not _found()
    _observe("agy", "gemini-weekly", 10, group="gemini-neon,gemini-helium")
    assert _found() == {"agy": 20}
    config_settings.save_config({"gemini_credits_api_key": "fixture-key"})
    assert _found() == {"agy": 20}, "クレジットの鍵がある場所でも、枠の余りを知らせる"


def test_status_shows_the_running_improvement_work_or_why_it_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    assert surplus.status_lines("sup") == ["余る見込みの枠: なし"]
    _observe("claude", "weekly_all", 43, contract="team")
    monkeypatch.setattr(surplus.agents_db, "working_environment", lambda *_args: ["claude:subscription", "claude:payg"])
    [_, line] = surplus.status_lines("sup")
    assert "約86%の見込み" in line and "担当は1人" in line

    def refuse(_supervisor: str, *, idle: bool) -> None:
        raise OSError("読めない")

    monkeypatch.setattr(surplus, "find", refuse)
    [line] = surplus.status_lines("sup")
    assert "確かめられない" in line


@pytest.mark.parametrize("percent", [0, 94, 95, 100])
def test_codex_leaves_five_percent(percent: int, monkeypatch: pytest.MonkeyPatch) -> None:
    usage_settings.record_metadata("codex", {"account": "fixture", "contract": "pro"})
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_k: [("codex", "gpt-6.3-astra", "medium")])
    _observe("codex", "codex:primary", percent, elapsed=0.1, contract="pro")
    assert surplus.find("sup", idle=True) == [], "課金先が不明な観測では余り枠として出さない"
    observe_stopping_subscriptions()
    for idle in (True, False):
        found = surplus.find("sup", idle=idle)
        assert [item.percent for item in found] == ([percent] if percent < 95 else [])


def _observe_gemini(
    now: float,
    points: list[tuple[float, float]],
    *,
    remaining_seconds: float,
    short_percent: float | None = 50.0,
    short_remaining_seconds: float = 3600.0,
) -> None:
    group = "gemini-neon,gemini-helium"
    resets_at = now + remaining_seconds
    windows = [
        usage_observation.QuotaWindow(
            "agy",
            antigravity_cli.USAGE_ACCOUNT,
            "gemini-weekly",
            used,
            resets_at,
            observed_at,
            duration_seconds=_WEEK,
            group=group,
        )
        for observed_at, used in points
    ]
    if short_percent is not None:
        windows.append(
            usage_observation.QuotaWindow(
                "agy",
                antigravity_cli.USAGE_ACCOUNT,
                "gemini-5h",
                short_percent,
                now + short_remaining_seconds,
                points[-1][0],
                duration_seconds=18000.0,
                group=group,
            )
        )
    usage_observation.observe(windows)


def test_gemini_recent_pace_finds_surplus_even_when_period_average_is_high() -> None:
    now = time.time()
    remaining = 6.4 * 3600
    _observe_gemini(now, [(now - 4200, 91.8), (now - 60, 92.0)], remaining_seconds=remaining, short_percent=65.0)
    [item] = surplus.find("sup", now=now, idle=True)
    assert item.engine == "agy"
    assert item.recent is True
    assert item.notify is False
    assert item.percent == 93
    [_, line] = surplus.status_lines("sup")
    assert "直近の速さだと" in line and "約93%の見込み" in line


@pytest.mark.parametrize(
    ("points", "remaining", "found"),
    [
        ([(-3660, 45.6), (-60, 45.6)], 141 * 3600, False),
        ([(-3660, 10.0), (-60, 10.0)], 141 * 3600, True),
        ([(-18000, 80.0), (-13320, 0.0), (-3660, 12.8), (-60, 14.0)], 22 * 3600, True),
        ([(-3660, 71.0), (-60, 71.2)], 6.4 * 3600, True),
    ],
    ids=["pause_early_in_week", "slow_early_in_week", "last_day", "last_hours"],
)
def test_gemini_pause_is_surplus_only_near_the_reset_or_with_a_low_average(
    points: list[tuple[float, float]], remaining: float, found: bool
) -> None:
    now = time.time()
    _observe_gemini(now, [(now + offset, used) for offset, used in points], remaining_seconds=remaining)
    assert bool(surplus.find("sup", now=now, idle=True)) is found


def test_gemini_detects_slowdown_right_after_burst_consumption() -> None:
    base = time.time() - 7200
    resets_at = base + 8.3 * 3600
    recovery = [
        (base - 19 * 3600, 80.0),
        (base - 18 * 3600, 0.0),
    ]
    points = [
        (base + 23 * 60, 66.2),
        (base + 38 * 60, 69.0),
        (base + 48 * 60, 69.8),
        (base + 69 * 60, 69.97),
        (base + 79 * 60, 70.1),
    ]
    _observe_gemini(
        base + 38 * 60,
        [*recovery, *points[:2]],
        remaining_seconds=resets_at - (base + 38 * 60),
        short_percent=50.0,
    )
    assert not surplus.find("sup", now=base + 38 * 60, idle=True)

    _observe_gemini(
        base + 69 * 60,
        points[2:4],
        remaining_seconds=resets_at - (base + 69 * 60),
        short_percent=60.0,
    )
    [at_0109] = surplus.find("sup", now=base + 69 * 60, idle=True)
    assert at_0109.engine == "agy" and at_0109.recent is True and at_0109.notify is False and at_0109.percent < 95

    _observe_gemini(
        base + 79 * 60,
        points[4:],
        remaining_seconds=resets_at - (base + 79 * 60),
        short_percent=65.0,
    )
    [at_0119] = surplus.find("sup", now=base + 79 * 60, idle=True)
    assert at_0119.engine == "agy" and at_0119.recent is True and at_0119.notify is False and at_0119.percent < 95


@pytest.mark.parametrize(
    ("points", "remaining", "short_percent", "short_remaining", "stale"),
    [
        ([(-3660, 89.0), (-60, 92.0)], 6.4 * 3600, 50.0, 3600.0, False),
        ([(-3660, 38.0), (-60, 40.0)], _WEEK * 0.5, 50.0, 3600.0, False),
        ([(-3660, 40.0), (-60, 40.0)], _WEEK * 0.5, 80.0, 3600.0, False),
        ([(-6000, 91.8), (-2400, 92.0)], 6.4 * 3600, 50.0, 3600.0, True),
    ],
    ids=["fast_burn_high_avg", "fast_burn_low_avg", "short_window_reserve", "stale_observation"],
)
def test_gemini_suppresses_surplus_when_burning_fast_or_reserve_short(
    points: list[tuple[float, float]],
    remaining: float,
    short_percent: float,
    short_remaining: float,
    stale: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = time.time()
    if stale:
        monkeypatch.setattr(surplus.launch_refresh, "refresh_for_launch", lambda *_args: False)
    _observe_gemini(
        now,
        [(now + offset, used) for offset, used in points],
        remaining_seconds=remaining,
        short_percent=short_percent,
        short_remaining_seconds=short_remaining,
    )
    assert not surplus.find("sup", now=now, idle=True)


def test_gemini_expired_short_window_and_low_average_keep_notification() -> None:
    now = time.time()
    _observe_gemini(
        now,
        [(now - 3660, 39.9), (now - 60, 40.0)],
        remaining_seconds=_WEEK * 0.5,
        short_percent=90.0,
        short_remaining_seconds=-60.0,
    )
    [item] = surplus.find("sup", now=now, idle=True)
    assert item.engine == "agy" and item.recent is True and item.notify is True and item.percent < 95
