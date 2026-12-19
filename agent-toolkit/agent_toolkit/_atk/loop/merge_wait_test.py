from __future__ import annotations

import pytest

from agent_toolkit._atk.loop import merge_wait

_A = "20261217-090000-001.md"
_B = "20261217-083000-001.md"
_TWO = {_A: "merge/a", _B: "merge/b"}


def _observe(history: merge_wait.History | None, at: float, entries: dict[str, str]) -> merge_wait.History:
    return merge_wait.advance(history, {"at": at, "entries": entries})


def test_later_enqueued_older_wi_does_not_replace_the_longest_wait() -> None:
    past = _observe(None, 100, {_A: _TWO[_A]})
    past = _observe(past, 1000, _TWO)
    past = _observe(past, 1900, _TWO)
    assert merge_wait.notice(past) is None
    past = _observe(past, 1901, _TWO)
    assert merge_wait.summarize(_TWO, past, 1901) == merge_wait.Summary(2, _A, 1801)
    assert merge_wait.notice(past) == (
        f"未割当のマージ用AWI: 2件、最古 {_A}、経過 30分1秒（最初の未割当観測から）。30分を超えた取り込み待ちの割当を判断する。"
    )
    assert merge_wait.notice(_observe(past, 1980, _TWO)) is None
    next_oldest = _observe(past, 2801, {_B: _TWO[_B]})
    assert (line := merge_wait.notice(next_oldest)) is not None and _B in line


@pytest.mark.parametrize("interruption", ["failed", "long_gap"])
def test_elapsed_time_continues_across_an_interrupted_observation(interruption: str) -> None:
    past: merge_wait.History | None = _observe(None, 100, _TWO)
    if interruption == "failed":
        past = merge_wait.failed(past)
        assert merge_wait.overdue(past, 1950) is None, "照会の失敗が続く間は、前倒しの再確認を起こさない"
    at = 1950 if interruption == "failed" else 100 + 19 * 3600
    current = _observe(past, at, _TWO)
    assert merge_wait.summarize(_TWO, current, at) == merge_wait.Summary(2, _B, at - 100)
    assert merge_wait.notice(current) is not None
    later = _observe(merge_wait.failed(current), at + 1800, _TWO)
    assert merge_wait.notice(later) is None, "同じ待ちの知らせは一度だけ届ける"


@pytest.mark.parametrize("reason", ["assigned", "branch", "clock"])
def test_a_new_wait_does_not_use_the_old_elapsed_time(reason: str) -> None:
    past = _observe(None, 100, _TWO)
    if reason == "assigned":
        past = _observe(past, 1500, {})
        at, entries = 1950, _TWO
    elif reason == "branch":
        at, entries = 1950, {_A: "merge/a-v2"}
    else:
        at, entries = 99, _TWO
    current = _observe(past, at, entries)
    assert all(row["since"] == at for row in current["entries"].values())
    assert merge_wait.notice(current) is None


def test_previous_line_shows_the_last_known_wait() -> None:
    assert merge_wait.previous_line(None, 100) == "未割当のマージ用AWI: 未確認"
    past = merge_wait.failed(_observe(None, 100, _TWO))
    assert merge_wait.previous_line(past, 160) == (
        f"未割当のマージ用AWI: 2件、最古 {_B}、経過 1分0秒（最初の未割当観測から）。今回は照会できず、前回の観測による"
    )


def test_status_distinguishes_unknown_queue_unknown_age_and_empty_queue() -> None:
    assert merge_wait.summarize(None, None, 100) is None
    assert merge_wait.summarize({}, None, 100) == merge_wait.Summary(0)
    summary = merge_wait.summarize(_TWO, None, 100)
    assert summary == merge_wait.Summary(2, _B)
    assert merge_wait.line(summary).endswith("経過 未観測")
