"""`_common/unavailable_candidates.py`の振る舞いを検証する。"""

from __future__ import annotations

import datetime
import pathlib

from agent_toolkit._common import unavailable_candidates


def test_unavailable_candidates_are_kept_until_the_retention_period_elapses(tmp_path: pathlib.Path) -> None:
    recorded_at = datetime.datetime(2026, 9, 16, 0, 0, tzinfo=datetime.UTC)
    unavailable_candidates.record_unavailable_candidate(
        "plan",
        "delegate",
        ("claude", "opus", "high"),
        "401",
        now=recorded_at,
        state_root=tmp_path,
    )
    within = recorded_at + datetime.timedelta(seconds=unavailable_candidates.UNAVAILABLE_CANDIDATES_RETENTION_SECONDS - 1)
    after = recorded_at + datetime.timedelta(seconds=unavailable_candidates.UNAVAILABLE_CANDIDATES_RETENTION_SECONDS)

    assert unavailable_candidates.load_unavailable_candidates("plan", "delegate", now=within, state_root=tmp_path) == {
        ("claude", "opus", "high"): "401"
    }
    assert not unavailable_candidates.load_unavailable_candidates("plan", "delegate", now=after, state_root=tmp_path)
    assert not unavailable_candidates.load_unavailable_candidates("plan", "explore", now=within, state_root=tmp_path)


def test_unavailable_candidates_hold_two_or_more_engines_and_clear_individually(tmp_path: pathlib.Path) -> None:
    now = datetime.datetime(2026, 9, 16, 0, 0, tzinfo=datetime.UTC)
    unavailable_candidates.record_unavailable_candidate(
        "plan", "delegate", ("claude", "opus", "high"), "401", now=now, state_root=tmp_path
    )
    unavailable_candidates.record_unavailable_candidate(
        "plan", "delegate", ("codex", "terra", "medium"), "usageLimitExceeded", now=now, state_root=tmp_path
    )

    assert unavailable_candidates.load_unavailable_candidates("plan", "delegate", now=now, state_root=tmp_path) == {
        ("claude", "opus", "high"): "401",
        ("codex", "terra", "medium"): "usageLimitExceeded",
    }

    unavailable_candidates.clear_unavailable_candidate(
        "plan", "delegate", ("codex", "terra", "medium"), now=now, state_root=tmp_path
    )

    assert unavailable_candidates.load_unavailable_candidates("plan", "delegate", now=now, state_root=tmp_path) == {
        ("claude", "opus", "high"): "401"
    }


def test_clearing_an_unrecorded_candidate_creates_no_file(tmp_path: pathlib.Path) -> None:
    now = datetime.datetime(2026, 9, 16, 0, 0, tzinfo=datetime.UTC)

    unavailable_candidates.clear_unavailable_candidate(
        "plan", "delegate", ("claude", "opus", "high"), now=now, state_root=tmp_path
    )

    assert not unavailable_candidates.unavailable_candidates_path(tmp_path).exists()


def test_record_with_reset_time_is_kept_until_the_reset(tmp_path: pathlib.Path) -> None:
    recorded_at = datetime.datetime(2026, 12, 8, 4, 0, tzinfo=datetime.UTC)
    resets_at = recorded_at + datetime.timedelta(days=2)
    candidate = ("codex", "terra", "medium")
    unavailable_candidates.record_unavailable_candidate(
        "plan", "delegate", candidate, "usageLimitExceeded", now=recorded_at, retain_until=resets_at, state_root=tmp_path
    )
    past_default = recorded_at + datetime.timedelta(seconds=unavailable_candidates.UNAVAILABLE_CANDIDATES_RETENTION_SECONDS)

    for now in (past_default, resets_at - datetime.timedelta(seconds=1)):
        assert unavailable_candidates.load_unavailable_candidates("plan", "delegate", now=now, state_root=tmp_path) == {
            candidate: "usageLimitExceeded"
        }
    assert not unavailable_candidates.load_unavailable_candidates("plan", "delegate", now=resets_at, state_root=tmp_path)
