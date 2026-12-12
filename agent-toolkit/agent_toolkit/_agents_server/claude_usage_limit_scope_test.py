"""設定`claude_usage_limit_wait`の範囲外の利用上限で保留しないことを検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._agents_server import claude_stream, claude_turns, configured_model, result_projection, resume_waits, state
from agent_toolkit._atk import claude_connection
from agent_toolkit._common import quota_failure, state_paths
from agent_toolkit._common.claude_usage_limit import UsageLimitState
from agent_toolkit._testing import quota_failure_samples as samples
from agent_toolkit._testing.agents_server_support import _rate_limit_event

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def _only_subscription(*_args: object, **_kwargs: object) -> claude_connection.Candidates:
    return claude_connection.Candidates((claude_connection.Connection("subscription"),))


def _session(tmp_path: pathlib.Path, connection: str | None, limit_type: str) -> state.SessionState:
    assert pathlib.Path.home().is_relative_to(tmp_path) and state_paths.state_dir().is_relative_to(tmp_path)
    session = state.SessionState("limited", str(tmp_path), engine="claude", claude_connection=connection)
    session.availability_checked = True
    session.usage_limit = UsageLimitState("rejected", limit_type, None)
    return session


@pytest.mark.parametrize("connection", [None, "subscription"], ids=["inherit", "only-subscription"])
def test_weekly_limit_outside_the_five_hour_setting_fails_instead_of_holding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, connection: str | None
) -> None:
    """`five-hour`の設定で週次の上限に当たった担当は、後続の接続が無くても保留せず失敗で終わる。  pyfltr: allow-comment"""
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_USAGE_LIMIT_WAIT", "five-hour")
    monkeypatch.setattr(claude_connection, "candidates", _only_subscription)
    session = _session(tmp_path, connection, "seven_day")
    result = {"status": "failed", "error": {"message": "limit"}, "agent_message": ""}

    assert not resume_waits.begin_usage_limit_wait(session, result)
    assert session.usage_limit_resume_at is None
    assert resume_waits.OUTSIDE_WAIT_SETTING_KEY not in result["error"]
    assert "待つ範囲の外" in result["error"]["message"]
    assert result["error"]["usageLimit"]["type"] == "seven_day"


@pytest.mark.asyncio
@pytest.mark.parametrize("connection", [None, "subscription"], ids=["inherit", "only-subscription"])
async def test_five_hour_limit_inside_the_setting_keeps_waiting_on_the_same_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, connection: str | None
) -> None:
    """設定の範囲内の上限は、従来どおり解除まで同じ担当で保留する。  pyfltr: allow-comment"""
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_USAGE_LIMIT_WAIT", "five-hour")
    monkeypatch.setattr(claude_connection, "candidates", _only_subscription)
    session = _session(tmp_path, connection, "five_hour")
    result = {"status": "failed", "error": {"message": "limit"}, "agent_message": ""}

    assert resume_waits.begin_usage_limit_wait(session, result)
    assert resume_waits.OUTSIDE_WAIT_SETTING_KEY not in result["error"]
    assert session.api_error is not None and session.api_error["type"] == resume_waits.USAGE_LIMIT_ERROR_TYPE


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_arrives_after_retry", [False, True])
async def test_out_of_range_limit_during_the_cli_retry_ends_the_turn_as_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, limit_arrives_after_retry: bool
) -> None:
    """下位CLIのturn内の再試行の途中で範囲外の上限と分かれば、再試行を終えてturnを失敗で確定する。  pyfltr: allow-comment"""
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_USAGE_LIMIT_WAIT", "five-hour")
    monkeypatch.setattr(claude_connection, "candidates", _only_subscription)
    session = _session(tmp_path, None, "seven_day")

    if limit_arrives_after_retry:
        session.usage_limit = None
        session.record_api_error("rate_limit_error", 429)

    with pytest.raises(configured_model.ConfiguredModelChanged) as raised:
        if limit_arrives_after_retry:
            await claude_stream._consume_rate_limit(_rate_limit_event("rejected", "seven_day"), session)
        else:
            await claude_stream._apply_api_retry(
                session, {"error_status": 429, "attempt": 1, "max_retries": 10, "retry_delay_ms": 1000}, state.utc_now()
            )
    assert resume_waits.OUTSIDE_WAIT_SETTING_KEY not in raised.value.error
    assert session.usage_limit_resume_at is None
    claude_turns.ClaudeTurns._record_failure(session, raised.value)
    result = result_projection.public_result(session.public_status(include_result=True))
    assert result["status"] == "failed"
    assert result["error"]["usageLimit"]["type"] == "seven_day"
    assert resume_waits.OUTSIDE_WAIT_SETTING_KEY not in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prior_credit_failure", "other_candidate"),
    [(False, True), (True, True), (True, False)],
    ids=["single-failure", "compound-handoff", "compound-payg"],
)
async def test_out_of_range_limit_ends_cli_retry_without_skipping_to_payg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, prior_credit_failure: bool, other_candidate: bool
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_USAGE_LIMIT_WAIT", "five-hour")
    kinds = ("credits", "subscription", "payg") if prior_credit_failure else ("subscription", "payg")
    choices = claude_connection.Candidates(tuple(claude_connection.Connection(kind) for kind in kinds))
    monkeypatch.setattr(claude_connection, "candidates", lambda *_args, **_kwargs: choices)
    monkeypatch.setattr(configured_model, "has_other_pass1_candidate", lambda _session: other_candidate)
    session = _session(tmp_path, kinds[0], "seven_day")
    if prior_credit_failure:
        credit_failure = {"status": "failed", "error": {"message": samples.CREDIT_SHORTAGE_MESSAGE, "apiErrorStatus": 400}}
        assert resume_waits.begin_usage_limit_wait(session, credit_failure)
        assert session.claude_connection == "subscription" and session.claude_api_resume_pending
        session.clear_hold()

    if not other_candidate:
        await claude_stream._apply_api_retry(session, {"error_status": 429}, state.utc_now())
        assert session.claude_connection == "payg" and session.claude_api_resume_pending
        return

    with pytest.raises(configured_model.ConfiguredModelChanged) as raised:
        await claude_stream._apply_api_retry(session, {"error_status": 429}, state.utc_now())
    claude_turns.ClaudeTurns._record_failure(session, raised.value)
    result = result_projection.public_result(session.public_status(include_result=True))
    assert result["status"] == "failed"
    error = result["error"]
    assert error["usageLimit"]["type"] == "seven_day"
    assert "従量課金へ移らず終了する" in error["message"] and "handoff_from" in error["message"]
    assert session.claude_connection == "subscription"
    assert not session.claude_api_resume_pending and session.usage_limit_resume_at is None
    if prior_credit_failure:
        assert set(error["connectionFailures"]) == {"credits", "subscription"}
        failure = quota_failure.classify(error, engine="claude")
        assert failure is not None
        assert {key: (value.reason, value.waits) for key, value in failure.connections.items()} == {
            "credits": (quota_failure.CREDIT_SHORTAGE, False),
            "subscription": (quota_failure.USAGE_LIMIT, False),
        }
    else:
        assert "connectionFailures" not in error and quota_failure.CONNECTION_DETAILS_KEY not in error


@pytest.mark.parametrize(
    ("guard", "percent", "override", "other", "budget", "expected"),
    [
        ("true", 91, None, False, "50", "payg"),
        ("true", 91, None, True, "50", None),
        ("true", 91, None, False, "0", None),
        ("true", 90, None, False, "50", "subscription"),
        ("true", 89, None, False, "50", "subscription"),
        ("false", 91, None, False, "50", "subscription"),
        ("true", 91, "着手済みのレビュー", False, "50", "subscription"),
    ],
)
def test_credit_shortage_respects_subscription_guard(
    tmp_path, monkeypatch, guard, percent, override, other, budget, expected
) -> None:
    from agent_toolkit._agents_server import manager_start
    from agent_toolkit._atk import config
    from agent_toolkit._common import claude_quota_guard, usage_forecast

    config.save_mutable_settings(
        {
            "claude_credits_env": "ANTHROPIC_API_KEY=credit-test",
            "claude_payg_env": "ANTHROPIC_API_KEY=payg-test",
            "claude_payg_weekly_budget_usd": budget,
        }
    )
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_a, **_kw: True)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_GUARD", guard)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_MARGIN_PERCENT", "10")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "claude:sonnet/high" + (",codex:gpt-6-sol/high" if other else ""))
    prediction = usage_forecast.Forecast("sufficient", percent=percent)
    monkeypatch.setattr(claude_quota_guard, "observed", lambda: ({}, prediction))
    session = state.SessionState("credits", str(tmp_path), model_type="execute", engine="claude", claude_connection="credits")
    result = {"status": "failed", "error": {"message": samples.CREDIT_SHORTAGE_MESSAGE, "apiErrorStatus": 400}}
    with manager_start.CLAUDE_QUOTA_OVERRIDE.set(override):
        manager_start.check_claude_quota("execute")
        assert resume_waits.begin_usage_limit_wait(session, result) is (expected is not None)
    assert session.claude_connection == (expected or "credits")
    assert session.claude_api_resume_pending is (expected is not None)
    assert set(session.claude_connection_failures) == {"credits"}
