from __future__ import annotations

import time

import pytest

from agent_toolkit._agents_server import backends, manager_start
from agent_toolkit._atk import config as atk_config
from agent_toolkit._atk import usage_refresh
from agent_toolkit._common import usage_settings

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def _record_claude_weekly(
    monkeypatch: pytest.MonkeyPatch,
    *,
    percent: float,
    remaining_seconds: int,
    five_hour_percent: float = 10.0,
    now: int = 2_000_000_000,
) -> None:
    monkeypatch.setattr(usage_refresh.time, "time", lambda: now)
    monkeypatch.setattr(time, "time", lambda: now)
    usage_settings.record_metadata("claude", {"account": "guard-test", "contract": "max"})
    usage_refresh.record_claude_report(
        {
            "rate_limits": {
                "limits": [
                    {"kind": "five_hour", "percent": five_hour_percent, "resets_at": now + 3600},
                    {"kind": "weekly_all", "percent": percent, "resets_at": now + remaining_seconds},
                ]
            }
        },
        contract="max",
    )


@pytest.mark.parametrize(("percent", "remaining_seconds"), [(100.0, 86400), (80.0, 4 * 86400)])
def test_claude_weekly_quota_guard_blocks_exhausted_and_reached(
    monkeypatch: pytest.MonkeyPatch, percent: float, remaining_seconds: int
) -> None:
    _record_claude_weekly(monkeypatch, percent=percent, remaining_seconds=remaining_seconds)
    with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により") as raised:
        manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access
    next_action = raised.value.next_action or ""
    assert "claude_quota_override" in next_action
    assert "claude_worker_quota_guard" not in next_action


def test_claude_weekly_quota_guard_allows_override(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=85.0, remaining_seconds=4 * 86400)
    token = manager_start.CLAUDE_QUOTA_OVERRIDE.set("緊急の不具合修正")
    try:
        manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access
    finally:
        manager_start.CLAUDE_QUOTA_OVERRIDE.reset(token)


def test_claude_weekly_quota_guard_respects_90_percent_margin_and_toggle_and_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=45.0, remaining_seconds=int(3.5 * 86400), now=2_000_000_000)
    manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access

    _record_claude_weekly(monkeypatch, percent=46.0, remaining_seconds=int(3.5 * 86400), now=2_000_000_010)
    with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
        manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access

    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_GUARD", "false")
    manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_GUARD", raising=False)

    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now + 5 * 86400)
    manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access


def test_claude_weekly_quota_guard_allows_credits_and_safe_or_unobserved_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access

    _record_claude_weekly(monkeypatch, percent=20.0, remaining_seconds=2 * 86400, five_hour_percent=95.0)
    manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access

    _record_claude_weekly(monkeypatch, percent=95.0, remaining_seconds=4 * 86400)
    atk_config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=credits-test\n"})
    manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_two_pass_payg_fallback_order(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_toolkit._agents_server import resume_waits, session_errors, state
    from agent_toolkit._atk import claude_connection, config_resolution
    from agent_toolkit._common import claude_usage_limit
    from agent_toolkit._testing.agents_server_support_common import FakeBackend, _install_backend, _manager_with_fake

    monkeypatch.setattr(
        atk_config,
        "parse_unresolved_model_candidates",
        lambda *_a, **_kw: [
            ("agy", "gemini-4-neon", "medium"),
            ("codex", "gpt-test", "medium"),
            ("claude", "opus[1m]", "medium"),
        ],
    )
    atk_config.save_mutable_settings(
        {
            "claude_payg_env": "ANTHROPIC_API_KEY=payg-test\n",
            "claude_payg_weekly_budget_usd": "50",
            "codex_payg_weekly_budget_usd": "0",
        }
    )
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_a, **_kw: True)

    async def _fail_agy(*_args, **_kwargs):
        raise backends.StartCandidateUnavailable("agy unavailable")

    async with _manager_with_fake("claude") as (manager, claude_backend):
        agy = FakeBackend(manager.sessions, "agy", "reply_started")
        agy.start = _fail_agy  # type: ignore[method-assign]
        codex = FakeBackend(manager.sessions, "codex", "reply_started")
        _install_backend(manager, "agy", agy)
        _install_backend(manager, "codex", codex)
        result = await manager.start("execute", "作業", str(tmp_path))
    assert result["engine"] == "codex"
    assert not claude_backend.start_calls

    _record_claude_weekly(monkeypatch, percent=95.0, remaining_seconds=4 * 86400)
    now = 2_000_000_000
    usage_refresh.record_codex(
        {
            "rateLimits": {
                "limitId": "codex",
                "planType": "promax",
                "secondary": {"usedPercent": 96.0, "windowDurationMins": 10080, "resetsAt": now + 86400},
            }
        },
        account="reserve-test",
        contract="promax",
        observed_at=now,
    )
    observed_payg_modes: list[str] = []

    async with _manager_with_fake("claude") as (manager, claude_backend):
        orig_start = claude_backend.start

        async def _capture_start(*args, **kwargs):
            observed_payg_modes.append(config_resolution.PAYG_MODE.get())
            return await orig_start(*args, **kwargs)

        claude_backend.start = _capture_start  # type: ignore[method-assign]
        agy = FakeBackend(manager.sessions, "agy", "reply_started")
        agy.start = _fail_agy  # type: ignore[method-assign]
        codex = FakeBackend(manager.sessions, "codex", "reply_started")
        _install_backend(manager, "agy", agy)
        _install_backend(manager, "codex", codex)
        result = await manager.start("execute", "作業", str(tmp_path))
        started_session = manager.sessions[result["session_id"]]
    assert result["engine"] == "claude"
    assert observed_payg_modes == ["only"]
    assert ("claude", "opus[1m]", "medium") not in started_session.excluded_candidates
    assert all(item["engine"] != "claude" for item in result.get("excluded_candidates", []))

    atk_config.save_mutable_settings({"claude_payg_weekly_budget_usd": "0", "codex_payg_weekly_budget_usd": "0"})
    async with _manager_with_fake("claude") as (manager, _claude_backend):
        agy = FakeBackend(manager.sessions, "agy", "reply_started")
        agy.start = _fail_agy  # type: ignore[method-assign]
        codex = FakeBackend(manager.sessions, "codex", "reply_started")
        _install_backend(manager, "agy", agy)
        _install_backend(manager, "codex", codex)
        with pytest.raises(session_errors.ActionableRuntimeError, match="no available model candidates"):
            await manager.start("execute", "作業", str(tmp_path))

    atk_config.save_mutable_settings({"claude_payg_weekly_budget_usd": "50", "claude_usage_limit_wait": "five-hour"})
    monkeypatch.setattr(
        atk_config,
        "parse_unresolved_model_candidates",
        lambda *_a, **_kw: [("codex", "gpt-test", "medium"), ("claude", "opus[1m]", "medium")],
    )
    usage_refresh.record_codex(
        {
            "rateLimits": {
                "limitId": "codex",
                "planType": "promax",
                "secondary": {"usedPercent": 10.0, "windowDurationMins": 10080, "resetsAt": now + 86400},
            }
        },
        account="reserve-test",
        contract="promax",
        observed_at=now + 10,
    )
    monkeypatch.setattr(time, "time", lambda: now + 10)
    session = state.SessionState(
        session_id="running-claude",
        cwd=str(tmp_path),
        model_type="execute",
        engine="claude",
        claude_connection="subscription",
        claude_role="delegate",
    )
    session.usage_limit = claude_usage_limit.UsageLimitState("rejected", "seven_day", now + 86400)
    res: dict[str, object] = {"status": "failed", "error": {"apiErrorStatus": 429}, "agent_message": ""}
    assert resume_waits.begin_usage_limit_wait(session, res) is False
    assert "handoff_from" in str(res["error"])
    assert session.claude_connection == "subscription"

    usage_refresh.record_codex(
        {
            "rateLimits": {
                "limitId": "codex",
                "planType": "promax",
                "secondary": {"usedPercent": 96.0, "windowDurationMins": 10080, "resetsAt": now + 86400},
            }
        },
        account="reserve-test",
        contract="promax",
        observed_at=now + 20,
    )
    monkeypatch.setattr(time, "time", lambda: now + 20)
    session2 = state.SessionState(
        session_id="running-claude-2",
        cwd=str(tmp_path),
        model_type="execute",
        engine="claude",
        claude_connection="subscription",
        claude_role="delegate",
    )
    session2.usage_limit = claude_usage_limit.UsageLimitState("rejected", "seven_day", now + 86400)
    res2: dict[str, object] = {"status": "failed", "error": {"apiErrorStatus": 429}, "agent_message": ""}
    assert resume_waits.begin_usage_limit_wait(session2, res2) is True
    assert session2.claude_connection == "payg"
