from __future__ import annotations

import time

import pytest

from agent_toolkit._agents_server import resume_waits, state, turn_state
from agent_toolkit._atk import usage_refresh
from agent_toolkit._common import usage_observation, usage_settings


@pytest.mark.parametrize("finished", [False, True])
def test_finalize_normal_body_keeps_unobserved_child_at_idle_or_eof(finished: bool) -> None:
    parent = state.SessionState("parent-1", "/fixture")
    children = parent.terminal_child_session_ids if finished else parent.live_child_session_ids
    children.add("child-1")
    parent.cli_turn_state = "idle" if finished else "running"
    parent.hold_result(turn_state.BackgroundWait({"status": "completed", "agent_message": "完了", "error": None}, None))

    resume_waits.finalize_pending_result(parent, touch=False)

    assert parent.agent_message == "完了"
    assert parent.error == {"unobservedSessions": ["child-1"]}
    assert not parent.live_child_session_ids and not parent.terminal_child_session_ids


@pytest.mark.parametrize("keep_resume_chain", [False, True])
def test_finalize_pending_result_records_remaining_wait_targets_and_keeps_error(keep_resume_chain: bool) -> None:
    session = state.SessionState("parent-1", "/tmp")
    session.hold_result(
        turn_state.BackgroundWait(
            {
                "status": "completed",
                "agent_message": "待機中: task-1",
                "error": {"message": "既存の失敗", "unobservedSessions": ["child-0"]},
            },
            None,
        )
    )
    session.live_tasks["task-1"] = state.LiveTask("local_bash", "CIの完了待ち", "2026-10-06T05:59:06Z")
    session.live_child_session_ids.add("child-1")
    for _ in range(2):
        session.advance_overload_retry()
    for _ in range(3):
        session.advance_usage_limit_retry()
    overload_first_at = session.overload_first_at
    usage_limit_first_at = session.usage_limit_first_at
    assert overload_first_at and usage_limit_first_at

    resume_waits.finalize_pending_result(
        session, touch=False, keep_resume_chain=keep_resume_chain, unobserved_sessions={"child-2"}
    )

    if keep_resume_chain:
        assert session.overload_resume_count == 2 and session.overload_first_at == overload_first_at
        assert session.usage_limit_wait_count == 3 and session.usage_limit_first_at == usage_limit_first_at
        assert session.error == {"message": "既存の失敗", "unobservedSessions": ["child-0"]}
    else:
        assert session.overload_resume_count == 0 and session.overload_first_at is None
        assert session.usage_limit_wait_count == 0 and session.usage_limit_first_at is None
        assert session.error == {
            "message": "既存の失敗",
            "unobservedSessions": ["child-0", "child-1", "child-2"],
            "unfinishedBackgroundTasks": ["task-1"],
            "heldResultFinalized": True,
        }


@pytest.mark.parametrize("clear_overload", [True, False])
@pytest.mark.parametrize("hold_kind", ["overload", "usage_limit", "background"])
def test_clearing_wait_only_removes_the_matching_reason(clear_overload: bool, hold_kind: str) -> None:
    result = {"status": "failed", "agent_message": "待機", "error": None}
    holds: dict[str, turn_state.ResultHold] = {
        "overload": turn_state.OverloadWait(result, 10.0),
        "usage_limit": turn_state.UsageLimitWait(result, 20.0),
        "background": turn_state.BackgroundWait(result, None),
    }
    hold = holds[hold_kind]
    session = state.SessionState("parent", "/work", hold=hold)
    for _ in range(2):
        session.advance_overload_retry()
    for _ in range(3):
        session.advance_usage_limit_retry()

    if clear_overload:
        resume_waits.clear_overload_resume(session)
    else:
        resume_waits.clear_usage_limit_wait(session)

    expected_clear = hold_kind == ("overload" if clear_overload else "usage_limit")
    assert session.hold is (None if expected_clear else hold)
    assert session.overload_resume_count == (0 if clear_overload else 2)
    assert session.usage_limit_wait_count == (3 if clear_overload else 0)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize(
    ("limit_type", "row", "account", "observed_offset", "expected"),
    [
        (
            "seven_day_opus",
            {"kind": "weekly_scoped", "percent": 20, "scope": {"model": {"display_name": "Opus 5"}}},
            None,
            1,
            True,
        ),
        (
            "seven_day_sonnet",
            {"kind": "weekly_scoped", "percent": 20, "scope": {"model": {"display_name": "Sonnet 5"}}},
            None,
            1,
            True,
        ),
        (
            "seven_day_opus",
            {"kind": "weekly_scoped", "percent": 20, "scope": {"model": {"display_name": "Sonnet 5"}}},
            None,
            1,
            False,
        ),
        ("seven_day", {"kind": "weekly_all", "percent": 20}, None, 1, True),
        ("seven_day", {"kind": "weekly_all", "percent": 100}, None, 1, False),
        ("seven_day", {"kind": "weekly_all", "percent": 99}, None, 1, False),
        ("seven_day", {"kind": "weekly_all"}, None, 1, False),
        ("seven_day", {"kind": "weekly_all", "percent": 20}, "other-account", 1, False),
        ("seven_day", {"kind": "weekly_all", "percent": 20}, None, -1, False),
        ("five_hour", {"kind": "session", "percent": 20}, None, 1, True),
    ],
)
def test_usage_recovery_requires_a_newer_measured_window_of_the_same_limit(
    limit_type: str, row: dict[str, object], account: str | None, observed_offset: int, expected: bool, monkeypatch
) -> None:
    monkeypatch.setattr(usage_settings, "read_metadata", lambda _engine: {"account": "fixture", "contract": "max"})
    usage_refresh.record_claude_report({"rate_limits": {"limits": [row]}}, account=account or "fixture", contract="max")
    observed = max(window["observed_at"] for window in usage_observation.latest_windows("claude", account or "fixture"))
    assert resume_waits.usage_recovered(limit_type, observed - observed_offset) is expected


@pytest.mark.usefixtures("agents_server_isolation")
def test_usage_recovery_ignores_a_rejected_window(monkeypatch) -> None:
    monkeypatch.setattr(usage_settings, "read_metadata", lambda _engine: {"account": "fixture", "contract": "max"})
    usage_refresh.record_claude_event(
        {"status": "rejected", "rateLimitType": "seven_day", "utilization": 0.5, "resetsAt": 2000000000}
    )
    assert not resume_waits.usage_recovered("seven_day", 0.0)


@pytest.mark.usefixtures("agents_server_isolation")
def test_usage_recovery_is_not_hidden_by_a_later_notice_without_usage(monkeypatch) -> None:
    monkeypatch.setattr(usage_settings, "read_metadata", lambda _engine: {"account": "fixture", "contract": "max"})
    rows = [{"kind": "session", "percent": 0}]
    usage_refresh.record_claude_report({"rate_limits": {"limits": rows}}, account="fixture", contract="max")
    usage_refresh.record_claude_event({"status": "allowed", "rateLimitType": "five_hour", "resetsAt": 2000000000})
    assert resume_waits.usage_recovered("five_hour", 0.0)
    usage_refresh.record_claude_event({"status": "rejected", "rateLimitType": "five_hour", "resetsAt": 2000000000})
    assert not resume_waits.usage_recovered("five_hour", 0.0)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize(
    ("weekly", "session", "offset", "expected"),
    [
        (0, 0, 1, True),
        (0, None, 1, True),
        (0, 100, 1, False),
        (100, 0, 1, False),
        (99, 0, 1, False),
        (None, 0, 1, False),
        (0, 0, -1, False),
    ],
)
def test_usage_recovery_of_an_unknown_limit_needs_both_windows(
    weekly: int | None, session: int | None, offset: int, expected: bool, monkeypatch
) -> None:
    monkeypatch.setattr(usage_settings, "read_metadata", lambda _engine: {"account": "fixture", "contract": "max"})
    values = {"weekly_all": weekly, "session": session}
    rows = [{"kind": kind, "percent": used} for kind, used in values.items() if used is not None]
    usage_refresh.record_claude_report({"rate_limits": {"limits": rows}}, account="fixture", contract="max")
    observed = max(window["observed_at"] for window in usage_observation.latest_windows("claude", "fixture"))
    assert resume_waits.usage_recovered(None, observed - offset) is expected
    assert (resume_waits.usage_observed_at(None) is None) is (weekly is None)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize(
    ("observed", "resets", "expected"), [(-600, 3600, False), (-10, 3600, True), (-600, -60, True)], ids=["old", "new", "reset"]
)
def test_unknown_limit_ignores_session_usage_seen_before_the_wait(monkeypatch, observed, resets, expected) -> None:
    now = time.time()
    windows = {
        "five_hour": {"used_percent": 20.0, "observed_at": now + observed, "resets_at": now + resets},
        "seven_day": {"used_percent": 50.0, "observed_at": now - 10, "resets_at": now + 86400},
    }
    monkeypatch.setattr(resume_waits, "_latest_window", windows.get)
    assert resume_waits.usage_recovered(None, now - 300) is expected
