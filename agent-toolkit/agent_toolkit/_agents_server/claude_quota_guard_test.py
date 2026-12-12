from __future__ import annotations

import json
import os
import time

import pytest

from agent_toolkit._agents_server import api_credits, backends, manager_start
from agent_toolkit._atk import claude_connection, usage_refresh
from agent_toolkit._atk import config as atk_config
from agent_toolkit._atk import config_settings as atk_config_settings
from agent_toolkit._atk.serve import process_loop_status
from agent_toolkit._common import claude_quota_guard, runtime_environment, usage_settings
from agent_toolkit._testing import isolation

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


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
    assert "claude_worker_quota_guard" not in next_action
    # 越えるかは着手済みの作業の完成で判断し、新しい作業には使わない（2026-12-08の指示）。  # pyfltr: allow-comment
    assert "着手済みの作業" in next_action and "ユーザーに尋ねずに" in next_action and "緊急" not in next_action

    token = manager_start.CLAUDE_QUOTA_OVERRIDE.set("着手済みの差分の実行レビュー")
    try:
        manager_start.check_claude_quota("execute")
    finally:
        manager_start.CLAUDE_QUOTA_OVERRIDE.reset(token)


def test_claude_weekly_quota_guard_respects_decayed_margin_and_toggle_and_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=42.5, remaining_seconds=_HALF_MARGIN_REMAINING, now=2_000_000_000)
    manager_start.check_claude_quota("execute")

    _record_claude_weekly(monkeypatch, percent=43.0, remaining_seconds=_HALF_MARGIN_REMAINING, now=2_000_000_010)
    with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
        manager_start.check_claude_quota("execute")

    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_GUARD", "false")
    manager_start.check_claude_quota("execute")
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_GUARD", raising=False)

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
            manager_start.check_claude_quota("execute")
            source = api_credits.credit_source(str(credit_file))
            assert source is not None
            api_credits.record_shortage("claude", source=source)
        with runtime_environment.bind(other):
            assert not api_credits.shortage_active("claude")
            with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
                manager_start.check_claude_quota("execute")
            now += api_credits.CREDIT_SHORTAGE_TTL_SECONDS
            manager_start.check_claude_quota("execute")
        credit_file.write_text("ANTHROPIC_API_KEY=updated-credits-test\n", encoding="utf-8")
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


@pytest.mark.parametrize(("margin", "blocked"), [("10", False), ("20", True), ("0", False), ("5.5", False)])
def test_claude_weekly_quota_margin_changes_the_blocking_boundary(
    monkeypatch: pytest.MonkeyPatch, margin: str, blocked: bool
) -> None:
    _record_claude_weekly(monkeypatch, percent=42.5, remaining_seconds=_HALF_MARGIN_REMAINING)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_MARGIN_PERCENT", margin)
    if blocked:
        with pytest.raises(backends.StartCandidateUnavailable, match="閾値=90%"):
            manager_start.check_claude_quota("execute")
    else:
        manager_start.check_claude_quota("execute")


@pytest.mark.parametrize("value", ["100", "-1", "101", "nan", "inf", "", "abc", "10%"])
def test_claude_weekly_quota_margin_rejects_out_of_range_values(value: str) -> None:
    with pytest.raises(ValueError, match="0以上100未満"):
        atk_config_settings.validate_mutable_setting("claude_worker_quota_margin_percent", value)


@pytest.mark.parametrize("value", ["0", "10", "20", "99.9"])
def test_claude_weekly_quota_margin_accepts_values_below_100(value: str) -> None:
    atk_config_settings.validate_mutable_setting("claude_worker_quota_margin_percent", value)


def _exhausted_weekly_for_account(monkeypatch: pytest.MonkeyPatch, account_key: str = "key-a") -> None:
    _record_claude_weekly(monkeypatch, percent=100.0, remaining_seconds=86400)
    usage_settings.record_metadata("claude", {"account": "guard-test", "contract": "max", "account_key": account_key})


def _guard_table(row: dict[str, str] | None, *, account: str = "claude:key-a", saved: str | None = None) -> None:
    """`saved`は廃止前の版が端末の保存値へ書いた値で、値の解決に使われないことを確かめるために置く。  pyfltr: allow-comment"""
    atk_config.save_mutable_settings({"account_settings": json.dumps({account: row} if row else {})})
    if saved is not None:
        path = atk_config_settings.config_file_path()
        path.write_text(
            json.dumps(atk_config_settings.load_config_strict() | {"claude_worker_quota_guard": saved}), encoding="utf-8"
        )


@pytest.mark.parametrize(
    ("row", "saved", "env", "blocked"),
    [
        ({"claude_worker_quota_guard": "false"}, None, None, False),
        (None, None, None, True),
        (None, "false", None, True),
        ({"claude_worker_quota_guard": "true"}, "false", None, True),
        ({"claude_worker_quota_guard": "false"}, "true", None, False),
        ({"claude_worker_quota_guard": "false"}, None, "true", True),
        ({"claude_worker_quota_guard": "true"}, None, "false", False),
    ],
)
def test_account_row_controls_the_guard_for_that_account(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, str] | None, saved: str | None, env: str | None, blocked: bool
) -> None:
    _exhausted_weekly_for_account(monkeypatch)
    _guard_table(row, saved=saved)
    if env is not None:
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_GUARD", env)
    if blocked:
        with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
            manager_start.check_claude_quota("execute")
    else:
        manager_start.check_claude_quota("execute")


def test_account_row_of_another_account_does_not_change_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    _exhausted_weekly_for_account(monkeypatch, "key-b")
    _guard_table({"claude_worker_quota_guard": "false"})
    with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
        manager_start.check_claude_quota("execute")


def test_account_row_margin_changes_the_threshold_for_that_account(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=42.5, remaining_seconds=_HALF_MARGIN_REMAINING)
    usage_settings.record_metadata("claude", {"account": "guard-test", "contract": "max", "account_key": "key-a"})
    manager_start.check_claude_quota("execute")
    _guard_table({"claude_worker_quota_margin_percent": "20"})
    with pytest.raises(backends.StartCandidateUnavailable, match="閾値=90%"):
        manager_start.check_claude_quota("execute")


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [True, False])
async def test_start_follows_the_account_row_for_the_guard(tmp_path, monkeypatch, row):
    from agent_toolkit._agents_server import session_errors
    from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

    monkeypatch.setattr(
        atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "opus[1m]", "medium")]
    )
    _exhausted_weekly_for_account(monkeypatch)
    _guard_table({"claude_worker_quota_guard": "false"} if row else None)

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
    monkeypatch.setenv(atk_config_settings.config_env_name("claude_usage_limit_wait"), "five-hour")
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
    ("observed_age", "reset_credits", "limit_type", "switched"),
    [
        (0, 0, "seven_day", True),
        (0, 1, "seven_day", False),
        (86400, 0, "seven_day", False),
        (0, 0, "five_hour", None),
    ],
    ids=["codex-limited", "codex-resettable", "codex-observation-stale", "claude-five-hour-waits"],
)
@pytest.mark.asyncio
async def test_claude_weekly_limit_moves_to_payg_when_codex_is_limited(
    tmp_path, monkeypatch: pytest.MonkeyPatch, model_type, provider, observed_age, reset_credits, limit_type, switched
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
        if switched:
            switched = False
    atk_config.save_mutable_settings(
        {
            "claude_payg_env": "ANTHROPIC_API_KEY=payg-test\n",
            "claude_payg_weekly_budget_usd": "50",
            "codex_payg_weekly_budget_usd": "0",
            "codex_payg_provider": "payg",
        }
    )
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_a, **_kw: True)
    for key, value in {
        "codex_worker_quota_guard": "false",
        "codex_auto_reset": "true",
        "codex_usage_limit_wait": "five-hour",
        "claude_usage_limit_wait": "five-hour",
    }.items():
        monkeypatch.setenv(atk_config_settings.config_env_name(key), value)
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

    assert held is (switched is not False)
    assert session.claude_connection == ("payg" if switched else "subscription")


@pytest.mark.parametrize(
    ("row", "saved", "stopped"),
    [
        ({"claude_worker_quota_guard": "false"}, "true", False),
        (None, "true", True),
        ({"claude_worker_quota_guard": "true"}, "false", True),
        (None, "false", True),
    ],
)
def test_process_loop_status_follows_the_account_row_for_the_guard(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, str] | None, saved: str, stopped: bool
) -> None:
    _exhausted_weekly_for_account(monkeypatch)
    _guard_table(row, saved=saved)
    shown = process_loop_status._usage(2_000_000_010)["Claude"]  # pylint: disable=protected-access
    assert (isinstance(shown, str) and "週次枠の保護" in shown) is stopped
    if not stopped:
        assert shown is False


def test_process_loop_status_uses_the_account_rows_margin(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=42.5, remaining_seconds=_HALF_MARGIN_REMAINING)
    usage_settings.record_metadata("claude", {"account": "guard-test", "contract": "max", "account_key": "key-a"})
    assert process_loop_status._usage(2_000_000_010)["Claude"] is False  # pylint: disable=protected-access
    _guard_table({"claude_worker_quota_margin_percent": "20"})
    shown = process_loop_status._usage(2_000_000_010)["Claude"]  # pylint: disable=protected-access
    assert isinstance(shown, str) and "閾値 90%" in shown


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
