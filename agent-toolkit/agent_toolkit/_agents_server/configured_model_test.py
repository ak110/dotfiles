import datetime
import io
import logging
import time

import pytest

from agent_toolkit._agents_server import configured_model, engine_availability, state
from agent_toolkit._atk import claude_connection, config, usage_refresh
from agent_toolkit._common import stop_reasons, usage_settings

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")


@pytest.mark.asyncio
async def test_config_resolution_failure_keeps_limit_path_and_reports_next_action(monkeypatch, tmp_path):

    def fail(_model_type, **_kwargs):
        raise ValueError("候補の書式が不正")

    monkeypatch.setattr(configured_model.config, "parse_unresolved_model_candidates", fail)
    session = state.SessionState("unchanged", str(tmp_path), engine="claude", model="before", model_type="chores")
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    logger = logging.getLogger("agent-toolkit.agents-server.configured-model")
    logger.addHandler(handler)
    try:
        assert await configured_model.changed_model_error(session) is None
    finally:
        logger.removeHandler(handler)
        handler.close()
    message = output.getvalue()
    assert "候補の書式が不正" in message
    assert "atk config usage" in message and "chores" in message and "修正してください" in message
    assert session.model == "before" and session.error is None


def _record_codex_reserve(percent: float) -> None:
    now = time.time()
    usage_refresh.record_codex(
        {
            "rateLimits": {
                "limitId": "codex",
                "planType": "promax",
                "secondary": {"usedPercent": percent, "windowDurationMins": 10080, "resetsAt": int(now) + 86400},
            }
        },
        account="reserve-test",
        contract="promax",
        observed_at=now,
    )


def _record_claude_weekly(percent: float) -> None:
    now = int(time.time())
    usage_settings.record_metadata("claude", {"account": "guard-test", "contract": "max"})
    usage_refresh.record_claude_report(
        {
            "rate_limits": {
                "limits": [
                    {"kind": "session", "percent": 10.0, "resets_at": now + 3600},
                    {"kind": "weekly_all", "percent": percent, "resets_at": now + 86400},
                ]
            }
        },
        contract="max",
    )


@pytest.mark.parametrize(
    ("stage", "codex_percent", "claude_weekly", "engine", "model", "changed"),
    [
        ("codex:gpt-test/medium,claude:opus/medium", 100.0, 10.0, "claude", "opus", False),
        ("claude:opus/medium,codex:gpt-test/medium", 10.0, 100.0, "claude", "opus", False),
        ("codex:gpt-test/medium,claude:opus/medium", 100.0, 10.0, "codex", "gpt-test", False),
        ("codex:gpt-test/medium,claude:opus/medium", 10.0, 10.0, "claude", "opus", True),
        ("claude:after/medium,codex:gpt-test/medium", 10.0, 100.0, "claude", "before", True),
        ("claude:opus/medium,codex:gpt-test/medium", 10.0, 100.0, "codex", "gpt-test", False),
        ("claude:opus/medium,codex:gpt-test/medium", 10.0, 10.0, "codex", "gpt-test", True),
    ],
)
@pytest.mark.asyncio
async def test_limit_hands_off_only_to_a_candidate_that_can_start_first(
    monkeypatch, tmp_path, stage, codex_percent, claude_weekly, engine, model, changed
):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", stage)
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates((claude_connection.Connection("subscription"),)),
    )
    _record_codex_reserve(codex_percent)
    _record_claude_weekly(claude_weekly)
    session = state.SessionState("limited", str(tmp_path), engine=engine, model=model, model_type="review")

    error = await configured_model.changed_model_error(session)

    assert (error is not None and error["configuredModelChanged"] is True) is changed


@pytest.mark.parametrize("launch_kind", ["explore", "shell"])
@pytest.mark.asyncio
async def test_limit_and_credit_fallback_use_stops_for_the_session_kind(tmp_path, launch_kind):
    config.save_mutable_settings({"review_models": "codex:gpt-test/medium,claude:opus/medium"})
    _record_codex_reserve(10.0)
    session = state.SessionState(
        "limited", str(tmp_path), engine="claude", model="opus", model_type="review", launch_kind=launch_kind
    )
    candidate = ("codex", "gpt-test", "medium")
    now = datetime.datetime.now(datetime.UTC)
    stop_reasons.record("review", "delegate", candidate, "unavailable", now=now)
    assert await configured_model.changed_model_error(session) is not None
    assert configured_model.has_other_pass1_candidate(session)

    stop_reasons.record("review", launch_kind, candidate, "unavailable", now=now)
    assert await configured_model.changed_model_error(session) is None
    assert not configured_model.has_other_pass1_candidate(session)


@pytest.mark.parametrize("catalog_failure", [False, True])
@pytest.mark.asyncio
async def test_limit_skips_unresolvable_codex_family_and_judges_remaining(monkeypatch, tmp_path, catalog_failure):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", "codex:sol/medium,claude:after/medium")

    async def list_models(**_kwargs):
        if catalog_failure:
            raise ValueError("Codex App Serverを起動できません: 合成の失敗")
        return [{"model": "gpt-6-terra", "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}]

    monkeypatch.setattr(configured_model.codex_models, "list_models_from_app_server", list_models)
    session = state.SessionState("limited", str(tmp_path), engine="claude", model="before", model_type="review")

    error = await configured_model.changed_model_error(session)

    assert error is not None and error["configuredModelChanged"] is True


@pytest.mark.parametrize("catalog_failure", [False, True])
@pytest.mark.asyncio
async def test_limit_does_not_hand_off_past_an_unresolvable_candidate_of_its_own_engine(monkeypatch, tmp_path, catalog_failure):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", "codex:sol/medium,claude:after/medium")
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates((claude_connection.Connection("subscription"),)),
    )

    async def list_models(**_kwargs):
        if catalog_failure:
            raise ValueError("Codex App Serverを起動できません: 合成の失敗")
        return [{"model": "gpt-6-terra", "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}]

    monkeypatch.setattr(configured_model.codex_models, "list_models_from_app_server", list_models)
    session = state.SessionState("limited", str(tmp_path), engine="codex", model="gpt-6.2-sol", model_type="review")

    assert await configured_model.changed_model_error(session) is None


@pytest.mark.parametrize("limit_type", ["weekly", "five_hour"])
@pytest.mark.asyncio
async def test_handed_off_codex_limit_is_recorded_as_usage_limit_until_reset(monkeypatch, tmp_path, limit_type):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", "claude:opus/medium,codex:gpt-test/medium")
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates((claude_connection.Connection("subscription"),)),
    )
    _record_codex_reserve(10.0)
    _record_claude_weekly(10.0)
    resets_at = datetime.datetime.now(datetime.UTC).replace(microsecond=0) + datetime.timedelta(days=2)
    cause = {
        "message": "usage limit",
        "codexErrorInfo": "usageLimitExceeded",
        "usageLimit": {"type": limit_type, "resetsAt": resets_at.isoformat()},
    }
    session = state.SessionState("limited", str(tmp_path), engine="codex", model="gpt-test", model_type="review")

    error = await configured_model.changed_model_error(session, cause)

    assert error is not None and error["configuredModelChanged"] is True
    session.status = "failed"
    session.error = error
    now = datetime.datetime.now(datetime.UTC)
    assert engine_availability.unavailable_reason(session) == "usageLimitExceeded"
    assert engine_availability.limit_retained_until(session, now) == resets_at
