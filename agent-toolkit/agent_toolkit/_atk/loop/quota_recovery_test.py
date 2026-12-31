from __future__ import annotations

import pathlib
import time

import pytest

from agent_toolkit._atk.loop import quota_recovery
from agent_toolkit._common import usage_observation, usage_settings

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")
_WEEK = 7 * 86400


@pytest.fixture(autouse=True)
def _account() -> None:
    usage_settings.record_metadata("claude", {"account": "fixture", "contract": "team"})


def _use(percent: float, now: float, duration: float = _WEEK, *, ends: float | None = None) -> None:
    name = "weekly_all" if duration == _WEEK else "session"
    usage_observation.observe(
        [
            usage_observation.QuotaWindow(
                "claude",
                "fixture",
                name,
                percent,
                ends or now + duration / 2,
                now,
                duration_seconds=duration,
                contract="team",
            )
        ]
    )


@pytest.mark.parametrize(
    ("duration", "before", "after", "told"),
    [
        (_WEEK, 60, 2, True),
        (_WEEK, 60, 61, False),
        (_WEEK, 60, 58, False),
        (5 * 3600, 97, 5, True),
        (5 * 3600, 60, 5, False),
    ],
    ids=["week", "still_used", "rounding", "short_that_ran_out", "short_with_room"],
)
def test_a_recovered_window_is_told_once(
    tmp_path: pathlib.Path, duration: float, before: float, after: float, told: bool
) -> None:
    now = time.time()
    _use(before, now - 60, duration, ends=now + 100)
    assert not quota_recovery.observe(tmp_path, now - 30), "初めての点検では比べる値がない"
    _use(after, now, duration, ends=now + 100 + duration)
    found = quota_recovery.observe(tmp_path, now + 1)
    assert bool(found) is told
    if told:
        assert f"使用率 {before}%→{after}%" in found[0]
    assert not quota_recovery.observe(tmp_path, now + 2)


def test_the_end_of_pacing_is_told_once_without_a_drop_in_usage(tmp_path: pathlib.Path) -> None:
    now = time.time()
    _use(60, now - 60, ends=now + _WEEK * 0.6)
    assert not quota_recovery.observe(tmp_path, now - 30)
    assert not quota_recovery.observe(tmp_path, now - 20), "停止が続く間は知らせない"
    _use(60, now, ends=now + _WEEK * 0.3)
    assert "停止が解け" in "".join(quota_recovery.observe(tmp_path, now + 1))
    assert not quota_recovery.observe(tmp_path, now + 2)


def test_a_reset_that_also_ends_pacing_is_told_once(tmp_path: pathlib.Path) -> None:
    now = time.time()
    _use(60, now - 60, ends=now + _WEEK * 0.6)
    assert not quota_recovery.observe(tmp_path, now - 30)
    _use(0, now, ends=now + _WEEK)
    assert len(quota_recovery.observe(tmp_path, now + 1)) == 1
    assert not quota_recovery.observe(tmp_path, now + 2)
