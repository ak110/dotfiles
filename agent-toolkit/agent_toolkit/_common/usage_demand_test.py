from __future__ import annotations

import types

import pytest

from agent_toolkit._common import usage_demand, usage_observation, usage_settings


def test_same_weekday_before_reset_excludes_recovery_and_other_periods():
    now = 2_000_000_000
    previous = now - 7 * 86400
    slot = previous // 1800

    def row(stamp, used, end):
        return {"observed_at": stamp, "used_percent": used, "resets_at": end}

    history = [
        row(now, 50, now + 3600),
        row(now - 600, 49, now + 3600),
        row(previous + 3610, 1, now + 3600),
        row(previous + 2800, 95, previous + 3600),
        row(previous + 600, 85, previous + 3600),
        row(previous, 70, previous + 3600),
    ]
    report = usage_demand.estimate([slot, slot + 6], history, now)
    assert report["matching_half_hours"] == 1
    assert report["manual_window_percent"] == 15
    assert report["other_window_percent"] == 1
    assert usage_demand.estimate([], history, now)["manual_window_percent"] is None
    assert usage_demand.estimate([slot], history, now + 600)["manual_window_percent"] is None


_NOW = 2_000_000_000


def _other(*observations: tuple[str, float], reset: float = _NOW + 3600) -> float | None:
    history = [
        {"observed_at": _NOW - 300 * age, "window_id": name, "used_percent": used, "resets_at": reset}
        for age, (name, used) in enumerate(reversed(observations))
    ]
    return usage_demand.estimate([], history, _NOW)["other_window_percent"]


@pytest.mark.parametrize("lag", [-1, 1])
def test_offset_series_of_one_window_count_consumption_once(lag):
    observations = [row for used in range(50, 61) for row in (("weekly_all", used), ("seven_day", used + lag))]
    assert _other(*observations) == 10
    assert _other(*(row for row in observations if row[0] == "seven_day")) == 10


def test_offset_series_split_manual_and_other_consumption_once():
    history = [
        {"observed_at": _NOW - 7 * 86400 + 300 * step, "window_id": name, "used_percent": used, "resets_at": _NOW - 6 * 86400}
        for step, (name, used) in enumerate(
            [("weekly_all", 50), ("seven_day", 49), ("weekly_all", 52), ("seven_day", 51), ("weekly_all", 53)]
        )
    ]
    current = {"observed_at": _NOW, "window_id": "weekly_all", "used_percent": 1, "resets_at": _NOW + 3600}
    slot = (_NOW - 7 * 86400) // 1800
    assert usage_demand.estimate([slot], [current, *reversed(history)], _NOW)["manual_window_percent"] == 3


def test_recovery_within_same_reset_restarts_count_and_ignores_stale_series():
    before = [("weekly_all", 97), ("seven_day", 97), ("weekly_all", 99), ("seven_day", 98)]
    after = [("weekly_all", 0), ("seven_day", 98), ("weekly_all", 4), ("seven_day", 3), ("weekly_all", 5), ("seven_day", 4)]
    assert _other(*before, *after) == 2 + 5
    assert _other(*before, *after, ("weekly_all", 1), ("weekly_all", 3)) == 2 + 5 + 2


def test_wobble_of_one_percent_is_not_consumption():
    assert _other(*(("weekly_all", used) for used in (50, 49, 50, 49, 50, 52))) == 2


def test_manual_activity_is_scoped_by_account_and_host(monkeypatch, tmp_path):
    monkeypatch.setattr(usage_demand, "time", types.SimpleNamespace(time=lambda: 1_800_000_001.0))
    monkeypatch.setattr(usage_observation, "state_dir", lambda: tmp_path)
    profile = {"account_key": "first"}
    monkeypatch.setattr(usage_settings, "read_metadata", lambda _: profile)
    with usage_observation.allocation_database(tmp_path, write=True):
        pass
    for _ in range(2):
        usage_demand.record_manual()
    assert usage_demand.activity() == [1_000_000]
    profile["account_key"] = "another"
    assert not usage_demand.activity()
    profile["account_key"] = "first"
    monkeypatch.setattr(usage_settings, "context_id", lambda: "elsewhere")
    assert not usage_demand.activity()
