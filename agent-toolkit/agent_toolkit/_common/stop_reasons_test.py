from __future__ import annotations

import datetime
import pathlib
from typing import Any

from agent_toolkit._common import stop_reasons, usage_observation


def test_unavailable_candidates_are_kept_until_the_retention_period_elapses(tmp_path: pathlib.Path) -> None:
    recorded_at = datetime.datetime(2026, 9, 16, 0, 0, tzinfo=datetime.UTC)
    stop_reasons.record(
        "plan",
        "delegate",
        ("claude", "opus", "high"),
        "401",
        now=recorded_at,
        state_root=tmp_path,
    )
    within = recorded_at + datetime.timedelta(seconds=stop_reasons.RETENTION_SECONDS - 1)
    after = recorded_at + datetime.timedelta(seconds=stop_reasons.RETENTION_SECONDS)

    assert stop_reasons.load("plan", "delegate", now=within, state_root=tmp_path) == {("claude", "opus", "high"): "401"}
    assert not stop_reasons.load("plan", "delegate", now=after, state_root=tmp_path)
    assert not stop_reasons.load("plan", "explore", now=within, state_root=tmp_path)


def test_unavailable_candidates_hold_two_or_more_engines_and_clear_individually(tmp_path: pathlib.Path) -> None:
    now = datetime.datetime(2026, 9, 16, 0, 0, tzinfo=datetime.UTC)
    stop_reasons.record("plan", "delegate", ("claude", "opus", "high"), "401", now=now, state_root=tmp_path)
    stop_reasons.record("plan", "delegate", ("codex", "terra", "medium"), "usageLimitExceeded", now=now, state_root=tmp_path)

    assert stop_reasons.load("plan", "delegate", now=now, state_root=tmp_path) == {
        ("claude", "opus", "high"): "401",
        ("codex", "terra", "medium"): "usageLimitExceeded",
    }

    stop_reasons.clear("plan", "delegate", ("codex", "terra", "medium"), now=now, state_root=tmp_path)

    assert stop_reasons.load("plan", "delegate", now=now, state_root=tmp_path) == {("claude", "opus", "high"): "401"}


def test_clearing_an_unrecorded_candidate_creates_no_file(tmp_path: pathlib.Path) -> None:
    now = datetime.datetime(2026, 9, 16, 0, 0, tzinfo=datetime.UTC)

    stop_reasons.clear("plan", "delegate", ("claude", "opus", "high"), now=now, state_root=tmp_path)

    assert not list(tmp_path.iterdir())


def test_record_with_reset_time_is_kept_until_the_reset(tmp_path: pathlib.Path) -> None:
    recorded_at = datetime.datetime(2026, 12, 8, 4, 0, tzinfo=datetime.UTC)
    resets_at = recorded_at + datetime.timedelta(days=2)
    candidate = ("codex", "terra", "medium")
    stop_reasons.record(
        "plan", "delegate", candidate, "usageLimitExceeded", now=recorded_at, retain_until=resets_at, state_root=tmp_path
    )
    past_default = recorded_at + datetime.timedelta(seconds=stop_reasons.RETENTION_SECONDS)

    for now in (past_default, resets_at - datetime.timedelta(seconds=1)):
        assert stop_reasons.load("plan", "delegate", now=now, state_root=tmp_path) == {candidate: "usageLimitExceeded"}
    assert not stop_reasons.load("plan", "delegate", now=resets_at, state_root=tmp_path)


def test_stops_of_every_kind_live_in_the_usage_database(tmp_path: pathlib.Path) -> None:
    now = datetime.datetime(2026, 12, 24, 4, 0, tzinfo=datetime.UTC)
    at = now.timestamp()
    stop_reasons.record("plan", "delegate", ("agy", "gemini", "low"), "401", now=now, state_root=tmp_path)
    stop_reasons.record_guard_block(at, at + 600, "保護", state_root=tmp_path)
    stop_reasons.record_guard_block(at + 300, at + 900, "保護", state_root=tmp_path)

    (stop,) = stop_reasons.load_stops("plan", "delegate", now=now, state_root=tmp_path).values()
    assert stop == ("401", now + datetime.timedelta(seconds=stop_reasons.RETENTION_SECONDS), now)
    assert stop_reasons.guard_blocks(at + 60, at + 3600, state_root=tmp_path) == [
        {"start": at + 60, "end": at + 900, "cause": "保護"}
    ]
    assert not list(tmp_path.glob("**/unavailable-candidates.json")) and not list(tmp_path.glob("claude-quota-blocks.json"))


def test_expired_stops_are_removed_while_guard_blocks_stay_for_a_week(tmp_path: pathlib.Path) -> None:
    now = datetime.datetime(2026, 12, 24, 4, 0, tzinfo=datetime.UTC)
    stop_reasons.record("plan", "delegate", ("agy", "gemini", "low"), "401", now=now, state_root=tmp_path)
    stop_reasons.record_guard_block(now.timestamp(), now.timestamp() + 600, "保護", state_root=tmp_path)
    later = now + datetime.timedelta(days=1)
    stop_reasons.record("plan", "delegate", ("agy", "other", "low"), "401", now=later, state_root=tmp_path)
    with usage_observation.allocation_database(tmp_path, write=False) as db:
        assert db is not None
        assert [row["kind"] for row in db.execute("SELECT kind FROM stop_reasons ORDER BY kind")] == [
            "candidate",
            "weekly_guard",
        ]


def test_unreadable_database_does_not_stop_a_launch(tmp_path: pathlib.Path) -> None:
    (tmp_path / "usage-observations.sqlite3").write_text("壊れたDB", encoding="utf-8")
    now = datetime.datetime.now(datetime.UTC)
    assert not stop_reasons.load("plan", "delegate", now=now, state_root=tmp_path)


def _stop(connection: str = stop_reasons.SUBSCRIPTION, **changes: Any) -> stop_reasons.ConnectionStop:
    return stop_reasons.ConnectionStop("claude", connection, "usage_limit:seven_day", 2000.0, 1000.0)._replace(**changes)


def test_connection_stops_keep_the_later_deadline_and_the_newer_rejection(tmp_path: pathlib.Path) -> None:
    for stop in (_stop(), _stop(until=1500.0, recorded_at=1100.0), _stop(stop_reasons.PAYG), _stop(waits=True)):
        stop_reasons.record_connection("orchestrate", stop, state_root=tmp_path)
    found = stop_reasons.connection_stops("orchestrate", now=1200.0, state_root=tmp_path)
    assert found == [_stop(recorded_at=1100.0), _stop(stop_reasons.PAYG), _stop(waits=True)]
    assert found[0].limit_type == "seven_day"
    assert not stop_reasons.connection_stops("execute", now=1200.0, state_root=tmp_path), "ほかの工程の起動は止めない"
    assert not stop_reasons.connection_stops("orchestrate", now=2000.0, state_root=tmp_path)
    assert not stop_reasons.load(
        "orchestrate", "delegate", now=datetime.datetime.fromtimestamp(1200, datetime.UTC), state_root=tmp_path
    )


def test_clearing_connection_stops_leaves_other_engines_and_connections(tmp_path: pathlib.Path) -> None:
    kept = [_stop(stop_reasons.PAYG), _stop(engine="codex")]
    for stop in (_stop(), *kept):
        stop_reasons.record_connection("orchestrate", stop, state_root=tmp_path)
    stop_reasons.clear_connections("orchestrate", "claude", [stop_reasons.SUBSCRIPTION], now=1200.0, state_root=tmp_path)
    assert stop_reasons.connection_stops("orchestrate", now=1200.0, state_root=tmp_path) == kept


def test_processes_started_before_the_update_can_still_record_candidates(tmp_path: pathlib.Path) -> None:
    stop_reasons.record_connection("orchestrate", _stop(), state_root=tmp_path)
    with usage_observation.allocation_database(tmp_path, write=True) as db:
        assert db is not None
        row = ("candidate", "codex", "terra", "medium", "execute", "delegate", None, "401", 1000.0, 2000.0)
        db.execute("INSERT INTO stop_reasons VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
