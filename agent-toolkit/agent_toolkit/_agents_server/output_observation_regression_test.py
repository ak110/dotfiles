import json
from pathlib import Path

import pytest

from agent_toolkit._agents_server import antigravity, api_credits, session_handoff, session_state, state_resume
from agent_toolkit._atk import claude_connection
from agent_toolkit._common import env_values, runtime_environment, session_registry


@pytest.mark.asyncio
async def test_resumed_turn_detects_payment_failure_despite_prior_output(tmp_path: Path) -> None:
    old = state_resume.SessionResumeState(
        "synthetic-resumed-402", str(tmp_path), None, None, "agy", turn_seq=1, model_output_observed=True
    )
    resumed = session_state.SessionState(old.session_id, old.cwd, engine="agy", turn_seq=2)
    session_registry.LaunchInfo.of(old).apply_to(resumed)
    assert resumed.model_output_observed
    resumed.gemini_connection = "credits"
    resumed.agent_message = "⚠ HTTP 402 Payment Required"
    async with antigravity.AntigravityManager() as manager:
        with pytest.raises(antigravity.DelegateBackendError, match="HTTP 402"):
            await manager.process_event(resumed, {"result": {}})


@pytest.mark.asyncio
async def test_payment_notice_after_current_turn_output_stays_normal(tmp_path: Path) -> None:
    active = session_state.SessionState("synthetic-current-output", str(tmp_path), engine="agy", turn_seq=2)
    active.gemini_connection = "credits"
    active.observe_model_output()
    active.agent_message = "⚠ HTTP 402 Payment Required"
    async with antigravity.AntigravityManager() as manager:
        assert await manager.process_event(active, {"result": {"stopReason": "end_turn"}})


def test_prior_output_preserves_work_and_handoff(tmp_path: Path) -> None:
    retained = state_resume.SessionResumeState(
        "synthetic-handoff-output",
        str(tmp_path),
        None,
        None,
        "agy",
        turn_seq=1,
        status="failed",
        terminal_error='{"message":"起動時と区別する合成失敗"}',
        model_output_observed=True,
    )
    resumed = session_state.SessionState(retained.session_id, retained.cwd, engine="agy", turn_seq=1)
    assert not resumed.has_started_work
    session_registry.LaunchInfo.of(retained).apply_to(resumed)
    assert resumed.has_started_work
    assert session_handoff.availability_reason(retained) is None
    without_output = state_resume.SessionResumeState(
        "synthetic-handoff-no-output",
        str(tmp_path),
        None,
        None,
        "agy",
        turn_seq=1,
        status="failed",
        terminal_error='{"message":"合成の起動失敗"}',
    )
    assert session_handoff.availability_reason(without_output) == "合成の起動失敗"


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ("tool_call", "agent_thought_chunk"))
async def test_silent_output_event_reaches_existing_registry(tmp_path: Path, event: str) -> None:
    session = session_state.SessionState(
        f"synthetic-observation-{event}", str(tmp_path), engine="agy", status="running", publish_registry=True
    )
    await session.publish_registration_async()
    before = session_registry.resolve(session.session_id).resume_info
    assert before is not None and before.launch_info is not None and not before.launch_info.model_output_observed
    async with antigravity.AntigravityManager() as manager:
        await manager.process_event(
            session,
            {
                "method": "session/update",
                "params": {"sessionId": session.session_id, "update": {"sessionUpdate": event}},
            },
        )
        await session.drain_registration()
    after = session_registry.resolve(session.session_id).resume_info
    assert (
        session.model_output_observed
        and after is not None
        and after.launch_info is not None
        and after.launch_info.model_output_observed
    )


@pytest.mark.parametrize("setting", ("same", "changed", "unavailable"))
def test_same_caller_credit_order_uses_current_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str) -> None:
    monkeypatch.setattr(api_credits, "_save_shortage", lambda *_args: None)
    config = tmp_path / "config.json"
    key = "claude_credits_env"
    config.write_text(json.dumps({key: "ANTHROPIC_API_KEY=synthetic-a"}), encoding="utf-8")
    reference = env_values.reference(config, key)
    source = api_credits.credit_source(reference)
    assert source is not None
    credits = claude_connection.Connection("credits", reference, ())
    subscription = claude_connection.Connection("subscription")
    caller = runtime_environment.CallerContext({}, tmp_path)
    api_credits.clear()
    try:
        with runtime_environment.bind(caller):
            api_credits.record_shortage("claude", now=1.0, source=source)
            assert api_credits.shortage_active("claude", now=2.0)
            if setting == "changed":
                config.write_text(json.dumps({key: "ANTHROPIC_API_KEY=synthetic-b"}), encoding="utf-8")
            if setting == "unavailable":
                config.write_text("{}", encoding="utf-8")
            assert api_credits.shortage_active("claude", now=2.0)
            choices = api_credits.order((credits, subscription), lambda choice: choice.kind, engine="claude", now=2.0)
    finally:
        api_credits.clear()
    assert choices == ((subscription, credits) if setting == "same" else (credits, subscription))
