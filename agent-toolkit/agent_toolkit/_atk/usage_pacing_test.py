import time

import pytest

from agent_toolkit._atk import usage_control
from agent_toolkit._common import antigravity_cli, usage_observation, usage_pacing
from agent_toolkit._testing.config_support import _isolate_platformdirs

__all__ = ["_isolate_platformdirs"]


@pytest.mark.parametrize(("capacity", "possible", "unused"), [(4, 40, 20), (8, 60, 0), (None, None, None)])
def test_weekly_pace(capacity, possible, unused, monkeypatch):
    now = time.time()
    window = usage_observation.QuotaWindow
    reset = now + 180000
    usage_observation.observe(
        [
            window("codex", "account", "seven_day", 40 - (capacity or 0), reset, now - 18000),
            window("codex", "account", "seven_day", 40, reset, now - 300),
            window("codex", "account", "five_hour", 100 if capacity else 90, now, now - 300),
        ],
    )
    snapshot = usage_control.claim()["snapshot"]
    assert snapshot is not None
    (row,) = snapshot["pacing"]
    assert row == {
        "engine": "codex",
        "account": "account",
        "W": 60,
        "N": 10,
        "S": capacity,
        "P": possible,
        "will_leave_unused": bool(unused) if unused is not None else None,
        "unused_percent": unused,
        "weekly_exhausted_at": None,
    }
    (public,) = usage_control.projection()["pacing"]
    assert public["P"] == possible and "account" not in public

    monkeypatch.setattr(time, "time", lambda: reset)
    (expired,) = usage_control.projection()["pacing"]
    assert expired["W"] is None and expired["will_leave_unused"] is None


@pytest.mark.parametrize("jitter", [1, -1])
def test_weekly_pace_treats_jittered_resets_as_the_same_window(jitter):
    now = time.time()
    window = usage_observation.QuotaWindow
    reset = now + 180000
    usage_observation.observe(
        [
            window("codex", "account", "seven_day", 36, reset, now - 18000),
            window("codex", "account", "seven_day", 40, reset + jitter, now - 300),
            window("codex", "account", "five_hour", 100, now, now - 300),
            window("codex", "account", "five_hour", 100, now + jitter, now - 200),
        ],
    )
    (row,) = usage_control.read_snapshot()["pacing"]
    assert row["S"] == 4


def test_last_five_distinct_full_windows_per_account():
    now = time.time()
    window = usage_observation.QuotaWindow
    weekly = now + 18000
    rows = []
    for index, increase in enumerate((20, 1, 7, 4, 9, 2)):
        start = now - (6 - index) * 18000
        rows.extend(
            [
                window("claude", "team", "weekly_all", index * 10, weekly, start + 60),
                window("claude", "team", "weekly_all", index * 10 + increase, weekly, start + 600),
                window("claude", "team", "session", None, start + 18000, start + 600, rejected=True),
                window("claude", "team", "session", 100, start + 18000, start + 900),
                window("claude", "other", "weekly_all", 85, weekly, start + 900),
            ]
        )
    usage_observation.observe(rows)
    pacing = {item["account"]: item for item in usage_control.read_snapshot()["pacing"]}
    assert pacing["team"]["S"] == 4
    assert pacing["other"]["S"] is None and pacing["other"]["W"] == 15


@pytest.mark.parametrize("jitter", [0, 1, -1], ids=["揺れなし", "最新の解除予定が1秒後", "最新の解除予定が1秒前"])
def test_weekly_exhaustion_time_is_the_first_full_reading_of_the_current_window(jitter):
    now = time.time()
    window = usage_observation.QuotaWindow
    previous, current = now - 3600, now + 86400
    usage_observation.observe(
        [
            window("codex", "account", "seven_day", 100, previous, now - 90000),
            window("codex", "account", "seven_day", 90, current, now - 7200),
            window("codex", "account", "seven_day", 100, current, now - 3600),
            window("codex", "account", "seven_day", 100, current + jitter, now - 60),
        ],
    )
    (row,) = usage_control.read_snapshot()["pacing"]
    assert row["weekly_exhausted_at"] == pytest.approx(now - 3600)


@pytest.mark.parametrize("limited", [{"used_percent": 103, "rejected": False}, {"used_percent": 100}])
def test_short_window_over_the_limit_counts_as_exhausted(limited):
    now = 1_800_000_000.0

    def row(window_id, reset, observed, **values):
        return {"window_id": window_id, "resets_at": reset, "observed_at": observed, **values}

    reset = now + 180000
    pace = usage_pacing.estimate(
        [
            row("seven_day", reset, now - 18000, used_percent=36),
            row("seven_day", reset, now - 300, used_percent=40),
            row("five_hour", now, now - 300, **limited),
        ],
        now,
    )
    assert pace["S"] == 4


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("notified", [False, True], ids=["使用量で到達", "通知で到達"])
def test_each_antigravity_model_family_keeps_its_own_pace(reverse, notified):
    now = time.time()
    reset = now + 180000

    def window(window_id, used, resets_at, observed_at):
        seconds = 604800 if window_id.endswith("weekly") else 18000
        return usage_observation.QuotaWindow(
            "agy", antigravity_cli.USAGE_ACCOUNT, window_id, used, resets_at, observed_at, duration_seconds=seconds
        )

    rows = [
        window("gemini-weekly", 36, reset, now - 18000),
        window("3p-weekly", 90, reset, now - 18000),
        window("gemini-weekly", 40, reset, now - 300),
        window("3p-weekly", 100, reset, now - 300),
        window("gemini-5h", 50, now, now - 300),
        window(antigravity_cli.THIRD_PARTY_LIMIT_WINDOW if notified else "3p-5h", 100, now, now - 300),
    ]
    usage_observation.observe(sorted(rows[::-1] if reverse else rows, key=lambda row: row.observed_at))
    claimed = usage_control.claim()
    pacing = {row["family"]: row for row in claimed["snapshot"]["pacing"]}
    assert pacing.keys() == {"gemini", "3p"} and "family" in claimed["field_notes"]["pacing"]
    assert (pacing["gemini"]["W"], pacing["gemini"]["S"], pacing["gemini"]["weekly_exhausted_at"]) == (60, None, None)
    assert (pacing["3p"]["W"], pacing["3p"]["S"]) == (0, 10)
    assert pacing["3p"]["weekly_exhausted_at"] == pytest.approx(now - 300)
    assert {row["family"]: row["W"] for row in usage_control.projection()["pacing"]} == {"gemini": 60, "3p": 0}
