from __future__ import annotations

import pathlib
import time

import pytest

from agent_toolkit._agents_server import claude_stream, launch_admission, resume_waits, state
from agent_toolkit._atk import claude_connection
from agent_toolkit._common import state_paths
from agent_toolkit._common.claude_usage_limit import UsageLimitState
from agent_toolkit._testing import manager_conversation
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


@pytest.mark.asyncio
@pytest.mark.parametrize("connection", [None, "subscription"])
@pytest.mark.parametrize("kind", ["five_hour", "seven_day", "seven_day_sonnet", "seven_day_opus"])
async def test_wait_without_alternative(monkeypatch, tmp_path, connection, kind):
    monkeypatch.setattr(claude_connection, "candidates", _only_subscription)
    session = _session(tmp_path, connection, kind)
    assert resume_waits.begin_usage_limit_wait(session, {"status": "failed", "error": {"message": "limit"}})
    assert session.usage_limit_resume_at is not None and session.claude_connection == connection


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_arrives_after_retry", [False, True])
async def test_weekly_limit_during_cli_retry(monkeypatch, tmp_path, limit_arrives_after_retry):
    monkeypatch.setattr(claude_connection, "candidates", _only_subscription)
    session = _session(tmp_path, None, "seven_day")
    if limit_arrives_after_retry:
        session.usage_limit = None
        session.record_api_error("rate_limit_error", 429)
        await claude_stream._consume_rate_limit(_rate_limit_event("rejected", "seven_day"), session)
    else:
        await claude_stream._apply_api_retry(session, {"error_status": 429}, state.local_now())
    assert session.usage_limit_resume_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["five_hour", "seven_day"])
async def test_retry_same_claude_before_wait(monkeypatch, tmp_path, kind):
    choices = claude_connection.Candidates(tuple(claude_connection.Connection(k) for k in ("subscription", "credits")))
    monkeypatch.setattr(claude_connection, "candidates", lambda *_args, **_kwargs: choices)
    session = _session(tmp_path, "subscription", kind)
    await claude_stream._apply_api_retry(session, {"error_status": 429}, state.local_now())
    assert session.claude_connection == "credits" and session.claude_api_resume_pending
    session.clear_hold()
    session.usage_limit = None
    failure = {"status": "failed", "error": {"message": samples.CREDIT_SHORTAGE_MESSAGE, "apiErrorStatus": 400}}
    assert resume_waits.begin_usage_limit_wait(session, failure)
    assert session.claude_connection == "subscription" and session.usage_limit_resume_at is not None
    assert session.usage_limit is not None and session.usage_limit.limit_type == kind


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize(
    ("process_loop", "reserve", "percent", "override", "other", "budget", "expected"),
    [
        # 対話からの作業と、着手済みの作業を仕上げる起動は、  pyfltr: allow-comment
        # 使用率が経過の割合を超えてもサブスクリプションへ移る。  pyfltr: allow-comment
        (False, 10, 55.6, None, False, "0", "subscription"),
        (True, 10, 55.6, "着手済みのレビュー", False, "0", "subscription"),
        # process-loopの新しい作業は、最初の応答より前のクレジットの失敗の後も  pyfltr: allow-comment
        # サブスクリプションへ移らない。  pyfltr: allow-comment
        # 工程にほかのエンジンがあることも、期間配分の`reserve_percent`がnullであることも、例外にしない。  pyfltr: allow-comment
        (True, 10, 55.6, None, False, "0", None),
        (True, 10, 55.6, None, True, "0", None),
        (True, None, 55.6, None, False, "0", None),
        # 従量課金の週予算が残る間と、使用率が経過の割合（50%）以下の間は止めない。  pyfltr: allow-comment
        (True, 10, 55.6, None, False, "50", "subscription"),
        (True, 10, 49.9, None, False, "0", "subscription"),
    ],
)
def test_credit_shortage_respects_subscription_guard(
    tmp_path, monkeypatch, process_loop, reserve, percent, override, other, budget, expected
) -> None:
    from agent_toolkit._agents_server import managed_interrupt, manager_start
    from agent_toolkit._atk import config, usage_refresh
    from agent_toolkit._common import usage_settings
    from agent_toolkit._testing import limit_policies

    config.save_mutable_settings(
        {
            "claude_credits_env": "ANTHROPIC_API_KEY=credit-test",
            "claude_payg_env": "ANTHROPIC_API_KEY=payg-test",
            "claude_payg_weekly_budget_usd": budget,
        }
    )
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(managed_interrupt, "launched_by_supervisor", lambda _caller, **_kwargs: process_loop)
    limit_policies.use(monkeypatch, "claude", reserve_percent=reserve)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "claude:sonnet/high" + (",codex:gpt-6-sol/high" if other else ""))
    # 週の半分の経過では、使用率が50%を超えると次回リセットより前に尽きる見込みになる。  # pyfltr: allow-comment
    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    usage_settings.record_metadata("claude", {"account": "guard-test", "contract": "max"})
    weekly = {"kind": "weekly_all", "percent": percent, "resets_at": now + 7 * 86400 // 2}
    usage_refresh.record_claude_report({"rate_limits": {"limits": [weekly]}}, contract="max")
    session = state.SessionState("credits", str(tmp_path), model_type="execute", engine="claude", claude_connection="credits")
    result = {"status": "failed", "error": {"message": samples.CREDIT_SHORTAGE_MESSAGE, "apiErrorStatus": 400}}
    with manager_start.CLAUDE_QUOTA_OVERRIDE.set(override):
        session.claude_quota_new_work = manager_start.quota_new_work("caller-session")
        # 残高のあるクレジットが先頭なら、起動は止めない。  pyfltr: allow-comment
        launch_admission.check_claude_quota("execute", new_work=session.claude_quota_new_work)
    assert resume_waits.begin_usage_limit_wait(session, result) is (expected is not None)
    assert session.claude_connection == (expected or "credits")
    assert session.claude_api_resume_pending is (expected is not None)
    assert set(session.claude_connection_failures) == {"credits"}


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["credits", "subscription"])
@pytest.mark.parametrize("allowed", [True, False])
async def test_wait_explains_connections_and_uses_available_payg(tmp_path, monkeypatch, first, allowed):
    from agent_toolkit._agents_server import configured_model, manager

    kinds: list[claude_connection.ConnectionKind] = ["credits", "subscription"]
    if allowed:
        kinds.append("payg")
    choices = claude_connection.Candidates(
        tuple(claude_connection.Connection(k) for k in kinds), () if allowed else ("payg: 週予算に到達",)
    )
    monkeypatch.setattr(claude_connection, "candidates", lambda *_a, **_kw: choices)
    monkeypatch.setattr(configured_model, "has_other_pass1_candidate", lambda _: True)
    monkeypatch.setattr(configured_model, "claude_quota_block", lambda **_: None)
    session = _session(tmp_path, first, "five_hour")
    for expected in (first, "credits" if first == "subscription" else "subscription"):
        assert session.claude_connection == expected
        session.clear_hold()
        session.usage_limit = UsageLimitState("rejected", "five_hour", None) if expected == "subscription" else None
        message = samples.CREDIT_SHORTAGE_MESSAGE if expected == "credits" else "limit"
        assert resume_waits.begin_usage_limit_wait(session, {"status": "failed", "error": {"message": message}})
    if allowed:
        assert session.claude_connection == "payg" and session.claude_api_resume_pending
        return
    assert session.usage_limit_resume_at is not None
    async with manager.AgentsServerManager() as service:
        service.sessions[session.session_id] = session
        public = (await manager_conversation.show(service, session.session_id))["api_error"]
        [listed] = (await manager_conversation.listed(service))["sessions"]
        assert listed["api_error"] == public
    assert public["payg_reason"] == "payg: 週予算に到達"
    assert public["connection_failures"]["credits"]["reason"] == "api_credits"
    assert public["connection_failures"]["subscription"] == {"reason": "usage_limit", "limitType": "five_hour"}
    assert samples.CREDIT_SHORTAGE_MESSAGE not in str(public)


def test_credit_shortage_reports_preferred_alternative(tmp_path, monkeypatch):
    from agent_toolkit._agents_server import configured_model

    choices = claude_connection.Candidates(tuple(claude_connection.Connection(k) for k in ("credits", "subscription", "payg")))
    monkeypatch.setattr(claude_connection, "candidates", lambda *_a, **_kw: choices)
    monkeypatch.setattr(configured_model, "has_other_pass1_candidate", lambda _: True)
    monkeypatch.setattr(launch_admission, "claude_subscription_block", lambda *_a, **_kw: "週次保護")
    session = _session(tmp_path, "credits", "five_hour")
    session.usage_limit = None
    result = {"status": "failed", "error": {"message": samples.CREDIT_SHORTAGE_MESSAGE}}
    assert not resume_waits.begin_usage_limit_wait(session, result)
    assert "従量課金なしで起動できる別候補" in result["error"]["message"]
    assert not session.claude_api_resume_pending
