"""管理下の接続で同梱分から追加の支払いに移る場合を試す。  pyfltr: allow-comment"""

import json
import time
from types import SimpleNamespace

import pytest

from agent_toolkit._atk import (
    claude_connection,
    claude_usage_refresh,
    codex_connection,
    config_resolution,
    config_settings,
    usage_refresh,
)
from agent_toolkit._common import usage_settings
from agent_toolkit._testing import isolation
from agent_toolkit._testing.config_support import zero_credit_cap


def _observe(engine: str, **facts: object) -> None:
    usage_settings.record_metadata(
        engine,
        {
            "account": "fixture",
            "account_key": "fixture",
            "billing_account": "fixture",
            "billing_observed_at": time.time(),
            **facts,
        },
    )


@pytest.mark.parametrize("role", ["cli", "orchestrate", "delegate"])
@pytest.mark.parametrize(
    ("engine", "stopped", "continued"),
    [
        ("claude", {"extra_usage_enabled": False}, {"extra_usage_enabled": True}),
        (
            "codex",
            {"individual_limit": zero_credit_cap()},
            {"individual_limit": None, "credits": {"hasCredits": True, "unlimited": False}},
        ),
    ],
)
def test_subscription_stops_before_forbidden_payment(monkeypatch, role, engine, stopped, continued):
    monkeypatch.setenv(config_settings.config_env_name(f"{engine}_credits_permitted"), "false")
    _observe(engine, **stopped)
    assert config_resolution.connection_order(engine, role) == ("subscription",)
    _observe(engine, **continued)
    assert config_resolution.connection_order(engine, role) == ()
    if engine == "claude":
        assert not claude_connection.candidates(role).connections
        with pytest.raises(ValueError, match="支払い区分"):
            claude_connection.configured_connection("subscription")
        with pytest.raises(ValueError, match="支払い区分"):
            claude_connection.apply_current_settings(claude_connection.Connection("inherit"), role=role)
    else:
        assert codex_connection.provider_entries(role) == ()
        with pytest.raises(ValueError, match="支払い区分"):
            codex_connection.configured_provider("subscription")
        assert codex_connection.outside_order("openai", role, subscription_provider="openai")
        assert codex_connection.outside_order(None, role, subscription_provider=None)


@pytest.mark.parametrize(
    ("engine", "facts"),
    [
        ("claude", {"extra_usage_enabled": None}),
        ("claude", {"extra_usage_enabled": False, "billing_account": "other"}),
        ("claude", {"extra_usage_enabled": False, "billing_observed_at": 1}),
        ("codex", {"credits": None}),
        ("codex", {"credits": {"hasCredits": False, "unlimited": True}}),
        ("codex", {"credits": {"hasCredits": None, "unlimited": False}}),
        ("codex", {"credits": {"hasCredits": False, "unlimited": False}, "billing_account": "other"}),
    ],
)
def test_unconfirmed_stop_does_not_allow_subscription(engine, facts):
    _observe(engine, **facts)
    assert "subscription" not in config_resolution.allocation_kinds(engine)


def test_workspace_credit_requires_a_configured_connection(monkeypatch):
    _observe("codex", credits={"hasCredits": True, "unlimited": False})
    monkeypatch.setenv(config_settings.config_env_name("codex_credits_permitted"), "true")
    assert codex_connection.provider_entries("cli") == ()
    monkeypatch.setenv(config_settings.config_env_name("codex_credits_provider"), "credits")
    assert codex_connection.provider_entries("cli") == (("subscription", "openai"),)


@pytest.mark.parametrize(
    "credits,cap,expected",
    [
        ({"hasCredits": False, "unlimited": False, "balance": "0"}, None, False),
        (None, zero_credit_cap(), True),
        ({"hasCredits": True, "unlimited": False}, None, False),
        (None, None, False),
    ],
)
def test_initial_codex_read_never_sends_a_turn(monkeypatch, credits, cap, expected):
    isolation.allow_usage_refresh(monkeypatch)
    calls = []

    async def request(method, _params):
        calls.append(method)
        if method == "account/read":
            return {"account": {"type": "chatgpt"}, "workspaceRouting": {"chatgptAccountId": "fixture"}}
        assert method == "account/rateLimits/read"
        return {
            "accountId": "fixture",
            "rateLimits": {"individualLimit": cap, "credits": credits, "primary": {"usedPercent": 1}},
        }

    async def server(operation):
        return await operation(request)

    monkeypatch.setattr(usage_refresh.codex_models, "with_app_server", server)
    for role in ("cli", "orchestrate", "delegate"):
        assert bool(codex_connection.provider_entries(role)) is expected
    assert calls == ["account/read", "account/rateLimits/read"]


@pytest.mark.parametrize("enabled,expected", [(False, True), (True, False), (None, False)])
def test_initial_claude_read_never_sends_a_turn(monkeypatch, enabled, expected):
    isolation.allow_usage_refresh(monkeypatch)
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv[-1])
        if argv[-1] == "status":
            response = {"email": "test@example.test", "subscriptionType": "plan"}
        else:
            assert argv[-1] == "/usage"
            response = {"usage_report": {"rate_limits": {"limits": [], "extra_usage": {"is_enabled": enabled}}}}
        return SimpleNamespace(returncode=0, stdout=json.dumps(response))

    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    for role in ("cli", "orchestrate", "delegate"):
        assert bool(claude_connection.candidates(role).connections) is expected
    assert calls == ["status", "/usage"]


@pytest.mark.parametrize(
    "quota", [{}, {"accountId": "other"}, {"accountId": "fixture", "workspaceRouting": {"chatgptAccountId": "other"}}]
)
def test_codex_missing_or_conflicting_quota_identity_cannot_confirm_stop(quota):
    usage_refresh.record_codex(
        {**quota, "rateLimits": {"credits": {"hasCredits": False, "unlimited": False}, "individualLimit": zero_credit_cap()}},
        account="fixture",
    )
    assert "subscription" not in config_resolution.allocation_kinds("codex")


def test_missing_extra_usage_does_not_inherit_previous_stop():
    _observe("claude", extra_usage_enabled=False)
    usage_refresh.record_claude_report({"rate_limits": {"limits": []}}, account="fixture")
    assert "subscription" not in config_resolution.allocation_kinds("claude")


@pytest.mark.parametrize(
    ("cap", "identity", "allowed"),
    [
        ("0", "fixture", True),
        ("0.00", "fixture", True),
        ("0", None, False),
        ("0", "other", False),
        ("unlimited", "fixture", False),
        ("1", "fixture", False),
        (None, "fixture", False),
    ],
)
def test_zero_balance_does_not_establish_a_credit_cap(monkeypatch, cap, identity, allowed):
    monkeypatch.setenv(config_settings.config_env_name("codex_credits_permitted"), "false")
    bucket = {"limitId": "codex", "credits": {"hasCredits": False, "unlimited": False, "balance": "0"}}
    if cap is not None:
        bucket["individualLimit"] = {
            "unit": "credit",
            "limit": cap,
            "used": "0",
            "remainingPercent": 0,
            "resetsAt": int(time.time()) + 600,
        }
    usage_refresh.record_codex({"accountId": identity, "rateLimits": bucket}, account="fixture")
    for role in ("cli", "orchestrate", "delegate"):
        assert bool(codex_connection.provider_entries(role)) is allowed
    usage_refresh.record_codex({"accountId": "fixture", "rateLimits": {"limitId": "codex"}}, account="fixture")
    assert not codex_connection.provider_entries("delegate")


@pytest.mark.parametrize(
    "changes",
    [
        {"billing_account": "other"},
        {"billing_observed_at": 1},
        {"spendControlReached": True},
        {"credits": {"hasCredits": False, "unlimited": True, "balance": "0"}},
        {"credits": {"hasCredits": False, "unlimited": False, "balance": "1"}},
        {"credits": {"hasCredits": False, "unlimited": False}},
    ],
)
def test_remaining_subscription_requires_confirmed_empty_credit_and_current_account(changes):
    facts = {"credits": {"hasCredits": False, "unlimited": False, "balance": "0"}, "ordinaryUsageAllowed": True}
    _observe("codex", **(facts | changes))
    assert "subscription" not in config_resolution.allocation_kinds("codex")


def _record_codex_credits(credits: dict[str, object], identity: str = "fixture") -> None:
    usage_refresh.record_codex(
        {"accountId": identity, "ordinaryUsageAllowed": True, "rateLimits": {"limitId": "codex", "credits": credits}},
        account=identity,
    )


@pytest.mark.parametrize(
    ("history", "kept"),
    [
        ([{"balance": "0"}], True),
        ([{"balance": "0"}, {}], True),
        ([{"balance": "1"}], False),
        ([{"balance": "0"}, {"balance": "1"}], False),
        ([{"balance": "0", "hasCredits": True}], False),
        ([{"balance": "0", "unlimited": True}], False),
        ([], False),
    ],
)
def test_missing_balance_keeps_confirmed_empty_credit_of_same_account(history, kept):
    for changes in history:
        _record_codex_credits({"hasCredits": False, "unlimited": False} | changes)
    _record_codex_credits({"hasCredits": False, "unlimited": False})
    assert ("subscription" in config_resolution.allocation_kinds("codex")) is kept


def test_missing_balance_does_not_inherit_confirmation_of_other_account():
    _record_codex_credits({"hasCredits": False, "unlimited": False, "balance": "0"}, identity="other")
    _record_codex_credits({"hasCredits": False, "unlimited": False})
    assert "subscription" not in config_resolution.allocation_kinds("codex")
