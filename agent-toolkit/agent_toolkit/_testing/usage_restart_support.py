from __future__ import annotations

import datetime

from agent_toolkit._common import antigravity_cli, usage_observation

JST = datetime.timezone(datetime.timedelta(hours=9))
WEEK = 7 * 86400


def _at(day: int, hour: int, minute: int = 0) -> float:
    return datetime.datetime(2026, 12, day, hour, minute, tzinfo=JST).timestamp()


# 2026-12に観測した、リセット予定が変わらないまま使用率だけが戻った枠。値は（直前、0%、その後の観測）とリセット時点の見込み。
# pyfltr: allow-comment(外部制約)
RESTARTED = {
    "circe-claude": ("claude", _at(28, 2), ((_at(24, 14, 33), 99.0), (_at(24, 14, 48), 0.0), (_at(25, 14, 52), 20.0)), 69),
    "euryale-claude": ("claude", _at(27, 2), ((_at(24, 7, 31), 99.0), (_at(24, 7, 49), 0.0), (_at(25, 15, 4), 46.0)), 97),
    "agy-gemini": ("agy", _at(30, 8, 17), ((_at(25, 8, 33), 3.6), (_at(25, 8, 42), 0.0), (_at(26, 8, 42), 10.0)), 50),
}


def restarted_windows(case: str) -> tuple[list[usage_observation.QuotaWindow], float, int]:
    engine, reset, readings, expected = RESTARTED[case]
    account, name = ("example", "weekly_all") if engine == "claude" else (antigravity_cli.USAGE_ACCOUNT, "gemini-weekly")
    windows = [
        usage_observation.QuotaWindow(engine, account, name, used, reset, stamp, contract="max", duration_seconds=WEEK)
        for stamp, used in readings
    ]
    return windows, readings[-1][0], expected
