import time

import pytest

from agent_toolkit._atk import usage_control
from agent_toolkit._common import usage_observation
from agent_toolkit._testing.config_support import _isolate_platformdirs

__all__ = ["_isolate_platformdirs"]


@pytest.mark.parametrize(("capacity", "possible", "unused"), [(4, 40, 20), (8, 60, 0), (None, None, None)])
def test_weekly_pace(capacity, possible, unused):
    now = time.time()
    window = usage_observation.QuotaWindow
    reset = now + 180000
    usage_observation.observe(
        [
            window("codex", "account", "seven_day", 40 - (capacity or 0), reset, now - 18000),
            window("codex", "account", "seven_day", 40, reset, now - 300),
            window("codex", "account", "five_hour", 100 if capacity else 90, now, now - 300),
        ],
        setting_signature="test",
        active_seconds=0,
    )
    snapshot = usage_control.review("claim", None)["snapshot"]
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


@pytest.mark.parametrize("jitter", [1, -1])
def test_weekly_pace_treats_jittered_resets_as_the_same_window(jitter):
    """解除予定が観測ごとに1秒揺れても、同じ週窓と同じ短い枠として速度を推定する。  pyfltr: allow-comment"""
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
        setting_signature="test",
        active_seconds=0,
    )
    (row,) = usage_control.review("snapshot", None)["pacing"]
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
    usage_observation.observe(rows, setting_signature="test", active_seconds=0)
    pacing = {item["account"]: item for item in usage_control.review("snapshot", None)["pacing"]}
    assert pacing["team"]["S"] == 4
    assert pacing["other"]["S"] is None and pacing["other"]["W"] == 15


@pytest.mark.parametrize("jitter", [0, 1, -1], ids=["揺れなし", "最新の解除予定が1秒後", "最新の解除予定が1秒前"])
def test_weekly_exhaustion_time_is_the_first_full_reading_of_the_current_window(jitter):
    """リセット権の温存の判断に使う、今の週窓で初めて上限に届いた観測の時刻。  pyfltr: allow-comment

    前の週窓と後の観測は使わず、同じ週窓の解除予定の揺れは同じ窓として扱う。
    """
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
        setting_signature="test",
        active_seconds=0,
    )
    (row,) = usage_control.review("snapshot", None)["pacing"]
    assert row["weekly_exhausted_at"] == pytest.approx(now - 3600)
