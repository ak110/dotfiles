from __future__ import annotations

import contextlib
import datetime
import json

import pytest

from agent_toolkit._atk import claude_connection, config_resolution, config_screen, config_settings
from agent_toolkit._atk import config as config_module
from agent_toolkit._common import payg_budget, payg_ledgers, payg_spending
from agent_toolkit._testing.config_support import (
    _CONNECTION_KEYS,
    _config_file,
    _isolate_platformdirs,
    _isolate_serve_environment_fixture,
    _main,
    _write_config,
    observe_stopping_subscriptions,
)


@pytest.fixture(autouse=True)
def _observe_accounts(_isolate_platformdirs: None) -> None:
    observe_stopping_subscriptions()


__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]


def test_connection_keys_show_get_set_and_validate(tmp_path, capsys):
    assert _main(tmp_path, "config", "show") == 0
    shown = dict(line.split(" ", 1) for line in capsys.readouterr().out.splitlines())
    assert {key: shown[key] for key in _CONNECTION_KEYS} == {
        "codex_payg_provider": "",
        "claude_payg_weekly_budget_usd": "0",
        "codex_payg_weekly_budget_usd": "0",
        "claude_code_mode": "true",
    }
    assert not config_module.connections_configured("claude")
    assert not config_module.connections_configured("codex")
    for key, value, expected in (
        ("codex_payg_provider", "my-payg", "my-payg"),
        ("claude_payg_weekly_budget_usd", "25.5", "25.5"),
        ("codex_payg_weekly_budget_usd", "unlimited", "unlimited"),
        ("claude_code_mode", "false", "false"),
    ):
        assert _main(tmp_path, "config", "set", key, value) == 0
        assert not capsys.readouterr().err
        assert _main(tmp_path, "config", "get", key) == 0
        assert capsys.readouterr().out == expected + "\n"
    assert config_module.connections_configured("codex")
    before = _config_file(tmp_path).read_bytes()
    for key, value in (
        ("claude_payg_weekly_budget_usd", ""),
        ("codex_payg_weekly_budget_usd", "-1"),
        ("claude_payg_weekly_budget_usd", "abc"),
        ("claude_code_mode", "yes"),
        ("codex_payg_provider", "my payg"),
    ):
        assert _main(tmp_path, "config", "set", key, value) == 2
        assert "設定値の書式が不正" in capsys.readouterr().err
    assert _config_file(tmp_path).read_bytes() == before


@pytest.mark.parametrize(
    "key",
    ("claude_orchestrator_connections", "serve_web_push", "codex_explicit_credits_provider", "unknown_custom_key"),
)
def test_unknown_and_removed_keys_are_ignored_when_loading(tmp_path, capsys, key):
    for arguments in (("get", key), ("set", key, "value")):
        assert _main(tmp_path, "config", *arguments) == 2
        err = capsys.readouterr().err
        assert key in err
    _write_config(tmp_path, {key: "value"})
    assert _main(tmp_path, "config", "show") == 0
    assert key not in [line.split(" ", 1)[0] for line in capsys.readouterr().out.splitlines()]
    shared = tmp_path / "atk-config.json"
    shared.write_text(json.dumps({key: "value", "execute_model": "codex:sol/high"}), encoding="utf-8")
    assert config_settings.load_shared_settings(shared) == {"execute_model": "codex:sol/high"}


@pytest.fixture
def _credit_connections(monkeypatch):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CREDITS_ENV", "ANTHROPIC_API_KEY=credits-test")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_CREDITS_PROVIDER", "credits-test")


@pytest.mark.usefixtures("_credit_connections")
def test_fixed_connection_order_and_payg_budget(monkeypatch):
    assert config_module.connection_order("claude", "cli") == ("subscription",)
    assert config_module.connection_order("claude", "orchestrate") == ("credits", "subscription")
    assert config_module.connection_order("claude", "delegate") == ("credits", "subscription")
    assert config_module.connection_order("codex", "cli") == ("subscription",)
    assert config_module.connection_order("codex", "orchestrate") == ("credits", "subscription")
    assert config_module.connection_order("codex", "delegate") == ("credits", "subscription")

    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "20")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "20")
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 5.0)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    assert config_module.connection_order("claude", "cli") == ("payg", "subscription")
    assert config_module.connection_order("codex", "cli") == ("payg", "subscription")
    assert config_module.connection_order("claude", "orchestrate") == ("credits", "subscription", "payg")
    assert config_module.connection_order("claude", "delegate") == ("credits", "subscription", "payg")
    assert config_module.connection_order("codex", "orchestrate") == ("credits", "subscription", "payg")
    assert config_module.connection_order("codex", "delegate") == ("credits", "subscription", "payg")

    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 12.0)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    assert config_module.connection_order("claude", "cli") == ("subscription", "payg")
    assert config_module.connection_order("codex", "cli") == ("subscription", "payg")
    assert config_module.connection_order("claude", "cli", orchestrator_prefer_payg=True) == (
        "payg",
        "subscription",
    )
    assert config_module.connection_order("codex", "cli", orchestrator_prefer_payg=True) == ("payg", "subscription")

    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 20.0)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    assert config_module.connection_order("claude", "cli", orchestrator_prefer_payg=True) == ("subscription",)
    assert config_module.connection_order("claude", "delegate") == ("credits", "subscription")


@pytest.mark.usefixtures("_credit_connections")
def test_each_product_budget_ignores_the_other_products_budget_and_spend(monkeypatch):
    spend = {"claude": 50.0, "codex": 5.0}
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda engine, **_kwargs: spend[engine])
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "0")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "20")
    assert config_module.connection_order("claude", "delegate") == ("credits", "subscription")
    assert config_module.connection_order("codex", "delegate") == ("credits", "subscription", "payg")

    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "60")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "6")
    assert config_module.connection_order("claude", "delegate") == ("credits", "subscription", "payg")
    assert config_module.connection_order("codex", "delegate") == ("credits", "subscription", "payg")
    spend["codex"] = 6.0
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    assert config_module.connection_order("codex", "delegate") == ("credits", "subscription")
    assert config_module.connection_order("claude", "delegate") == ("credits", "subscription", "payg")


@pytest.mark.usefixtures("_credit_connections")
def test_unposted_reservations_remove_payg_only_from_the_reserved_product(monkeypatch, tmp_path):
    monkeypatch.setattr(payg_budget, "monotonic", lambda: 100.0)
    spending = payg_spending.Spending(tmp_path / "wallet", "host-a")
    monkeypatch.setattr(payg_spending, "_default", spending)
    monkeypatch.setattr(spending, "estimate_usd", lambda _engine, _model, _role: 15.0)
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 5.0)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "20")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "20")
    assert config_module.connection_order("claude", "delegate") == ("credits", "subscription", "payg")
    config_resolution.open_payg_turn("claude", launch="running", turn="1", model="any", role="orchestrate")
    assert config_resolution.payg_budget_status("claude").reserved_usd == 15.0
    assert config_module.connection_order("claude", "delegate") == ("credits", "subscription")
    assert config_module.connection_order("codex", "delegate") == ("credits", "subscription", "payg")


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, "imminent"),
        ({"used_percent": 20}, "sufficient"),
        ({"used_percent": 100}, "reached"),
        ({"usage_observed_at": 10_001, "used_percent": 100}, "unknown"),
        ({"usage_observed_at": 9_099, "used_percent": 100}, "unknown"),
        ({"account": "another", "used_percent": 100}, "unknown"),
        ({"contract": "another", "used_percent": 100}, "unknown"),
        ({"scope": "another", "used_percent": 100}, "unknown"),
        ({"resets_at": 10_000, "used_percent": 100}, "unknown"),
    ],
)
def test_claude_pressure_uses_only_fresh_matching_active_windows(overrides, expected):
    profile = {"account": "member", "contract": "max"}
    window = {
        **profile,
        "scope": "all",
        "engine": "claude",
        "window_id": "five_hour",
        "observed_at": 10_000,
        "duration_seconds": 18_000,
        "resets_at": 21_000,
        "used_percent": 90,
        **overrides,
    }
    assert config_resolution.claude_cli_subscription_pressure({"windows": [window]}, profile, 10_000) == expected


def test_subscription_requires_oauth_without_api_env(tmp_path, monkeypatch):
    config_module.save_mutable_settings({"claude_payg_env": "ANTHROPIC_API_KEY=unused-payg\n"})
    available = claude_connection.subscription_available
    monkeypatch.setattr(
        claude_connection,
        "subscription_available",
        lambda env, **kwargs: available(env, platform="linux", **kwargs),
    )
    with pytest.raises(ValueError, match="claude auth login"):
        claude_connection.candidates(
            "orchestrator", env={"ANTHROPIC_API_KEY": "parent-api", "CLAUDE_CONFIG_DIR": str(tmp_path / "empty-auth")}
        ).require_first()


def test_explicit_claude_payg_checks_budget_and_does_not_select_credits(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "0")
    assert _main(tmp_path, "config", "set", "claude_payg_env", "ANTHROPIC_API_KEY=payg-test") == 0
    assert _main(tmp_path, "config", "set", "claude_credits_env", "ANTHROPIC_API_KEY=credits-test") == 0
    with pytest.raises(ValueError, match="週予算"):
        claude_connection.configured_connection("payg")

    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    assert claude_connection.configured_connection("payg").kind == "payg"
    assert claude_connection.configured_connection("credits").kind == "credits"
    with pytest.raises(ValueError, match="対話起動"):
        claude_connection.configured_connection("credits", interactive=True)


def test_codex_credits_lead_every_order_except_cli_sessions(monkeypatch):
    from agent_toolkit._atk import codex_connection

    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_CREDITS_PROVIDER", "credits-only")
    assert codex_connection.managed()
    assert codex_connection.provider_entries("delegate") == (("credits", "credits-only"), ("subscription", "openai"))
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_PROVIDER", "paid")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    assert codex_connection.provider_entries("delegate") == (
        ("credits", "credits-only"),
        ("subscription", "openai"),
        ("payg", "paid"),
    )
    assert codex_connection.provider_entries("orchestrate") == codex_connection.provider_entries("delegate")
    assert "credits" not in dict(codex_connection.provider_entries("cli"))
    run_skill, _ = codex_connection.orchestrator_providers({}, role="orchestrate")
    assert run_skill == (("payg", "paid"),)
    for cli in (False, True):
        assert codex_connection.outside_order("credits-only", "orchestrate", subscription_provider=None, cli=cli) is cli
        assert not codex_connection.outside_order("paid", "orchestrate", subscription_provider=None, cli=cli)
    assert codex_connection.configured_provider("credits") == "credits-only"
    assert codex_connection.recorded_explicit_kind("credits-only", None) == "credits"
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_CREDITS_PROVIDER", "openai")
    with pytest.raises(ValueError, match="config.toml"):
        codex_connection.configured_provider("credits")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_CREDITS_PROVIDER", "paid")
    with pytest.raises(ValueError, match="config.toml"):
        codex_connection.configured_provider("credits")
    with pytest.raises(ValueError, match="同じプロバイダーID"):
        codex_connection.provider_entries("delegate")


@pytest.mark.parametrize(("other", "posted", "room"), [(80, 10, 10), (0, 85, 15), (80, 3, 10)])
def test_connection_order_uses_remaining_estimate(monkeypatch, tmp_path, other, posted, room):
    now = datetime.datetime(2026, 12, 9, 12, tzinfo=datetime.UTC)
    spending = payg_spending.Spending(tmp_path / "wallet", "host-a", clock=lambda: now)
    monkeypatch.setattr(payg_spending, "_default", spending)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "100")
    monkeypatch.setattr(payg_budget, "monotonic", lambda: 100.0)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    amounts = {None: 0, "running": 10, "too": room + 1, "fits": room}
    monkeypatch.setattr(spending, "estimate_usd", lambda engine, model, role: amounts[model])

    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda *_args, **_kwargs: other)
    charges = payg_ledgers.Charges({"r": (now.timestamp(), posted)}, True)
    monkeypatch.setattr(payg_ledgers, "session_charges", lambda *_args, **_kwargs: {"s": charges})
    running = config_resolution.open_payg_turn(
        "claude", launch="running", turn="1", model="running", role="delegate", session_id="s"
    )
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda *_args, **_kwargs: other + posted)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    assert "payg" in config_module.connection_order("claude", "delegate")
    with pytest.raises(payg_spending.Refused):
        config_resolution.open_payg_turn("claude", launch="too", turn="1", model="too", role="delegate")
    config_resolution.open_payg_turn("claude", launch="fits", turn="1", model="fits", role="delegate")
    assert "payg" not in config_module.connection_order("claude", "delegate")
    spending.end(running, "finished")
    spending.refresh("claude")
    assert config_resolution.payg_budget_status("claude").reserved_usd == room


@pytest.mark.parametrize("screen", [False, True])
@pytest.mark.parametrize(
    ("saved", "key", "value", "accepted"),
    [
        ({"codex_payg_provider": "mine"}, "codex_credits_provider", "mine", False),
        ({"codex_credits_provider": "mine"}, "codex_payg_provider", "mine", False),
        ({}, "codex_credits_provider", "openai", False),
        ({"codex_payg_provider": "mine"}, "codex_credits_provider", "other", True),
        ({}, "codex_payg_provider", "openai", True),
        ({"codex_credits_provider": "mine", "codex_payg_provider": "mine"}, "codex_payg_provider", "", True),
        ({"codex_credits_provider": "openai"}, "codex_payg_provider", "mine", True),
    ],
)
def test_codex_providers_that_cannot_be_used_are_not_saved(tmp_path, capsys, saved, key, value, accepted, screen):
    _write_config(tmp_path, saved)
    if screen:
        payload = {"action": "set", "key": key, "value": value}
        with contextlib.nullcontext() if accepted else pytest.raises(ValueError, match="config.toml"):
            config_screen.update_settings(payload)
    else:
        assert (_main(tmp_path, "config", "set", key, value) == 0) is accepted
        assert ("config.toml" in capsys.readouterr().err) is not accepted
    assert config_module.resolve_mutable_setting(key) == (value if accepted else saved.get(key, ""))


@pytest.mark.parametrize("only_in_catalog", [False, True], ids=["契約外のモデル", "クレジットの一覧だけにあるモデル"])
def test_cli_candidates_exclude_models_only_credits_can_use(monkeypatch, only_in_catalog):
    from agent_toolkit._atk import config_resolution, config_stage_models, orchestrator

    only_credits, covered = "claude:fable/high", "claude:opus/high"
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CREDITS_ENV", "ANTHROPIC_API_KEY=test\n")
    monkeypatch.setattr(config_resolution, "allocation_kinds", lambda _engine: frozenset({"credits", "subscription"}))
    monkeypatch.setattr(
        config_resolution, "subscription_covers_model", lambda _engine, model: only_in_catalog or model != "fable"
    )
    if only_in_catalog:
        catalogs = {"credits": {"fable": None, "opus": None}, "subscription": {"opus": None}}
        monkeypatch.setattr(config_stage_models, "connection_catalog", lambda _engine, kind, **_kwargs: catalogs.get(kind))
    config_module.save_mutable_settings({"orchestrate_models": f"{only_credits},{covered},codex:luna/low"})
    monkeypatch.setattr(config_module, "resolve_available_catalog", lambda candidates: (candidates, {}))
    delegated = config_module.parse_unresolved_model_candidates("orchestrate", launch_kind="delegate")
    run_skill = orchestrator.resolve_specs(rerun_action="再実行する", raise_error=True)
    assert [model for engine, model, _ in delegated if engine == "claude"] == ["fable", "opus"]
    assert [model for engine, model, _ in run_skill if engine == "claude"] == ["opus"]
