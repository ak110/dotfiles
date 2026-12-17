from __future__ import annotations

import json
import os
import time

import pytest

from agent_toolkit._agents_server import api_credits, backends, manager_start
from agent_toolkit._atk import claude_connection, usage_refresh
from agent_toolkit._atk import config as atk_config
from agent_toolkit._atk import config_env as atk_config_env
from agent_toolkit._atk import config_settings as atk_config_settings
from agent_toolkit._atk.serve import process_loop_status
from agent_toolkit._common import claude_quota_guard, runtime_environment, usage_settings
from agent_toolkit._testing import isolation, limit_policies

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")


# 週の45%経過の観測。余裕幅は設定の半分になり、余裕幅10%なら閾値95%、20%なら90%になる。  # pyfltr: allow-comment
_HALF_MARGIN_REMAINING = 7 * 86400 * 55 // 100
# 週の始めより前の観測。経過0に切り詰め、閾値は設定どおりになる。  # pyfltr: allow-comment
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


@pytest.mark.parametrize(("percent", "remaining_seconds"), [(100.0, 86400), (80.0, 4 * 86400)])
def test_claude_weekly_quota_guard_blocks_exhausted_and_reached_unless_overridden(
    monkeypatch: pytest.MonkeyPatch, percent: float, remaining_seconds: int
) -> None:
    _record_claude_weekly(monkeypatch, percent=percent, remaining_seconds=remaining_seconds)
    with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により") as raised:
        manager_start.check_claude_quota("execute")
    next_action = raised.value.next_action or ""
    assert "claude_quota_override" in next_action
    assert "worker_quota" not in next_action
    # 越えるかは着手済みの作業の完成で判断し、新しい作業には使わない（2026-12-08の指示）。  # pyfltr: allow-comment
    assert "着手済みの作業" in next_action and "ユーザーに尋ねずに" in next_action and "緊急" not in next_action

    token = manager_start.CLAUDE_QUOTA_OVERRIDE.set("着手済みの差分の実行レビュー")
    try:
        manager_start.check_claude_quota("execute")
    finally:
        manager_start.CLAUDE_QUOTA_OVERRIDE.reset(token)


def test_claude_weekly_quota_guard_respects_decayed_margin_and_toggle_and_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=50.0, remaining_seconds=_HALF_MARGIN_REMAINING, now=2_000_000_000)
    manager_start.check_claude_quota("execute")

    _record_claude_weekly(monkeypatch, percent=51.0, remaining_seconds=_HALF_MARGIN_REMAINING, now=2_000_000_010)
    with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
        manager_start.check_claude_quota("execute")

    with monkeypatch.context() as scoped:
        limit_policies.use(scoped, "claude", reserve_percent=None)
        manager_start.check_claude_quota("execute")

    now = 2_000_000_000
    monkeypatch.setattr(time, "time", lambda: now + 5 * 86400)
    manager_start.check_claude_quota("execute")


def test_claude_weekly_quota_guard_allows_credits_and_safe_or_unobserved_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    manager_start.check_claude_quota("execute")
    _record_claude_weekly(monkeypatch, percent=20.0, remaining_seconds=2 * 86400)
    manager_start.check_claude_quota("execute")

    _record_claude_weekly(monkeypatch, percent=95.0, remaining_seconds=4 * 86400)
    atk_config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=credits-test\n"})
    manager_start.check_claude_quota("execute")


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
    monkeypatch.setattr(api_credits.time, "monotonic", lambda: now)
    api_credits.clear()
    try:
        first = runtime_environment.CallerContext(os.environ.copy(), tmp_path)
        other = runtime_environment.CallerContext(os.environ.copy(), tmp_path)
        with runtime_environment.bind(first):
            manager_start.check_claude_quota("execute")
            source = api_credits.credit_source(credit_reference)
            assert source is not None
            api_credits.record_shortage("claude", source=source)
        with runtime_environment.bind(other):
            assert not api_credits.shortage_active("claude")
            with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
                manager_start.check_claude_quota("execute")
            now += api_credits.CREDIT_SHORTAGE_TTL_SECONDS
            manager_start.check_claude_quota("execute")
        atk_config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=updated-credits-test\n"})
        with runtime_environment.bind(first):
            api_credits.record_shortage("claude", source=source)
        with runtime_environment.bind(other):
            manager_start.check_claude_quota("execute")
    finally:
        api_credits.clear()


_STALE_NOW = 2_000_000_000 + int(claude_quota_guard.STALE_SECONDS) + 60


def test_claude_guard_after_failed_refresh_judges_without_refetching(monkeypatch: pytest.MonkeyPatch) -> None:
    """取得が失敗し続けても、2回目の起動は取得を待たずに直近の観測で判定する。  pyfltr: allow-comment"""
    isolation.allow_usage_refresh(monkeypatch)
    _record_claude_weekly(monkeypatch, percent=100.0, remaining_seconds=86400)
    monkeypatch.setattr(time, "time", lambda: _STALE_NOW)
    calls: list[str] = []

    def failing(role: str) -> None:
        calls.append(role)
        raise ValueError("/usageが終了1で失敗した")

    monkeypatch.setattr(manager_start, "_fetch_claude_quota", failing)
    for _ in range(2):
        with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
            manager_start.check_claude_quota("execute")
    assert calls == ["delegate"]


@pytest.mark.parametrize(("refreshed", "blocked"), [(20.0, False), (100.0, True)])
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

    monkeypatch.setattr(manager_start, "_fetch_claude_quota", fetch)
    if blocked:
        with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
            manager_start.check_claude_quota("execute")
    else:
        manager_start.check_claude_quota("execute")
    assert calls == ["delegate"]


def test_claude_five_hour_forecast_over_limit_does_not_block_with_weekly_headroom(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=20, remaining_seconds=2 * 86400, five_hour_percent=95)
    manager_start.check_claude_quota("execute")


@pytest.mark.parametrize(("reserve", "blocked"), [(10, False), (20, True), (0, False)])
def test_claude_weekly_reserve_changes_the_blocking_boundary(
    monkeypatch: pytest.MonkeyPatch, reserve: int, blocked: bool
) -> None:
    _record_claude_weekly(monkeypatch, percent=85.0, remaining_seconds=_WEEK_START_REMAINING)
    limit_policies.use(monkeypatch, "claude", reserve_percent=reserve)
    if blocked:
        with pytest.raises(backends.StartCandidateUnavailable, match="閾値=80%"):
            manager_start.check_claude_quota("execute")
    else:
        manager_start.check_claude_quota("execute")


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
    with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
        manager_start.check_claude_quota("execute")


@pytest.mark.parametrize(("reserve", "blocked"), [(None, False), (10, True)])
def test_limit_policy_controls_the_guard(monkeypatch: pytest.MonkeyPatch, reserve: int | None, blocked: bool) -> None:
    _exhausted_weekly_for_account(monkeypatch)
    limit_policies.use(monkeypatch, "claude", reserve_percent=reserve)
    if blocked:
        with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
            manager_start.check_claude_quota("execute")
    else:
        manager_start.check_claude_quota("execute")


def test_limit_policy_reserve_changes_the_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=85.0, remaining_seconds=_WEEK_START_REMAINING)
    manager_start.check_claude_quota("execute")
    limit_policies.use(monkeypatch, "claude", reserve_percent=20)
    with pytest.raises(backends.StartCandidateUnavailable, match="閾値=80%"):
        manager_start.check_claude_quota("execute")


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [True, False])
async def test_start_follows_the_limit_policy_for_the_guard(tmp_path, monkeypatch, row):
    from agent_toolkit._agents_server import session_errors
    from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

    monkeypatch.setattr(
        atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "opus[1m]", "medium")]
    )
    _exhausted_weekly_for_account(monkeypatch)
    if row:
        limit_policies.use(monkeypatch, "claude", reserve_percent=None)

    async with _manager_with_fake("claude") as (manager, claude_backend):
        if row:
            result = await manager.start("execute", "作業", str(tmp_path))
            assert result["engine"] == "claude"
        else:
            with pytest.raises(session_errors.ActionableRuntimeError, match="Claude週次枠の保護"):
                await manager.start("execute", "作業", str(tmp_path))
    assert bool(claude_backend.start_calls) is row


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

    _record_claude_weekly(monkeypatch, percent=95.0, remaining_seconds=4 * 86400)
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
    """2026-12-10、取り置きが無効だと残量0%のCodexを起動できる候補に数え、従量課金へ移らずに終わった。  pyfltr: allow-comment"""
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


@pytest.mark.parametrize(("reserve", "retired", "stopped"), [(None, False, False), (10, True, True), (10, False, True)])
def test_process_loop_status_follows_the_limit_policy_for_the_guard(
    monkeypatch: pytest.MonkeyPatch, reserve: int | None, retired: bool, stopped: bool
) -> None:
    _exhausted_weekly_for_account(monkeypatch)
    _retired_values(row=retired, saved=retired)
    limit_policies.use(monkeypatch, "claude", reserve_percent=reserve)
    shown = process_loop_status.claude_guard_state(2_000_000_010)
    assert (isinstance(shown, str) and "週次枠の保護" in shown) is stopped
    if not stopped:
        assert shown is False
    # 保護を外していても、上限へ達した枠は効率の点検を早める。  pyfltr: allow-comment
    assert process_loop_status.claude_quota_pressed(2_000_000_010)


def test_process_loop_status_uses_the_limit_policy_reserve(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=85.0, remaining_seconds=_WEEK_START_REMAINING)
    usage_settings.record_metadata("claude", {"account": "guard-test", "contract": "max", "account_key": "key-a"})
    assert process_loop_status.claude_guard_state(2_000_000_010) is False
    limit_policies.use(monkeypatch, "claude", reserve_percent=20)
    shown = process_loop_status.claude_guard_state(2_000_000_010)
    assert isinstance(shown, str) and "閾値 80%" in shown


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
    assert claude_quota_guard.effective_threshold(90.0, window, now=1_000) == expected


@pytest.mark.parametrize(
    ("elapsed", "used", "stopped"),
    [
        (0.145, 14, False),
        (0.153, 14, False),
        (0.30, 60, True),
        (0.85, 93, False),
        (0.85, 94, False),
        (0.85, 95, True),
        (0.90, 99.9, False),
        (0.929, 95, False),
        (0.95, 99, False),
        (0.95, 100, True),
    ],
)
def test_weekly_pacing_and_release_share_the_boundary(monkeypatch, elapsed, used, stopped):
    now = 2_000_000_000
    _record_claude_weekly(monkeypatch, percent=used, remaining_seconds=round((1 - elapsed) * 7 * 86400), now=now)
    status = claude_quota_guard.status(enabled=True, threshold=90, now=now)
    assert status["blocked"] is stopped
    window, _ = claude_quota_guard.observed(now=now)
    assert window is not None
    release = claude_quota_guard.released_at(window, threshold=90, now=now)
    assert release is not None
    if stopped:
        with pytest.raises(backends.StartCandidateUnavailable) as caught:
            manager_start.check_claude_quota("execute")
        assert "temporary set claude_weekly_reserve" in (caught.value.next_action or "")
        assert release > now + 1
    else:
        manager_start.check_claude_quota("execute")
        assert release <= now + 1


@pytest.mark.parametrize("elapsed", [0.153, 0.145])
def test_early_week_boundary_does_not_block_and_config_usage_is_consistent(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], elapsed: float
) -> None:
    from agent_toolkit._testing.config_support import _main

    now = 2_000_000_000
    _record_claude_weekly(monkeypatch, percent=14.0, remaining_seconds=round((1 - elapsed) * 7 * 86400), now=now)
    status = claude_quota_guard.status(enabled=True, threshold=90.0, now=now)
    if elapsed == 0.153:
        assert status["threshold"] == 91.7
    assert status["blocked"] is False
    assert "リセットまでもつ見込み" in status["forecast"]
    manager_start.check_claude_quota("execute")

    assert _main(tmp_path, "config", "usage") == 0
    out = capsys.readouterr().out
    guard_line = next(line for line in out.splitlines() if line.startswith("Claude 週次のペース保護:"))
    assert "現在停止していない" in guard_line
    assert "現在停止中" not in guard_line
    assert "リセットまでもつ見込み" in guard_line


def test_pace_block_reason_and_non_blocking_exhausted_forecast(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_toolkit._common import display_time

    now = 2_000_000_000
    week = 7 * 86400
    remaining = round(0.70 * week)
    resets_at = now + remaining
    _record_claude_weekly(monkeypatch, percent=60.0, remaining_seconds=remaining, now=now)
    window, prediction = claude_quota_guard.observed(now=now)
    assert window is not None and prediction.kind == "exhausted"
    expected_at = display_time.format_display_time(prediction.at, weekday=True)
    expected_end = display_time.format_display_time(resets_at - 0.1 * week, weekday=True)
    status = claude_quota_guard.status(enabled=True, threshold=90.0, now=now)
    assert status["blocked"] is True
    assert expected_at in status["forecast"] and expected_end in status["forecast"]
    with pytest.raises(backends.StartCandidateUnavailable) as caught:
        manager_start.check_claude_quota("execute")
    message = str(caught.value)
    assert expected_at in message and expected_end in message

    # リセットより前に100%に達するが余裕幅が0になる時刻（0.90）より後の見込みは止めない。  pyfltr: allow-comment
    _record_claude_weekly(monkeypatch, percent=94.0, remaining_seconds=round(0.15 * week), now=now + 10)
    later = claude_quota_guard.status(enabled=True, threshold=90.0, now=now + 10)
    assert later["blocked"] is False
    assert "上限に達する見込み" in later["forecast"] and "停止していない" in later["forecast"]
    manager_start.check_claude_quota("execute")


@pytest.mark.asyncio
async def test_temporary_reserve_and_single_reply_override(tmp_path, monkeypatch):
    from agent_toolkit._agents_server import configured_model, mcp_tools
    from agent_toolkit._atk import config_usage
    from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

    _record_claude_weekly(monkeypatch, percent=60, remaining_seconds=423360)
    monkeypatch.setattr(atk_config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [("claude", "opus[1m]", "medium")])
    assert configured_model.claude_quota_block() is not None
    config_usage.update_temporary("claude_weekly_reserve", "off", "2033-05-18T03:34:20+00:00")
    async with _manager_with_fake("claude") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        result = await manager.start("execute", "作業", str(tmp_path))
        assert backend.start_calls
        seen = []

        async def observe(*_args, **_kwargs):
            seen.append(configured_model.claude_quota_block() is not None)
            return {"label": "作業", "delivery": "reply_started", "status": "running"}

        monkeypatch.setattr(manager, "send_message", observe)
        await mcp_tools.send_message(result["session_id"], "続行")
        monkeypatch.setattr(time, "time", lambda: 2_000_000_100)
        await mcp_tools.send_message(result["session_id"], "続行")
        await mcp_tools.send_message(result["session_id"], "修正", claude_quota_override="レビューの完了")
        await mcp_tools.send_message(result["session_id"], "続行")
        assert seen == [False, True, False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["start", "temporary", "override", "expired"])
async def test_weekly_reserve_connection_selection(tmp_path, monkeypatch, mode):
    import asyncio
    import datetime
    from types import SimpleNamespace

    from agent_toolkit._agents_server import claude, configured_model, manager, mcp_tools
    from agent_toolkit._testing.agents_server_support import (
        AssistantMessage,
        QueueClaudeClient,
        ResultMessage,
        SystemMessage,
        install_backend,
    )
    from agent_toolkit._testing.config_support import _main

    now = 2_000_000_000
    reset = now + 423360
    _record_claude_weekly(monkeypatch, percent=60, remaining_seconds=reset - now)
    monkeypatch.setattr(atk_config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [("claude", "opus[1m]", "medium")])
    assert configured_model.claude_quota_block() is not None
    until = datetime.datetime.fromtimestamp(reset, datetime.UTC).isoformat()
    assert _main(tmp_path, "config", "temporary", "set", "claude_weekly_reserve", "off", "--until", until) == 0
    assert configured_model.claude_quota_block() is None
    credit_file = tmp_path / "credits.env"
    credit_file.write_text("ANTHROPIC_API_KEY=credits-test\n", encoding="utf-8")
    subscription = claude_connection.Connection("subscription")
    order = (subscription,) if mode == "start" else (claude_connection.Connection("credits", str(credit_file)), subscription)
    monkeypatch.setattr(claude_connection, "candidates", lambda *_a, **_kw: claude_connection.Candidates(order))
    monkeypatch.setattr(claude, "_build_options", lambda *_a, **_kw: SimpleNamespace())

    def completed(message):
        return [SystemMessage("weekly-test"), AssistantMessage(message), ResultMessage("状態: completed\n結果: " + message)]

    turns = [completed("初回")]
    if mode == "expired":
        turns.append(completed("単発"))
    turns.append([ResultMessage("Credit balance is too low", is_error=True, api_error_status=400)])
    clients = iter(
        (
            QueueClaudeClient(turns),
            QueueClaudeClient([completed("再開")]),
        )
    )
    async with (
        asyncio.timeout(12),
        manager.AgentsServerManager() as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _: next(clients)) as backend,
    ):
        install_backend(owner, "claude", backend)
        monkeypatch.setattr(mcp_tools, "_MANAGER", owner)
        result = await owner.start("execute", "初回", str(tmp_path))
        await owner.activate_async()
        session = owner.sessions[result["session_id"]]
        assert (await owner.wait())["agent_message"].endswith("初回")
        if mode != "start":
            assert session.claude_connection == "credits"
            if mode in {"override", "expired"}:
                _record_claude_weekly(monkeypatch, percent=60, remaining_seconds=423360, now=reset + 1)
                assert configured_model.claude_quota_block() is not None
            if mode == "expired":
                await mcp_tools.send_message(session.session_id, "単発", claude_quota_override="レビューの完了")
                assert (await owner.wait())["agent_message"].endswith("単発")
            await mcp_tools.send_message(
                session.session_id, "続行", claude_quota_override="レビューの完了" if mode == "override" else None
            )
            final = await owner.wait()
            if mode == "expired":
                assert session.claude_connection == "credits"
                assert session.status == "failed"
                return
            assert final["agent_message"].endswith("再開")
        assert session.claude_connection == "subscription"
    _record_claude_weekly(monkeypatch, percent=60, remaining_seconds=423360, now=reset + 1)
    assert configured_model.claude_quota_block() is not None


@pytest.mark.asyncio
async def test_stage_model_type_on_handoff_and_role_launch_preserves_period_allocation_and_quota_guard(tmp_path, monkeypatch):
    import asyncio

    from agent_toolkit._agents_server import manager, mcp_tools
    from agent_toolkit._atk import config_resolution, config_settings
    from agent_toolkit._testing.agents_server_support import FakeBackend, _complete, install_backend

    _record_claude_weekly(monkeypatch, percent=80.0, remaining_seconds=4 * 86400)
    credit_file = tmp_path / "credits.env"
    credit_file.write_text("ANTHROPIC_API_KEY=credits-test\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CREDITS_ENV", "ANTHROPIC_API_KEY=credits-test\n")
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda role="delegate": claude_connection.Candidates(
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
    # 期間配分がsubscriptionを選んだ状態は、起動候補の選択があるときだけsubscriptionを先にして表す。  pyfltr: allow-comment
    monkeypatch.setattr(
        config_resolution,
        "connection_order",
        lambda engine, role: (
            ("subscription", "credits")
            if engine == "claude" and config_resolution._LAUNCH_CHOICE.get() is not None
            else ("credits", "subscription")
        ),
    )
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
        monkeypatch.setattr(mcp_tools, "_MANAGER", owner)

        # 役割文書起動へ工程名executeを明示しても、期間配分と週次枠の保護によりcreditsへ進まない。  pyfltr: allow-comment
        role_started = await mcp_tools.start(
            str(tmp_path),
            subagent_md_path="exec",
            extra_params={
                "担当種別": "実装担当",
                "対象WI": "20261213-202736-002.md",
                "実装範囲": "候補解決の修正",
                "書込担当一覧": "[]",
                "引き継ぎ記録先": f"{record_file}（新規）",
            },
            model_type="execute",
        )
        role_session = owner.sessions[role_started["session_id"]]
        assert role_session.engine == "agy"
        assert role_session.explicit_role_model is True
        assert not claude_backend.start_calls

        # handoff_fromへ工程名executeを渡しても、期間配分と週次枠の保護によりcreditsへ進まない。  pyfltr: allow-comment
        _complete(role_session, message="途中経過")
        role_session.result_delivered = True
        await asyncio.gather(*owner._candidate_tasks)
        handoff_started = await mcp_tools.start(
            handoff_from=role_session.session_id,
            handoff_record_only=True,
            model_type="execute",
        )
        successor = owner.sessions[handoff_started["session_id"]]
        assert successor.engine == "agy"
        assert successor.explicit_role_model is True
        assert not claude_backend.start_calls

        # モデル仕様の直接指定は期間配分を使わず、固定順のcreditsで起動する。  pyfltr: allow-comment
        direct = await mcp_tools.start(
            str(tmp_path),
            mode="delegate",
            prompt="直接指定の確認",
            model_type="claude:sonnet[1m]/medium",
            model_override="user_instruction",
        )
        assert owner.sessions[direct["session_id"]].engine == "claude"
        assert len(claude_backend.start_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("percent", [60.0, 100.0])
async def test_supervisor_orchestrator_launch_skips_only_the_pace_guard(tmp_path, monkeypatch, percent, caplog):
    from agent_toolkit._agents_server import launch_requests, mcp_tools, session_errors
    from agent_toolkit._atk.loop import supervisor as sv
    from agent_toolkit._atk.loop.supervisor_test import FakeOps
    from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

    monkeypatch.setattr(
        atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "opus[1m]", "medium")]
    )
    # 週の43%経過で使用率60%はペースの見込みだけで止まり、100%は上限到達で止まる。  pyfltr: allow-comment
    _record_claude_weekly(monkeypatch, percent=percent, remaining_seconds=4 * 86400)
    supervisor = sv.Supervisor(tmp_path / "supervisor", FakeOps(tmp_path))
    arguments = supervisor._arguments()  # noqa: SLF001
    (tmp_path / "supervisor" / sv.WORK_DIRECTORY).mkdir(parents=True, exist_ok=True)
    assert launch_requests.supervisor_launch(arguments["mode"], arguments["model_type"], arguments["label"])
    audit = supervisor._audit_arguments()  # noqa: SLF001
    assert not launch_requests.supervisor_launch(audit["mode"], audit.get("model_type"), audit.get("label"))
    caplog.set_level("INFO", logger="agent-toolkit.agents-server.configured-model")

    async with _manager_with_fake("claude") as (manager, claude_backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        if percent < 100:
            started = await mcp_tools.start(**arguments)
            assert manager.sessions[started["session_id"]].engine == "claude"
            assert "claude_quota_pace_exempt" in caplog.text
        else:
            with pytest.raises(session_errors.ActionableRuntimeError, match="Claude週次枠の保護"):
                await mcp_tools.start(**arguments)
        assert len(claude_backend.start_calls) == (1 if percent < 100 else 0)
        # 担当の起動と、同じ担当名・工程名でも自由本文の入口を通らない起動はペース保護のまま止まる。  pyfltr: allow-comment
        with pytest.raises(session_errors.ActionableRuntimeError, match="Claude週次枠の保護"):
            await manager.start("execute", "作業", str(tmp_path))
        with pytest.raises(session_errors.ActionableRuntimeError, match="Claude週次枠の保護"):
            await manager.start("orchestrate", "作業", str(tmp_path), label=launch_requests.SUPERVISOR_LABEL)
        assert len(claude_backend.start_calls) == (1 if percent < 100 else 0)


@pytest.mark.asyncio
async def test_pace_exempt_orchestrator_start_submit_requery_creates_one_session(tmp_path, monkeypatch):
    """ペース保護対象外のオーケストレーター起動で、start_submit再照会でも会話は1つ。  pyfltr: allow-comment"""
    import asyncio

    from mcp.types import CallToolRequestParams, CallToolResult, TextContent

    from agent_toolkit._agents_server import mcp_tools, service_start_requests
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
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        orig_start = claude_backend.start

        async def _slow_start(*args, **kwargs):
            nonlocal start_attempts
            start_attempts += 1
            entered.set()
            await release.wait()
            return await orig_start(*args, **kwargs)

        claude_backend.start = _slow_start  # type: ignore[method-assign]

        async def _dispatch(request: CallToolRequestParams) -> CallToolResult:
            started = await mcp_tools.start(**(request.arguments or {}))
            return CallToolResult(
                content=[TextContent(type="text", text="started")], is_error=False, structured_content=started
            )

        submitted = await requests.call(
            "supervisor-1",
            CallToolRequestParams(name="start_submit", arguments={"request_id": rid, "arguments": dict(arguments)}),
            _dispatch,
        )
        assert (submitted.structured_content or {}).get("request_status") == "pending"
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        polled = await requests.call(
            "supervisor-1", CallToolRequestParams(name="start_status", arguments={"request_id": rid}), _dispatch
        )
        assert (polled.structured_content or {}).get("request_status") == "pending"
        assert start_attempts == 1

        release.set()
        await asyncio.gather(*list(requests.tasks))
        completed = await requests.call(
            "supervisor-1", CallToolRequestParams(name="start_status", arguments={"request_id": rid}), _dispatch
        )
        assert (completed.structured_content or {}).get("request_status") == "started"
        assert start_attempts == 1
        assert len(claude_backend.start_calls) == 1
        assert len(manager.sessions) == 1
        await requests.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("percent", [60.0, 100.0])
async def test_allocation_review_launch_skips_only_the_pace_guard(tmp_path, monkeypatch, percent):
    from agent_toolkit._agents_server import mcp_tools, plugin_root, session_errors
    from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

    monkeypatch.setattr(
        atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "sonnet", "medium")]
    )
    _record_claude_weekly(monkeypatch, percent=percent, remaining_seconds=4 * 86400)
    document = plugin_root.SERVER_PLUGIN_ROOT / "skills/delegate/roles/allocation-review.subagent.md"
    async with _manager_with_fake("claude") as (manager, claude_backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        arguments = {"cwd": str(tmp_path), "subagent_md_path": "allocation-review", "whole_contract_path": str(document)}
        if percent < 100:
            started = await mcp_tools.start(**arguments)
            assert manager.sessions[started["session_id"]].engine == "claude"
        else:
            with pytest.raises(session_errors.ActionableRuntimeError, match="Claude週次枠の保護"):
                await mcp_tools.start(**arguments)
        # 同じ工程名でも見直し以外の起動はペース保護のまま止まる。  pyfltr: allow-comment
        with pytest.raises(session_errors.ActionableRuntimeError, match="Claude週次枠の保護"):
            await manager.start("review_fast", "作業", str(tmp_path))
        assert len(claude_backend.start_calls) == (1 if percent < 100 else 0)


@pytest.mark.parametrize(
    ("weekly", "five_hour", "expected"),
    [(100.0, 10.0, 86400), (50.0, 100.0, 3600), (100.0, 100.0, 86400), (99.0, 99.0, None)],
    ids=["weekly", "five-hour", "both-latest", "below"],
)
def test_limit_reached_reset_reads_only_reached_windows(
    monkeypatch: pytest.MonkeyPatch, weekly: float, five_hour: float, expected: int | None
) -> None:
    now = 1_999_999_980  # リセットの時刻は分の単位で記録される。  # pyfltr: allow-comment
    _record_claude_weekly(monkeypatch, percent=weekly, remaining_seconds=86400, five_hour_percent=five_hour, now=now)
    assert claude_quota_guard.limit_reached_reset(now=now) == (None if expected is None else now + expected)
    assert claude_quota_guard.limit_reached_reset(now=now + 86400) is None, "リセットの後は到達とみなさない"


def test_limit_reached_reset_without_an_observation_is_unknown() -> None:
    assert claude_quota_guard.limit_reached_reset(now=2_000_000_000) is None
