from __future__ import annotations

import contextvars
import os
import time

import pytest

from agent_toolkit._agents_server import api_credits, backends, manager_start
from agent_toolkit._atk import claude_connection, usage_refresh
from agent_toolkit._atk import config as atk_config
from agent_toolkit._common import runtime_environment, usage_settings

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def _record_claude_weekly(
    monkeypatch: pytest.MonkeyPatch,
    *,
    percent: float,
    remaining_seconds: int,
    five_hour_percent: float = 10.0,
    account: str = "guard-test",
    five_hour_resets_at: int | None = None,
    now: int = 2_000_000_000,
) -> None:
    monkeypatch.setattr(usage_refresh.time, "time", lambda: now)
    monkeypatch.setattr(time, "time", lambda: now)
    usage_settings.record_metadata("claude", {"account": account, "contract": "max"})
    usage_refresh.record_claude_report(
        {
            "rate_limits": {
                "limits": [
                    {"kind": "session", "percent": five_hour_percent, "resets_at": five_hour_resets_at or now + 3600},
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
        manager_start._check_claude_quota("execute")  # pylint: disable=protected-access
    next_action = raised.value.next_action or ""
    assert "claude_quota_override" in next_action
    assert "claude_worker_quota_guard" not in next_action


def test_claude_weekly_quota_guard_allows_override(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=85.0, remaining_seconds=4 * 86400)
    token = manager_start.CLAUDE_QUOTA_OVERRIDE.set("緊急の不具合修正")
    try:
        manager_start._check_claude_quota("execute")  # pylint: disable=protected-access
    finally:
        manager_start.CLAUDE_QUOTA_OVERRIDE.reset(token)


def test_claude_weekly_quota_guard_respects_90_percent_margin_and_toggle_and_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=45.0, remaining_seconds=int(3.5 * 86400), now=2_000_000_000)
    manager_start._check_claude_quota("execute")  # pylint: disable=protected-access

    _record_claude_weekly(monkeypatch, percent=46.0, remaining_seconds=int(3.5 * 86400), now=2_000_000_010)
    with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
        manager_start._check_claude_quota("execute")  # pylint: disable=protected-access

    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_GUARD", "false")
    manager_start._check_claude_quota("execute")  # pylint: disable=protected-access
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_GUARD", raising=False)

    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now + 5 * 86400)
    manager_start._check_claude_quota("execute")  # pylint: disable=protected-access


def test_claude_weekly_quota_guard_allows_credits_and_safe_or_unobserved_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    manager_start._check_claude_quota("execute")  # pylint: disable=protected-access
    _record_claude_weekly(monkeypatch, percent=20.0, remaining_seconds=2 * 86400)
    manager_start._check_claude_quota("execute")  # pylint: disable=protected-access

    _record_claude_weekly(monkeypatch, percent=95.0, remaining_seconds=4 * 86400)
    atk_config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=credits-test\n"})
    manager_start._check_claude_quota("execute")  # pylint: disable=protected-access


def test_claude_guard_uses_recent_credit_shortage_for_same_configuration(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=20.0, remaining_seconds=86400, five_hour_percent=100)
    credit_file = tmp_path / "credit.env"
    credit_file.write_text("ANTHROPIC_API_KEY=credits-test\n", encoding="utf-8")

    def choices(*_args, **_kwargs):
        return claude_connection.Candidates(
            (claude_connection.Connection("credits", str(credit_file)), claude_connection.Connection("subscription"))
        )

    monkeypatch.setattr(claude_connection, "candidates", choices)
    monkeypatch.setattr(claude_connection, "managed", lambda: True)
    now = 1000.0
    monkeypatch.setattr(api_credits.time, "monotonic", lambda: now)
    api_credits.clear()
    try:
        first = runtime_environment.CallerContext(os.environ.copy(), tmp_path)
        other = runtime_environment.CallerContext(os.environ.copy(), tmp_path)
        with runtime_environment.bind(first):
            manager_start._check_claude_quota("execute")
            source = api_credits.credit_source(str(credit_file))
            assert source is not None
            api_credits.record_shortage("claude", source=source)
        with runtime_environment.bind(other):
            assert not api_credits.shortage_active("claude")
            with pytest.raises(backends.StartCandidateUnavailable, match="Claude5時間枠の保護により"):
                manager_start._check_claude_quota("execute")
            now += api_credits.CREDIT_SHORTAGE_TTL_SECONDS
            manager_start._check_claude_quota("execute")
        credit_file.write_text("ANTHROPIC_API_KEY=updated-credits-test\n", encoding="utf-8")
        with runtime_environment.bind(first):
            api_credits.record_shortage("claude", source=source)
        with runtime_environment.bind(other):
            manager_start._check_claude_quota("execute")
    finally:
        api_credits.clear()


@pytest.mark.parametrize(("earlier", "latest", "blocked"), [(30, 50, True), (45, 50, False), (40, 50, False)])
def test_claude_five_hour_pace_uses_recent_observations(monkeypatch, earlier, latest, blocked):
    now = 2_000_000_000
    reset = now + 3600
    _record_claude_weekly(
        monkeypatch,
        percent=20.0,
        remaining_seconds=2 * 86400,
        five_hour_percent=earlier,
        five_hour_resets_at=reset,
        now=now - 900,
    )
    _record_claude_weekly(
        monkeypatch,
        percent=20.0,
        remaining_seconds=2 * 86400,
        five_hour_percent=latest,
        five_hour_resets_at=reset,
        now=now,
    )
    if blocked:
        with pytest.raises(backends.StartCandidateUnavailable, match="Claude5時間枠の保護") as raised:
            manager_start._check_claude_quota("execute")  # pylint: disable=protected-access
        assert raised.value.scope == "launch_engine"
        assert "次回リセット" in str(raised.value) and "claude_quota_override" in (raised.value.next_action or "")
    else:
        manager_start._check_claude_quota("execute")  # pylint: disable=protected-access


@pytest.mark.parametrize("reported_with", ["session", "sdk", "sdk_missing_value"])
def test_claude_five_hour_observations_from_report_and_sdk(monkeypatch, reported_with):
    from agent_toolkit._common import claude_quota_guard

    now, reset = 2_000_000_000, 2_000_003_600
    _record_claude_weekly(
        monkeypatch,
        percent=20,
        remaining_seconds=2 * 86400,
        five_hour_percent=30,
        five_hour_resets_at=reset,
        now=now - 900,
    )
    monkeypatch.setattr(usage_refresh, "enabled", lambda: True)
    if reported_with == "sdk":
        monkeypatch.setattr(time, "time", lambda: now)
        usage_refresh.record_claude_event({"rateLimitType": "five_hour", "utilization": 0.5, "resetsAt": reset})
    else:
        _record_claude_weekly(
            monkeypatch,
            percent=20,
            remaining_seconds=2 * 86400,
            five_hour_percent=50,
            five_hour_resets_at=reset,
            now=now,
        )
        if reported_with == "sdk_missing_value":
            monkeypatch.setattr(time, "time", lambda: now + 1)
            usage_refresh.record_claude_event({"rateLimitType": "five_hour", "resetsAt": reset})
    _, status = claude_quota_guard.pacing_status(enabled=True)
    assert status["blocked"] and status["used_percent"] == 50 and status["resets_at"] == reset
    with pytest.raises(backends.StartCandidateUnavailable, match="Claude5時間枠の保護") as error:
        manager_start._check_claude_quota("execute")  # pylint: disable=protected-access
    assert "次回リセット" in str(error.value) and "claude_quota_override" in (error.value.next_action or "")


def test_claude_five_hour_numeric_gap_does_not_refresh_the_observation_stamp(monkeypatch):
    now = 2_000_000_000
    reset = now + 3600
    monkeypatch.setattr(usage_refresh, "enabled", lambda: True)
    _record_claude_weekly(monkeypatch, percent=20, remaining_seconds=2 * 86400, now=now - 301)
    usage_refresh.record_claude_event({"rateLimitType": "five_hour", "utilization": 0.95, "resetsAt": reset})
    monkeypatch.setattr(time, "time", lambda: now)
    usage_refresh.record_claude_event({"rateLimitType": "five_hour", "resetsAt": reset})
    refreshed = []

    def refresh(role):
        refreshed.append(role)
        _record_claude_weekly(monkeypatch, percent=20, remaining_seconds=2 * 86400)

    monkeypatch.setattr(manager_start, "_refresh_claude_quota", refresh)
    manager_start._check_claude_quota("execute")  # pylint: disable=protected-access
    assert refreshed == ["delegate"]


def test_claude_five_hour_keeps_confirmed_rejection_without_numeric_usage(monkeypatch):
    now = 2_000_000_000
    _record_claude_weekly(monkeypatch, percent=20, remaining_seconds=2 * 86400, now=now - 1)
    monkeypatch.setattr(usage_refresh, "enabled", lambda: True)
    monkeypatch.setattr(time, "time", lambda: now)
    usage_refresh.record_claude_event({"status": "rejected", "rateLimitType": "five_hour", "resetsAt": now + 3600})
    with pytest.raises(backends.StartCandidateUnavailable, match="上限に到達"):
        manager_start._check_claude_quota("execute")  # pylint: disable=protected-access


def test_claude_five_hour_excludes_other_account(monkeypatch):
    now, reset = 2_000_000_000, 2_000_003_600
    _record_claude_weekly(
        monkeypatch,
        percent=20,
        remaining_seconds=2 * 86400,
        five_hour_percent=30,
        five_hour_resets_at=reset,
        now=now - 900,
        account="other",
    )
    _record_claude_weekly(
        monkeypatch,
        percent=20,
        remaining_seconds=2 * 86400,
        five_hour_percent=50,
        five_hour_resets_at=reset,
    )
    manager_start._check_claude_quota("execute")  # pylint: disable=protected-access


@pytest.mark.parametrize("reached", [False, True])
def test_claude_five_hour_uses_average_without_same_window_history(monkeypatch, reached):
    now = 2_000_000_000
    _record_claude_weekly(
        monkeypatch,
        percent=20,
        remaining_seconds=2 * 86400,
        five_hour_percent=1,
        five_hour_resets_at=now,
        now=now - 900,
    )
    _record_claude_weekly(
        monkeypatch,
        percent=20,
        remaining_seconds=2 * 86400,
        five_hour_percent=100 if reached else 50,
        now=now,
    )
    if reached:
        with pytest.raises(backends.StartCandidateUnavailable, match="上限に到達"):
            manager_start._check_claude_quota("execute")  # pylint: disable=protected-access
    else:
        manager_start._check_claude_quota("execute")  # pylint: disable=protected-access


@pytest.mark.parametrize("refreshed", [False, True])
def test_claude_five_hour_refreshes_even_with_fresh_weekly(monkeypatch, refreshed):
    now = 2_000_000_000
    _record_claude_weekly(
        monkeypatch,
        percent=20,
        remaining_seconds=2 * 86400,
        five_hour_percent=90,
        five_hour_resets_at=now + 3600,
        now=now - 301,
    )
    monkeypatch.setattr(time, "time", lambda: now)
    usage_refresh.record_claude_report(
        {"rate_limits": {"limits": [{"kind": "weekly_all", "percent": 20, "resets_at": now + 2 * 86400}]}},
        contract="max",
    )
    calls = []

    def refresh(_role):
        calls.append(True)
        if not refreshed:
            return
        _record_claude_weekly(monkeypatch, percent=20, remaining_seconds=2 * 86400, now=now)

    monkeypatch.setattr(manager_start, "_refresh_claude_quota", refresh)
    if refreshed:
        manager_start._check_claude_quota("execute")  # pylint: disable=protected-access
    else:
        with pytest.raises(backends.StartCandidateUnavailable, match="Claude5時間枠の保護"):
            manager_start._check_claude_quota("execute")  # pylint: disable=protected-access
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["alternate", "refusal", "override"])
async def test_start_consumes_claude_five_hour_decision(tmp_path, monkeypatch, path):
    from agent_toolkit._agents_server import session_errors
    from agent_toolkit._testing.agents_server_support_common import FakeBackend, _install_backend, _manager_with_fake

    candidates = [("claude", "opus[1m]", "medium")]
    if path == "alternate":
        candidates.append(("codex", "gpt-test", "medium"))
    monkeypatch.setattr(atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: candidates)
    _record_claude_weekly(monkeypatch, percent=20, remaining_seconds=2 * 86400, five_hour_percent=95)
    if path == "override":
        monkeypatch.setattr(
            manager_start,
            "CLAUDE_QUOTA_OVERRIDE",
            contextvars.ContextVar(
                "test_claude_override",
                default="急ぎの修正",
            ),
        )

    async with _manager_with_fake("claude") as (manager, claude_backend):
        _install_backend(manager, "codex", FakeBackend(manager.sessions, "codex", "reply_started"))
        if path == "refusal":
            with pytest.raises(session_errors.ActionableRuntimeError, match="Claude5時間枠の保護") as raised:
                await manager.start("execute", "作業", str(tmp_path))
            assert "次回リセット" in str(raised.value)
            assert "claude_quota_override" in raised.value.next_action
        else:
            result = await manager.start("execute", "作業", str(tmp_path))
            assert result["engine"] == ("codex" if path == "alternate" else "claude")
    assert bool(claude_backend.start_calls) == (path == "override")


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
