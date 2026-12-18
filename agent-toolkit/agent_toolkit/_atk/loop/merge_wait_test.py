from __future__ import annotations

import pytest

from agent_toolkit._atk.loop import merge_wait, periodic

_A = "20261217-090000-001.md"
_B = "20261217-083000-001.md"
_TWO = {_A: "merge/a", _B: "merge/b"}
_GAP = 2 * periodic.INTERVAL_SECONDS


def _observe(history: merge_wait.History | None, at: float, entries: dict[str, str]) -> merge_wait.History:
    return merge_wait.advance(history, {"at": at, "entries": entries}, max_gap=_GAP)


def test_later_enqueued_older_wi_does_not_replace_the_longest_wait() -> None:
    past = _observe(None, 100, {_A: _TWO[_A]})
    past = _observe(past, 1000, _TWO)
    past = _observe(past, 1900, _TWO)
    assert merge_wait.notice(past) is None
    past = _observe(past, 1901, _TWO)
    assert merge_wait.summarize(_TWO, past, 1901, max_gap=_GAP) == merge_wait.Summary(2, _A, 1801)
    assert merge_wait.notice(past) == (
        f"未割当のマージ用AWI: 2件、最古 {_A}、経過 30分1秒（最初の未割当観測から）。30分を超えた取り込み待ちの割当を判断する。"
    )
    assert merge_wait.notice(_observe(past, 1980, _TWO)) is None
    next_oldest = _observe(past, 2801, {_B: _TWO[_B]})
    assert (line := merge_wait.notice(next_oldest)) is not None and _B in line


@pytest.mark.parametrize("reason", ["gap", "assigned", "branch", "clock"])
def test_interrupted_observation_does_not_use_the_old_elapsed_time(reason: str) -> None:
    past = _observe(None, 100, _TWO)
    if reason == "gap":
        at, entries = 100 + _GAP + 1, _TWO
    elif reason == "assigned":
        past = _observe(past, 1500, {})
        at, entries = 1950, _TWO
    elif reason == "branch":
        at, entries = 1950, {_A: "merge/a-v2"}
    else:
        at, entries = 99, _TWO
    current = _observe(past, at, entries)
    assert all(row["since"] == at for row in current["entries"].values())
    assert merge_wait.notice(current) is None


def test_status_distinguishes_unknown_queue_unknown_age_and_empty_queue() -> None:
    assert merge_wait.summarize(None, None, 100, max_gap=_GAP) is None
    assert merge_wait.summarize({}, None, 100, max_gap=_GAP) == merge_wait.Summary(0)
    summary = merge_wait.summarize(_TWO, None, 100, max_gap=_GAP)
    assert summary == merge_wait.Summary(2, _B)
    assert merge_wait.line(summary).endswith("経過 未観測")
