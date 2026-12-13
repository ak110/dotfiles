from __future__ import annotations

import types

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
