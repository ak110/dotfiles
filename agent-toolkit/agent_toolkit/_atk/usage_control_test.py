from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from agent_toolkit._atk import config_usage, usage_control
from agent_toolkit._common import model_catalog, usage_allocation, usage_observation, usage_settings
from agent_toolkit._testing.config_support import (
    _isolate_platformdirs,
    _isolate_serve_environment_fixture,
    _main,
    _write_config,
)

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]


def _seed():
    store = usage_control.local_store()
    now = time.time()
    usage_settings.record_metadata("codex", {"account": "fixture", "contract": "pro", "reset_available_count": 0})
    row = usage_allocation.Observation(
        engine="codex",
        account="fixture",
        observed_at=now,
        windows=(usage_observation.QuotaWindow("codex", "fixture", "codex:secondary", 10, now + 3600, now),),
    )
    assert store.record_inputs(store.snapshot().revisions, permissions=(), observations=(row,))
    return store


@pytest.mark.parametrize("fast", ["true", "false", "auto"])
def test_migrate_only_once_with_temporary_budget_and_revocation(tmp_path: Path, fast: str):
    store = _seed()
    values = {
        "execute_model": "codex:test/high",
        "codex_payg_weekly_budget_usd": "100",
        "account_settings": json.dumps(
            {
                "codex:fixture": {
                    "codex_auto_reset": "true",
                    "codex_fast_mode": fast,
                    "codex_worker_quota_guard": "false",
                    "codex_usage_limit_wait": "always",
                }
            }
        ),
    }
    _write_config(tmp_path, values)
    config_usage.update_temporary("codex_payg_weekly_budget_usd", "0", None)
    snapshot = usage_control.synchronize(store)
    assert snapshot.cutover and len(snapshot.cutover.initial_models) == 7
    assert dict(snapshot.cutover.initial_models)["execute"] == "codex:test/high"
    (row,) = snapshot.permissions
    assert row.codex_auto_reset and row.account.subscription and not row.account.credits
    assert row.account.payg and row.account.payg.weekly_budget_usd == 0
    assert "fast" not in row.model_dump_json()
    assert [
        (limit["wait"], limit["reserve_percent"], limit["origin"]) for limit in usage_control.projection(snapshot)["limits"]
    ] == [
        ("always", 10, "initial"),
        ("five-hour", None, "initial"),
    ]
    settings = json.loads(values["account_settings"])
    settings["codex:fixture"]["codex_subscription_permitted"] = "false"
    _write_config(tmp_path, values | {"execute_model": "codex:later/low", "account_settings": json.dumps(settings)})
    config_usage.update_temporary(None, None, None)
    again = usage_control.synchronize(store)
    assert again.cutover == snapshot.cutover
    assert not again.permissions[0].account.subscription
    payg = again.permissions[0].account.payg
    assert payg and payg.weekly_budget_usd == 100
    assert usage_control.synchronize(store) == again


def test_public_review_round_trip(tmp_path: Path, capsys, monkeypatch):
    store = _seed()
    monkeypatch.setattr(model_catalog, "cached", lambda engine: {"fixture": ["high"]} if engine == "codex" else None)

    def run(action, *args):
        assert _main(tmp_path, "config", "usage", "--allocation", action, *args) == 0
        return json.loads(capsys.readouterr().out)

    assert run("snapshot")["cutover"] is None
    result = run("claim")
    assert result["claim"] and not usage_control.review_due()
    assert not run("claim")["claim"]
    source = tmp_path / "decision.json"
    candidate = {
        "account": "fixture",
        "engine": "codex",
        "payment": "subscription",
        "model": "fixture",
        "effort": "high",
        "stage": "execute",
    }

    def write(**changes):
        source.write_text(
            json.dumps(
                {
                    "claim": result["claim"],
                    "decision": {
                        "reason": "期限と精度を優先",
                        "next_review_at": time.time() + 300,
                        "candidates": [candidate | changes],
                    },
                }
            )
        )

    before = store.snapshot()
    for bad in ({"model": "unknown"}, {"effort": "low"}, {"payment": "credits"}, {"payment": "payg"}, {"account": "other"}):
        write(**bad)
        with pytest.raises(ValueError):
            usage_control.review("commit", source)
        assert store.snapshot() == before
    write()
    saved = run("commit", "--decision-file", str(source))
    assert saved["current"] and saved["plan_revision"] == 1
    assert run("claim")["claim"] is None
    assert _main(tmp_path, "config", "usage", "--json") == 0
    assert json.loads(capsys.readouterr().out)["allocation"] == saved
    assert config_usage.usage_display_snapshot(usage_observation.snapshot(), {})["allocation"] == saved
    monkeypatch.setattr(model_catalog, "cached", lambda _: {"fixture": ["low"]})
    assert usage_control.review_due()
    assert not usage_control.projection()["current"]
    with pytest.raises(ValueError, match="判断材料"):
        usage_control.review("commit", source)
    result = run("claim")
    assert result["claim"]
    monkeypatch.setattr(model_catalog, "cached", lambda _: {"fixture": ["high"]})
    write()
    with pytest.raises(ValueError, match="判断材料"):
        usage_control.review("commit", source)
    assert run("claim")["claim"]


def test_withdraw_budget_after_claim(tmp_path: Path):
    store = _seed()
    _write_config(tmp_path, {"codex_payg_weekly_budget_usd": "unlimited"})
    result = usage_control.review("claim", None)
    _write_config(tmp_path, {"codex_payg_weekly_budget_usd": "0"})
    source = tmp_path / "decision.json"
    source.write_text(
        json.dumps({"claim": result["claim"], "decision": {"reason": "旧版", "next_review_at": time.time() + 60}})
    )
    with pytest.raises(ValueError, match="判断材料"):
        usage_control.review("commit", source)
    assert store.snapshot().last_decision is None
    assert usage_control.review("claim", None)["claim"] is not None


def _permit(tmp_path: Path, values: dict[str, str], **permitted: str) -> None:
    row = {f"codex_{kind}_permitted": value for kind, value in permitted.items()}
    _write_config(tmp_path, values | {"account_settings": json.dumps({"codex:fixture": row})})


def test_launch_uses_saved_candidates_and_current_permissions(tmp_path: Path, monkeypatch):
    from agent_toolkit._atk import config, config_resolution

    values = {
        "execute_model": "codex:configured/low",
        "codex_credits_provider": "credits-fixture",
        "codex_payg_weekly_budget_usd": "0",
    }
    _write_config(tmp_path, values)
    usage_settings.record_metadata("codex", {"account": "fixture", "contract": "pro", "reset_available_count": 0})
    assert config_resolution.connection_order("codex", "delegate") == ("credits", "subscription")
    store = _seed()
    monkeypatch.setattr(model_catalog, "cached", lambda engine: {"fixture": ["high"]} if engine == "codex" else None)
    claim = usage_control.review("claim", None)["claim"]
    (row,) = store.snapshot().permissions
    assert row.account.subscription and row.account.credits
    source = tmp_path / "decision.json"
    candidate = {"stage": "execute", "engine": "codex", "account": "fixture", "model": "fixture", "effort": "high"}
    source.write_text(
        json.dumps(
            {
                "claim": claim,
                "decision": {
                    "reason": "精度を優先",
                    "next_review_at": time.time() + 300,
                    "candidates": [candidate | {"payment": "subscription"}],
                },
            }
        )
    )
    usage_control.review("commit", source)
    assert config.parse_unresolved_model_candidates("execute") == [("codex", "fixture", "high")]
    assert config_resolution.connection_order("codex", "delegate") == ("subscription", "credits")
    assert config.parse_unresolved_model_candidates("review") == config.parse_stage_model_candidates(
        config_resolution.resolve_mutable_setting("review_model")
    )
    assert config.parse_unresolved_model_candidates("codex:explicit/low") == [("codex", "explicit", "low")]
    monkeypatch.setattr(config_resolution, "temporary_settings", lambda: {"execute_model": "codex:temporary/low"})
    assert config.parse_unresolved_model_candidates("execute") == [("codex", "temporary", "low")]
    monkeypatch.setattr(config_resolution, "temporary_settings", dict)
    monkeypatch.setenv(config._config_env_name("execute_model"), "codex:environment/low")
    assert config.parse_unresolved_model_candidates("execute") == [("codex", "environment", "low")]
    monkeypatch.delenv(config._config_env_name("execute_model"))
    assert config.parse_unresolved_model_candidates("execute") == [("codex", "fixture", "high")]
    _permit(tmp_path, values, credits="false")
    assert config_resolution.connection_order("codex", "delegate") == ("subscription",)
    assert config.parse_unresolved_model_candidates("execute") == [("codex", "fixture", "high")]
    _permit(tmp_path, values, subscription="false", credits="false")
    assert config_resolution.connection_order("codex", "delegate") == ()
    assert config.parse_unresolved_model_candidates("execute") == [("codex", "configured", "low")]
    usage_settings.record_metadata("codex", {"account": "other", "contract": "pro", "reset_available_count": 0})
    assert config_resolution.connection_order("codex", "delegate") == ("subscription",)


@pytest.mark.parametrize(
    ("before", "after", "explicit", "expected"),
    [
        ("credits-fixture", "credits-fixture", "inherit", ("credits", "subscription")),
        ("credits-fixture", "credits-fixture", "false", ("subscription",)),
        ("", "credits-new", "inherit", ("subscription",)),
        ("", "credits-new", "true", ("credits", "subscription")),
    ],
    ids=["existing", "forbidden", "new", "explicit"],
)
def test_migration_inherits_only_credits_usable_before(tmp_path: Path, before, after, explicit, expected):
    from agent_toolkit._atk import config_resolution

    store = _seed()
    _write_config(tmp_path, {"codex_credits_provider": before} if before else {})
    migrated = usage_control.synchronize(store)
    assert migrated.cutover
    row = {"codex_credits_permitted": explicit}
    _write_config(tmp_path, {"codex_credits_provider": after, "account_settings": json.dumps({"codex:fixture": row})})
    again = usage_control.synchronize(store)
    assert again.cutover == migrated.cutover
    assert config_resolution.connection_order("codex", "delegate") == expected
    assert again.permissions[0].account.credits is ("credits" in expected)


def test_unknown_account_does_not_inherit_credits(tmp_path: Path):
    from agent_toolkit._atk import config_resolution

    _write_config(tmp_path, {"codex_credits_provider": "credits-fixture"})
    assert config_resolution.connection_order("codex", "delegate") == ("subscription",)


def test_unreadable_permissions_close_the_launch(monkeypatch):
    from agent_toolkit._atk import config_resolution

    original = config_resolution.resolve_mutable_setting

    def unreadable(key: str, **kwargs) -> str:
        if key.endswith("_permitted"):
            raise ValueError("broken")
        return original(key, **kwargs)

    usage_settings.record_metadata("codex", {"account": "fixture", "contract": "pro", "reset_available_count": 0})
    monkeypatch.setattr(config_resolution, "resolve_mutable_setting", unreadable)
    assert config_resolution.allocation_kinds("codex") == frozenset()
    assert config_resolution.connection_order("codex", "delegate") == ()


def test_unconfigured_host_stops_only_after_subscription_is_revoked(tmp_path: Path):
    from agent_toolkit._atk import codex_connection

    _write_config(tmp_path, {})
    usage_settings.record_metadata("codex", {"account": "fixture", "contract": "pro", "reset_available_count": 0})
    assert not codex_connection.managed()
    _permit(tmp_path, {}, subscription="false")
    assert codex_connection.managed()
    assert codex_connection.provider_entries("delegate") == ()


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize("credits_connection", [False, True])
def test_unreadable_observation_closes_every_launch_until_it_is_readable(
    tmp_path: Path, monkeypatch, engine: str, credits_connection: bool
):
    from agent_toolkit._atk import claude_connection, codex_connection, config_resolution

    connection = {
        "claude": {"claude_credits_env": "ANTHROPIC_API_KEY=credits-test"},
        "codex": {"codex_credits_provider": "credits-fixture"},
    }
    row = {f"{engine}_subscription_permitted": "false"}
    values = connection[engine] if credits_connection else {}
    _write_config(tmp_path, values | {"account_settings": json.dumps({f"{engine}:fixture": row})})
    usage_settings.record_metadata(engine, {"account": "fixture", "account_key": "fixture"})
    original = usage_settings.read_metadata

    def unreadable(name: str):
        raise OSError(name)

    monkeypatch.setattr(usage_settings, "read_metadata", unreadable)
    assert config_resolution.allocation_kinds(engine) == frozenset()
    if engine == "codex":
        assert codex_connection.managed() and codex_connection.provider_entries("delegate") == ()
    else:
        assert claude_connection.managed() and claude_connection.candidates("delegate").connections == ()
    calls = []

    def first_read_only(name: str):
        calls.append(name)
        if len(calls) > 1:
            raise OSError(name)
        return original(name)

    monkeypatch.setattr(usage_settings, "read_metadata", first_read_only)
    assert "subscription" not in config_resolution.allocation_kinds(engine)
    monkeypatch.setattr(usage_settings, "read_metadata", original)
    assert "subscription" not in config_resolution.allocation_kinds(engine)
    _write_config(tmp_path, values | {"account_settings": json.dumps({f"{engine}:fixture": {}})})
    assert "subscription" in config_resolution.allocation_kinds(engine)


@pytest.mark.parametrize(("permitted", "launch"), [("true", True), ("false", False)])
def test_claude_without_connection_settings_follows_subscription_permission(tmp_path: Path, permitted, launch):
    from agent_toolkit._atk import claude_connection, config_resolution

    usage_settings.record_metadata("claude", {"account": "fixture@example.com", "account_key": "fixture"})
    account = config_resolution.current_account("claude")
    assert account
    _write_config(tmp_path, {"account_settings": json.dumps({account: {"claude_subscription_permitted": permitted}})})
    candidates = claude_connection.candidates("delegate")
    if launch:
        assert candidates.require_first().kind == "inherit"
    else:
        with pytest.raises(ValueError, match="利用を許可していない"):
            candidates.require_first()


def test_unknown_account_keeps_a_revoked_subscription_closed(tmp_path: Path):
    from agent_toolkit._atk import codex_connection, config_resolution

    _permit(tmp_path, {}, subscription="false")
    assert config_resolution.current_account("codex") is None
    assert "subscription" not in config_resolution.allocation_kinds("codex")
    assert codex_connection.managed()
    assert codex_connection.provider_entries("delegate") == ()


@pytest.mark.parametrize(
    ("decided", "order", "expected"),
    [
        ((), ("credits", "subscription", "payg"), ("credits", "subscription", "payg")),
        (("subscription",), ("credits", "subscription", "payg"), ("subscription", "credits", "payg")),
        (("payg", "subscription"), ("payg", "credits", "subscription"), ("payg", "subscription", "credits")),
        (("credits",), ("subscription",), ("subscription",)),
    ],
)
def test_decided_payments_reorder_only_subscription_and_credits(monkeypatch, decided, order, expected):
    from agent_toolkit._atk import config_resolution

    monkeypatch.setattr(config_resolution, "_decided_payments", lambda _engine: decided)
    assert config_resolution._apply_decided_payments("codex", order) == expected


def test_explicit_payg_choice_is_scoped_to_current_account_and_stage(tmp_path, monkeypatch):
    from agent_toolkit._atk import config_resolution

    _seed()
    _write_config(tmp_path, {"codex_payg_weekly_budget_usd": "100", "codex_payg_provider": "metered"})
    monkeypatch.setattr(model_catalog, "cached", lambda _: {"fixture": ["high"]})
    result = usage_control.review("claim", None)
    candidate = {"stage": "execute", "engine": "codex", "account": "fixture", "model": "fixture", "effort": "high"}
    decision = {
        "reason": "金曜修正の期限を優先し、週枠は月曜のリリースに残す",
        "next_review_at": time.time() + 300,
        "candidates": [candidate | {"payment": "payg"}, candidate | {"payment": "subscription"}],
    }
    source = tmp_path / "decision.json"
    source.write_text(json.dumps({"claim": result["claim"], "decision": decision}))
    saved = usage_control.review("commit", source)
    assert saved["reason"] == decision["reason"]
    model = ("codex", "fixture", "high")
    assert config_resolution.prefer_metered("execute", model)
    assert not config_resolution.prefer_metered("review", model)
    assert not config_resolution.prefer_metered("execute", ("codex", "other", "high"))
    usage_settings.record_metadata("codex", {"account": "other", "contract": "pro"})
    assert not config_resolution.prefer_metered("execute", model)
