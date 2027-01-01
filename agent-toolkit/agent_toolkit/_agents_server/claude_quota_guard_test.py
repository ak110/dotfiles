from __future__ import annotations

import json
import os
import time
import types

import pytest

from agent_toolkit._agents_server import agent_operations, api_credits, backends, launch_admission
from agent_toolkit._agents_server.operation_results import OperationRequest, OperationResult
from agent_toolkit._atk import claude_connection, usage_refresh
from agent_toolkit._atk import config as atk_config
from agent_toolkit._atk import config_env as atk_config_env
from agent_toolkit._atk import config_settings as atk_config_settings
from agent_toolkit._atk.loop import claude_guard
from agent_toolkit._common import claude_quota_guard, codex_reserve, runtime_environment, usage_settings
from agent_toolkit._testing import isolation, limit_policies, manager_conversation

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")


_WEEK_START_REMAINING = 7 * 86400 + 3600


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


@pytest.mark.parametrize("model_type", ["execute", "orchestrate"])
def test_claude_weekly_quota_guard_allows_credits_and_safe_or_unobserved_windows(
    monkeypatch: pytest.MonkeyPatch, model_type: str
) -> None:
    launch_admission.check_claude_quota(model_type, new_work=True)
    _record_claude_weekly(monkeypatch, percent=20.0, remaining_seconds=2 * 86400)
    launch_admission.check_claude_quota(model_type, new_work=True)

    _record_claude_weekly(monkeypatch, percent=95.0, remaining_seconds=4 * 86400)
    atk_config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=credits-test\n"})
    launch_admission.check_claude_quota(model_type, new_work=True)


def test_claude_guard_uses_recent_credit_shortage_for_same_configuration(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=100.0, remaining_seconds=86400)
    atk_config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=credits-test\n"})
    credit_reference = atk_config_env.reference("claude_credits_env")

    def choices(*_args, **_kwargs):
        return claude_connection.Candidates(
            (claude_connection.Connection("credits", credit_reference), claude_connection.Connection("subscription"))
        )

    monkeypatch.setattr(claude_connection, "candidates", choices)
    monkeypatch.setattr(claude_connection, "managed", lambda: True)
    now = 1000.0
    monkeypatch.setattr(api_credits, "time", types.SimpleNamespace(time=lambda: now))
    api_credits.clear()
    try:
        first = runtime_environment.CallerContext(os.environ.copy(), tmp_path)
        other = runtime_environment.CallerContext(os.environ.copy(), tmp_path)
        with runtime_environment.bind(first):
            launch_admission.check_claude_quota("execute", new_work=True)
            source = api_credits.credit_source(credit_reference)
            assert source is not None
            api_credits.record_shortage("claude", source=source)
        with runtime_environment.bind(other):
            with pytest.raises(backends.StartCandidateUnavailable, match="Claudeの週の利用枠の保護により"):
                launch_admission.check_claude_quota("execute", new_work=True)
            now += api_credits.CREDIT_SHORTAGE_TTL_SECONDS
            launch_admission.check_claude_quota("execute", new_work=True)
        atk_config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=updated-credits-test\n"})
        with runtime_environment.bind(first):
            api_credits.record_shortage("claude", source=source)
        with runtime_environment.bind(other):
            launch_admission.check_claude_quota("execute", new_work=True)
    finally:
        api_credits.clear()


_STALE_NOW = 2_000_000_000 + int(claude_quota_guard.STALE_SECONDS) + 60


def test_claude_guard_after_failed_refresh_judges_without_refetching(monkeypatch: pytest.MonkeyPatch) -> None:
    isolation.allow_usage_refresh(monkeypatch)
    _record_claude_weekly(monkeypatch, percent=100.0, remaining_seconds=86400)
    monkeypatch.setattr(time, "time", lambda: _STALE_NOW)
    calls: list[str] = []

    def failing(role: str) -> None:
        calls.append(role)
        raise ValueError("/usageが終了1で失敗した")

    monkeypatch.setattr(launch_admission, "_fetch_claude_quota", failing)
    for _ in range(2):
        with pytest.raises(backends.StartCandidateUnavailable, match="Claudeの週の利用枠の保護により"):
            launch_admission.check_claude_quota("execute", new_work=True)
    assert calls == ["delegate"]


@pytest.mark.parametrize(("refreshed", "blocked"), [(0.0, False), (100.0, True)])
def test_claude_guard_judges_the_refreshed_observation(
    monkeypatch: pytest.MonkeyPatch, refreshed: float, blocked: bool
) -> None:
    isolation.allow_usage_refresh(monkeypatch)
    _record_claude_weekly(monkeypatch, percent=100.0, remaining_seconds=86400)
    monkeypatch.setattr(time, "time", lambda: _STALE_NOW)
    calls: list[str] = []

    def fetch(role: str) -> None:
        calls.append(role)
        _record_claude_weekly(monkeypatch, percent=refreshed, remaining_seconds=86400 - 360, now=_STALE_NOW)

    monkeypatch.setattr(launch_admission, "_fetch_claude_quota", fetch)
    if blocked:
        with pytest.raises(backends.StartCandidateUnavailable, match="Claudeの週の利用枠の保護により"):
            launch_admission.check_claude_quota("execute", new_work=True)
    else:
        launch_admission.check_claude_quota("execute", new_work=True)
    assert calls == ["delegate"]


def test_claude_five_hour_forecast_over_limit_does_not_block_with_weekly_headroom(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=20, remaining_seconds=2 * 86400, five_hour_percent=95)
    launch_admission.check_claude_quota("execute", new_work=True)


def _exhausted_weekly_for_account(monkeypatch: pytest.MonkeyPatch, account_key: str = "key-a") -> None:
    _record_claude_weekly(monkeypatch, percent=100.0, remaining_seconds=86400)
    usage_settings.record_metadata("claude", {"account": "guard-test", "contract": "max", "account_key": account_key})


_RETIRED_GUARD = {"claude_worker_quota_guard": "false", "claude_worker_quota_margin_percent": "50"}


def _retired_values(*, row: bool, saved: bool) -> None:
    values = atk_config_settings.load_config_strict()
    if row:
        values["account_settings"] = json.dumps({"claude:key-a": _RETIRED_GUARD})
    if saved:
        values |= _RETIRED_GUARD
    path = atk_config_settings.config_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(values), encoding="utf-8")


@pytest.mark.parametrize(("row", "saved", "env"), [(True, False, False), (False, True, False), (False, False, True)])
def test_retired_guard_values_do_not_turn_off_the_initial_reserve(
    monkeypatch: pytest.MonkeyPatch, row: bool, saved: bool, env: bool
) -> None:
    _exhausted_weekly_for_account(monkeypatch)
    _retired_values(row=row, saved=saved)
    if env:
        for key, value in _RETIRED_GUARD.items():
            monkeypatch.setenv(atk_config_settings.config_env_name(key), value)
    with pytest.raises(backends.StartCandidateUnavailable, match="Claudeの週の利用枠の保護により"):
        launch_admission.check_claude_quota("execute", new_work=True)


@pytest.mark.parametrize("reserve", [None, 10])
def test_limit_policy_reserve_does_not_switch_the_guard(monkeypatch: pytest.MonkeyPatch, reserve: int | None) -> None:
    _exhausted_weekly_for_account(monkeypatch)
    limit_policies.use(monkeypatch, "claude", reserve_percent=reserve)
    with pytest.raises(backends.StartCandidateUnavailable, match="Claudeの週の利用枠の保護により"):
        launch_admission.check_claude_quota("execute", new_work=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("reserve", [None, 10])
async def test_start_stops_at_the_limit_whatever_the_limit_policy_reserves(tmp_path, monkeypatch, reserve):
    from agent_toolkit._agents_server import session_errors
    from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

    monkeypatch.setattr(
        atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "opus[1m]", "medium")]
    )
    _exhausted_weekly_for_account(monkeypatch)
    limit_policies.use(monkeypatch, "claude", reserve_percent=reserve)

    async with _manager_with_fake("claude") as (manager, claude_backend):
        with pytest.raises(session_errors.ActionableRuntimeError, match="Claudeの週の利用枠の保護"):
            await manager.start("execute", "作業", str(tmp_path))
    assert not claude_backend.start_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("five_hour_percent", [95, 100])
async def test_start_is_not_blocked_by_the_five_hour_window_with_weekly_headroom(tmp_path, monkeypatch, five_hour_percent):
    from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

    monkeypatch.setattr(
        atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "opus[1m]", "medium")]
    )
    _record_claude_weekly(monkeypatch, percent=20, remaining_seconds=2 * 86400, five_hour_percent=five_hour_percent)

    async with _manager_with_fake("claude") as (manager, claude_backend):
        result = await manager.start("execute", "作業", str(tmp_path))
        assert result["engine"] == "claude"
    assert claude_backend.start_calls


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

    _record_claude_weekly(monkeypatch, percent=100.0, remaining_seconds=4 * 86400)
    limit_policies.use(monkeypatch, "codex", reserve_percent=5)
    now = 2_000_000_000
    usage_refresh.record_codex(
        {
            "rateLimits": {
                "limitId": "codex",
                "planType": "promax",
                "secondary": {"usedPercent": 96.0, "windowDurationMins": 10080, "resetsAt": now + _WEEK_START_REMAINING},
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

    atk_config.save_mutable_settings({"claude_payg_weekly_budget_usd": "50"})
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
    assert resume_waits.begin_usage_limit_wait(session, res)
    assert session.claude_connection == "payg"

    usage_refresh.record_codex(
        {
            "rateLimits": {
                "limitId": "codex",
                "planType": "promax",
                "secondary": {"usedPercent": 96.0, "windowDurationMins": 10080, "resetsAt": now + _WEEK_START_REMAINING},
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


@pytest.mark.parametrize(("model_type", "provider"), [("orchestrate", ""), ("execute", ""), ("execute", "credits")])
@pytest.mark.parametrize(
    ("observed_age", "reset_credits", "limit_type"),
    [
        (0, 0, "seven_day"),
        (0, 1, "seven_day"),
        (86400, 0, "seven_day"),
        (0, 0, "five_hour"),
    ],
    ids=["codex-limited", "codex-resettable", "codex-observation-stale", "claude-five-hour"],
)
@pytest.mark.asyncio
async def test_claude_limit_uses_allowed_payg_regardless_of_codex(
    tmp_path, monkeypatch: pytest.MonkeyPatch, model_type, provider, observed_age, reset_credits, limit_type
) -> None:
    from agent_toolkit._agents_server import codex_weekly_reserve, configured_model, resume_waits, state
    from agent_toolkit._common import claude_usage_limit

    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(
        atk_config,
        "parse_unresolved_model_candidates",
        lambda *_a, **_kw: [("claude", "opus[1m]", "medium"), ("codex", "gpt-test", "medium")],
    )
    if provider:
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_CREDITS_PROVIDER", provider)
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_CREDITS_PERMITTED", "true")
    atk_config.save_mutable_settings(
        {
            "claude_payg_env": "ANTHROPIC_API_KEY=payg-test\n",
            "claude_payg_weekly_budget_usd": "50",
            "codex_payg_weekly_budget_usd": "0",
            "codex_payg_provider": "payg",
        }
    )
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_a, **_kw: True)
    monkeypatch.setenv(atk_config_settings.config_env_name("codex_auto_reset"), "true")
    limit_policies.use(monkeypatch, "codex", wait="five-hour", reserve_percent=None)
    usage_refresh.record_codex(
        {
            "rateLimits": {
                "limitId": "codex",
                "planType": "promax",
                "secondary": {"usedPercent": 100.0, "windowDurationMins": 10080, "resetsAt": now + 86400},
            },
            "rateLimitResetCredits": {"availableCount": reset_credits, "credits": []},
        },
        account="limit-test",
        contract="promax",
        observed_at=now - observed_age,
    )
    session = state.SessionState(
        session_id="running-claude",
        cwd=str(tmp_path),
        model_type=model_type,
        engine="claude",
        claude_connection="subscription",
        claude_role="delegate",
    )
    session.usage_limit = claude_usage_limit.UsageLimitState("rejected", limit_type, now + 86400)
    result: dict[str, object] = {"status": "failed", "error": {"apiErrorStatus": 429}, "agent_message": ""}

    if not observed_age and not reset_credits:
        if provider:
            await codex_weekly_reserve.check_start(model_type)
        else:
            with pytest.raises(backends.StartCandidateUnavailable):
                await codex_weekly_reserve.check_start(model_type)
        assert configured_model.has_other_pass1_candidate(session) is bool(provider)
    held = resume_waits.begin_usage_limit_wait(session, result)

    assert held and session.claude_connection == "payg"


@pytest.mark.parametrize(("reserve", "retired"), [(None, False), (10, True), (10, False)])
def test_process_loop_status_stops_at_the_limit_whatever_the_limit_policy_reserves(
    monkeypatch: pytest.MonkeyPatch, reserve: int | None, retired: bool
) -> None:
    _exhausted_weekly_for_account(monkeypatch)
    _retired_values(row=retired, saved=retired)
    limit_policies.use(monkeypatch, "claude", reserve_percent=reserve)
    shown = claude_guard.claude_guard_state(2_000_000_010)
    assert isinstance(shown, str) and "週の利用枠の保護（理由 上限到達）" in shown
    assert claude_guard.claude_quota_pressed(2_000_000_010)


@pytest.mark.parametrize(
    ("window", "expected"),
    [
        ({"resets_at": 1_000 + 7 * 86400}, 90.0),
        ({"resets_at": 1_000 + 7 * 86400 * 55 // 100}, 95.0),
        ({"resets_at": 1_000 + 86400 // 2}, 100.0),
        ({"resets_at": 1_000 + 1_000, "duration_seconds": 18_000}, 100.0),
        ({"used_percent": 50}, 90.0),
        (None, 90.0),
    ],
)
def test_effective_threshold_decays_the_margin_until_ninety_percent_of_the_week(window, expected) -> None:
    assert codex_reserve.effective_threshold(90.0, window, now=1_000) == expected


@pytest.mark.parametrize("elapsed", [0.153, 0.145])
def test_early_week_boundary_does_not_block_and_config_usage_is_consistent(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], elapsed: float
) -> None:
    from agent_toolkit._testing.config_support import _main

    now = 2_000_000_000
    _record_claude_weekly(monkeypatch, percent=14.0, remaining_seconds=round((1 - elapsed) * 7 * 86400), now=now)
    status = claude_quota_guard.status(enabled=True, blocked=False, now=now)
    assert status["blocked"] is False
    assert "リセットまでもつ見込み" in status["forecast"]
    launch_admission.check_claude_quota("execute", new_work=True)

    assert _main(tmp_path, "config", "usage") == 0
    out = capsys.readouterr().out
    guard_line = next(line for line in out.splitlines() if line.startswith("Claude 週次のペース保護:"))
    assert "現在停止していない" in guard_line
    assert "現在停止中" not in guard_line
    assert "リセットまでもつ見込み" in guard_line


@pytest.mark.asyncio
async def test_stage_model_type_on_handoff_and_role_launch_preserves_period_allocation_and_quota_guard(tmp_path, monkeypatch):
    import asyncio

    from agent_toolkit._agents_server import manager
    from agent_toolkit._atk import config_resolution, config_settings
    from agent_toolkit._testing.agents_server_support import FakeBackend, _complete, install_backend

    _record_claude_weekly(monkeypatch, percent=100.0, remaining_seconds=4 * 86400)
    credit_file = tmp_path / "credits.env"
    credit_file.write_text("ANTHROPIC_API_KEY=credits-test\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CREDITS_ENV", "ANTHROPIC_API_KEY=credits-test\n")
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda role="delegate", **_kw: claude_connection.Candidates(
            (
                claude_connection.Connection("subscription"),
                claude_connection.Connection("credits", str(credit_file)),
            )
            if config_resolution.connection_order("claude", role)[0] == "subscription"
            else (
                claude_connection.Connection("credits", str(credit_file)),
                claude_connection.Connection("subscription"),
            )
        ),
    )
    order = ["subscription", "credits"]
    monkeypatch.setattr(config_resolution, "connection_order", lambda _engine, _role: tuple(order))
    candidates = [("claude", "sonnet[1m]", "medium"), ("agy", "gemini-4-neon", "medium")]
    monkeypatch.setattr(
        atk_config,
        "parse_unresolved_model_candidates",
        lambda spec, **_kw: (
            candidates if spec in config_settings.MODEL_TYPES else atk_config.parse_stage_model_candidates(spec)
        ),
    )
    record_file = tmp_path / "handoff-record.md"
    record_file.write_text("引き継ぎ内容", encoding="utf-8")
    async with manager.AgentsServerManager() as owner:
        claude_backend = FakeBackend(owner.sessions, "claude")
        agy_backend = FakeBackend(owner.sessions, "agy")
        install_backend(owner, "claude", claude_backend)
        install_backend(owner, "agy", agy_backend)
        manager_conversation.use(monkeypatch, owner)

        role_started = await agent_operations.start(
            str(tmp_path),
            subagent_md_path="exec",
            extra_params={
                "担当種別": "実装担当",
                "対象WI": "20261213-202736-002.md",
                "実装範囲": "候補解決の修正",
                "引き継ぎ記録先": f"{record_file}（新規）",
            },
            model_type="execute",
        )
        role_session = owner.sessions[role_started["session_id"]]
        assert role_session.engine == "agy"
        assert role_session.explicit_role_model is True
        assert not claude_backend.start_calls

        _complete(role_session, message="途中経過")
        role_session.result_delivered = True
        await asyncio.gather(*owner._candidate_tasks)
        handoff_started = await agent_operations.start(
            handoff_from=role_session.session_id,
            handoff_record_only=True,
            model_type="execute",
        )
        successor = owner.sessions[handoff_started["session_id"]]
        assert successor.engine == "agy"
        assert successor.explicit_role_model is True
        assert not claude_backend.start_calls

        order.reverse()
        direct = await agent_operations.start(
            str(tmp_path),
            mode="delegate",
            prompt="直接指定の確認",
            model_type="claude:sonnet[1m]/medium",
            model_override="user_instruction",
        )
        assert owner.sessions[direct["session_id"]].engine == "claude"
        assert len(claude_backend.start_calls) == 1


@pytest.mark.asyncio
async def test_finishing_orchestrator_start_submit_requery_creates_one_session(tmp_path, monkeypatch):
    import asyncio

    from agent_toolkit._agents_server import service_start_requests
    from agent_toolkit._atk.loop import launches
    from agent_toolkit._atk.loop import supervisor as sv
    from agent_toolkit._atk.loop.supervisor_test import FakeOps
    from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

    monkeypatch.setattr(service_start_requests, "process_alive", lambda _process: True)
    monkeypatch.setattr(
        atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "opus[1m]", "medium")]
    )
    _record_claude_weekly(monkeypatch, percent=60.0, remaining_seconds=round(0.70 * 7 * 86400))
    supervisor = sv.Supervisor(tmp_path / "supervisor", FakeOps(tmp_path))
    arguments = supervisor._arguments()  # noqa: SLF001
    (tmp_path / "supervisor" / sv.WORK_DIRECTORY).mkdir(parents=True, exist_ok=True)
    requests = service_start_requests.StartRequests(tmp_path / "start-requests", "supervisor-test")
    rid = launches.request_id("supervisor-1", "orchestrator:0")
    entered = asyncio.Event()
    release = asyncio.Event()
    start_attempts = 0

    async with _manager_with_fake("claude") as (manager, claude_backend):
        manager_conversation.use(monkeypatch, manager)
        orig_start = claude_backend.start

        async def _slow_start(*args, **kwargs):
            nonlocal start_attempts
            start_attempts += 1
            entered.set()
            await release.wait()
            return await orig_start(*args, **kwargs)

        claude_backend.start = _slow_start  # type: ignore[method-assign]

        async def _dispatch(request: OperationRequest) -> OperationResult:
            started = await agent_operations.start(**(request.arguments or {}))
            return OperationResult(started)

        submitted = await requests.call(
            "supervisor-1",
            OperationRequest(name="start_submit", arguments={"request_id": rid, "arguments": dict(arguments)}),
            _dispatch,
        )
        assert (submitted.value or {}).get("request_status") == "pending"
        await entered.wait()

        polled = await requests.call(
            "supervisor-1", OperationRequest(name="start_status", arguments={"request_id": rid}), _dispatch
        )
        assert (polled.value or {}).get("request_status") == "pending"
        assert start_attempts == 1

        release.set()
        await asyncio.gather(*list(requests.tasks))
        completed = await requests.call(
            "supervisor-1", OperationRequest(name="start_status", arguments={"request_id": rid}), _dispatch
        )
        assert (completed.value or {}).get("request_status") == "started"
        assert start_attempts == 1
        assert len(claude_backend.start_calls) == 1
        assert len(manager.sessions) == 1
        await requests.close()


@pytest.mark.parametrize(
    ("weekly", "five_hour", "expected"),
    [(100.0, 10.0, 86400), (50.0, 100.0, 3600), (100.0, 100.0, 86400), (99.0, 99.0, None)],
    ids=["weekly", "five-hour", "both-latest", "below"],
)
def test_limit_reached_reset_reads_only_reached_windows(
    monkeypatch: pytest.MonkeyPatch, weekly: float, five_hour: float, expected: int | None
) -> None:
    now = 1_999_999_980
    _record_claude_weekly(monkeypatch, percent=weekly, remaining_seconds=86400, five_hour_percent=five_hour, now=now)
    assert claude_quota_guard.limit_reached_reset(now=now) == (None if expected is None else now + expected)
    assert claude_quota_guard.limit_reached_reset(now=now + 86400) is None, "リセットの後は到達とみなさない"


def test_limit_reached_reset_without_an_observation_is_unknown() -> None:
    assert claude_quota_guard.limit_reached_reset(now=2_000_000_000) is None


def _prepare_weekly_guarded_credits(monkeypatch: pytest.MonkeyPatch, candidates: list[tuple[str, str, str]]) -> None:
    _record_claude_weekly(monkeypatch, percent=60.0, remaining_seconds=round(0.70 * 7 * 86400))
    atk_config.save_mutable_settings(
        {
            "claude_credits_env": "ANTHROPIC_API_KEY=credits-test\n",
            "claude_payg_weekly_budget_usd": "0",
        }
    )
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(claude_connection, "apply_current_settings", lambda connection, **_kw: connection)
    monkeypatch.setattr(atk_config, "parse_unresolved_model_candidates", lambda *_a, **_kw: list(candidates))
    api_credits.clear()


@pytest.mark.asyncio
async def test_unobserved_claude_credit_shortage_during_weekly_guard_switches_to_next_candidate(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_toolkit._agents_server import claude, manager, manager_start_lifecycle
    from agent_toolkit._atk import claude_connection_plan
    from agent_toolkit._testing.agents_server_support import FakeBackend, install_backend
    from agent_toolkit._testing.agents_server_support_claude import (
        AssistantMessage,
        FakeClaudeClient,
        ResultMessage,
        SystemMessage,
    )

    _prepare_weekly_guarded_credits(monkeypatch, [("claude", "sonnet[1m]", "low"), ("codex", "gpt-6.3-astra", "medium")])
    credit_failed = FakeClaudeClient(
        [
            [
                SystemMessage("claude-credits-failed"),
                ResultMessage("Credit balance is too low · Add funds: clau.de/add-funds", is_error=True, api_error_status=400),
            ]
        ]
    )
    finishing_ok = FakeClaudeClient([[SystemMessage("claude-sub-ok"), AssistantMessage("完了"), ResultMessage("完了")]])
    clients = [credit_failed, finishing_ok]
    async with manager.AgentsServerManager() as owner:
        claude_backend = claude.ClaudeServerManager(
            owner.sessions,
            owner._condition,
            client_factory=lambda _options: clients.pop(0),
        )
        codex_backend = FakeBackend(owner.sessions, "codex", "reply_started")
        install_backend(owner, "claude", claude_backend)
        install_backend(owner, "codex", codex_backend)

        with manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK.set(True):
            started = await owner.start("chores", "公開作業", str(tmp_path))

        assert started["engine"] == "codex"
        assert started["model"] == "gpt-6.3-astra"
        assert started["status"] != "failed"
        assert "claude-credits-failed" not in owner.sessions
        excluded = started.get("excluded_candidates", [])
        claude_excluded = [item for item in excluded if item["engine"] == "claude"]
        assert len(claude_excluded) == 1
        assert claude_connection_plan.SUBSCRIPTION_HELD_DIAGNOSTIC in claude_excluded[0]["reason"]

        with manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK.set(False):
            finishing = await owner.start("chores", "仕上げ作業", str(tmp_path))

        assert finishing["engine"] == "claude"
        assert owner.sessions[finishing["session_id"]].claude_connection == "subscription"


@pytest.mark.asyncio
async def test_claude_all_connections_failed_reports_weekly_guard_and_keeps_started_session_unaffected(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_toolkit._agents_server import claude, claude_turns, manager, manager_start_lifecycle
    from agent_toolkit._atk import claude_connection_plan
    from agent_toolkit._testing.agents_server_support import install_backend
    from agent_toolkit._testing.agents_server_support_claude import FakeClaudeClient, ResultMessage, SystemMessage

    _prepare_weekly_guarded_credits(monkeypatch, [("claude", "sonnet[1m]", "low")])
    credit_failed = FakeClaudeClient(
        [
            [
                SystemMessage("claude-only-failed"),
                ResultMessage("Credit balance is too low · Add funds: clau.de/add-funds", is_error=True, api_error_status=400),
            ]
        ]
    )
    async with manager.AgentsServerManager() as owner:
        claude_backend = claude.ClaudeServerManager(
            owner.sessions,
            owner._condition,
            client_factory=lambda _options: credit_failed,
        )
        install_backend(owner, "claude", claude_backend)

        with manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK.set(True):
            result = await owner.start("chores", "公開作業", str(tmp_path))

        assert result["status"] == "failed"
        session = owner.sessions[result["session_id"]]
        assert isinstance(session.error, dict)
        assert claude_connection_plan.SUBSCRIPTION_HELD_DIAGNOSTIC in session.error["message"]
        assert "試した接続: credits" in session.error["message"]
        assert claude_turns.ClaudeTurns.unavailable_reason(session) is not None

        session.model_output_observed = True
        assert claude_turns.ClaudeTurns.unavailable_reason(session) is None
        session.model_output_observed = False
        session.turn_seq = 2
        assert claude_turns.ClaudeTurns.unavailable_reason(session) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("with_codex", [False, True], ids=["claude-only", "claude-and-codex"])
async def test_handoff_from_credit_shortage_uses_subscription_while_auth_error_still_excludes(
    tmp_path, monkeypatch: pytest.MonkeyPatch, with_codex: bool
) -> None:
    from agent_toolkit._agents_server import claude, manager, manager_start_lifecycle, session_handoff
    from agent_toolkit._testing.agents_server_support import FakeBackend, install_backend
    from agent_toolkit._testing.agents_server_support_claude import (
        AssistantMessage,
        FakeClaudeClient,
        ResultMessage,
        SystemMessage,
    )

    candidates = [("claude", "sonnet[1m]", "low")]
    if with_codex:
        candidates.append(("codex", "gpt-6.3-astra", "medium"))
    _prepare_weekly_guarded_credits(monkeypatch, [("claude", "sonnet[1m]", "low")])
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda predecessor, **_options: predecessor.prompt)

    credit_failed = FakeClaudeClient(
        [
            [
                SystemMessage("first"),
                ResultMessage("Credit balance is too low · Add funds: clau.de/add-funds", is_error=True, api_error_status=400),
            ]
        ]
    )
    sub_ok = FakeClaudeClient(
        [[SystemMessage("second"), AssistantMessage("完了"), ResultMessage("状態: completed\n結果: 完了")]]
    )
    clients = [credit_failed, sub_ok]
    async with manager.AgentsServerManager() as owner:
        claude_backend = claude.ClaudeServerManager(
            owner.sessions,
            owner._condition,
            client_factory=lambda _options: clients.pop(0),
        )
        install_backend(owner, "claude", claude_backend)
        if with_codex:
            install_backend(owner, "codex", FakeBackend(owner.sessions, "codex", "reply_started"))

        with manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK.set(True):
            failed = await owner.start("chores", "公開作業", str(tmp_path))
        assert failed["status"] == "failed"

        monkeypatch.setattr(atk_config, "parse_unresolved_model_candidates", lambda *_a, **_kw: list(candidates))
        handed = await owner.start_handoff(failed["session_id"])
        assert handed["engine"] == "claude"
        assert owner.sessions[handed["session_id"]].claude_connection == "subscription"

        if with_codex:
            sub_session = owner.sessions[handed["session_id"]]
            async with owner._condition:
                await owner._condition.wait_for(lambda: sub_session.result_available)
            for status_code in (401, 403):
                sub_session.status = "failed"
                sub_session.error = {"message": "authentication_error", "apiErrorStatus": status_code}
                sub_session.record_turn_completed()
                next_handed = await owner.start_handoff(sub_session.session_id)
                assert next_handed["engine"] == "codex"


@pytest.mark.asyncio
async def test_followup_to_retained_credit_shortage_session_continues_on_subscription(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_toolkit._agents_server import claude, manager, manager_start_lifecycle
    from agent_toolkit._testing.agents_server_support import install_backend
    from agent_toolkit._testing.agents_server_support_claude import (
        AssistantMessage,
        FakeClaudeClient,
        ResultMessage,
        SystemMessage,
    )

    _prepare_weekly_guarded_credits(monkeypatch, [("claude", "sonnet[1m]", "low")])
    credit_failed = FakeClaudeClient(
        [
            [
                SystemMessage("first"),
                ResultMessage("Credit balance is too low · Add funds: clau.de/add-funds", is_error=True, api_error_status=400),
            ]
        ]
    )
    sub_followup = FakeClaudeClient(
        [[SystemMessage("first"), AssistantMessage("完了"), ResultMessage("状態: completed\n結果: 完了")]]
    )
    clients = [credit_failed, sub_followup]
    async with manager.AgentsServerManager() as owner:
        claude_backend = claude.ClaudeServerManager(
            owner.sessions,
            owner._condition,
            client_factory=lambda _options: clients.pop(0),
        )
        install_backend(owner, "claude", claude_backend)

        with manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK.set(True):
            failed = await owner.start("chores", "公開作業", str(tmp_path))
        assert failed["status"] == "failed"

        reply = await owner.send_message(failed["session_id"], "続けて")
        assert reply["delivery"] == "reply_started"
        session = owner.sessions[failed["session_id"]]
        async with owner._condition:
            await owner._condition.wait_for(lambda: session.result_available and session.turn_seq == 2)
        assert session.status == "completed"
        assert session.claude_connection == "subscription"
        assert "完了" in session.agent_message
