from __future__ import annotations

import dataclasses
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
    revoked = row.model_copy(update={"account": dataclasses.replace(row.account, subscription=False)})
    assert store.update_permissions(snapshot.revisions.permission, lambda _: (snapshot.cutover, (revoked,)))
    _write_config(tmp_path, values | {"execute_model": "codex:later/low"})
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


def test_launch_uses_saved_candidates_and_current_permissions(tmp_path: Path, monkeypatch):
    from agent_toolkit._atk import config, config_resolution

    values = {
        "execute_model": "codex:configured/low",
        "codex_credits_provider": "credits-fixture",
        "codex_payg_weekly_budget_usd": "0",
    }
    _write_config(tmp_path, values)
    usage_settings.record_metadata("codex", {"account": "fixture", "contract": "pro", "reset_available_count": 0})
    legacy = config_resolution.connection_order("codex", "delegate")
    assert legacy == ("credits", "subscription")
    store = _seed()
    monkeypatch.setattr(model_catalog, "cached", lambda engine: {"fixture": ["high"]} if engine == "codex" else None)
    claim = usage_control.review("claim", None)["claim"]
    source = tmp_path / "decision.json"
    source.write_text(
        json.dumps(
            {
                "claim": claim,
                "decision": {
                    "reason": "精度を優先",
                    "next_review_at": time.time() + 300,
                    "candidates": [
                        {
                            "stage": "execute",
                            "engine": "codex",
                            "account": "fixture",
                            "model": "fixture",
                            "effort": "high",
                            "payment": "subscription",
                        }
                    ],
                },
            }
        )
    )
    usage_control.review("commit", source)
    assert config_resolution.connection_order("codex", "delegate") == ("credits", "subscription")
    assert config.parse_unresolved_model_candidates("execute") == [("codex", "fixture", "high")]
    assert config.parse_unresolved_model_candidates("review") == config.parse_stage_model_candidates(
        config_resolution.resolve_mutable_setting("review_model")
    )
    assert config.parse_unresolved_model_candidates("codex:explicit/low") == [("codex", "explicit", "low")]
    snapshot = store.snapshot()
    (row,) = snapshot.permissions
    revoked = row.model_copy(update={"account": dataclasses.replace(row.account, subscription=False, credits=False)})
    assert store.update_permissions(snapshot.revisions.permission, lambda _: (snapshot.cutover, (revoked,)))
    assert config_resolution.connection_order("codex", "delegate") == ()
    assert config.parse_unresolved_model_candidates("execute") == [("codex", "configured", "low")]
    usage_settings.record_metadata("codex", {"account": "other", "contract": "pro", "reset_available_count": 0})
    assert config_resolution.connection_order("codex", "delegate") == legacy


def test_unreadable_permissions_close_the_launch(monkeypatch):
    from agent_toolkit._atk import config_resolution

    monkeypatch.setattr(config_resolution, "_allocation_snapshot", lambda: None)
    assert config_resolution.allocation_kinds("codex") == frozenset()
    assert config_resolution.connection_order("codex", "delegate") == ()
    assert config_resolution.allocated_stage_candidates("execute") is None


def test_unconfigured_host_stops_only_after_subscription_is_revoked(tmp_path: Path):
    from agent_toolkit._atk import codex_connection, config_resolution

    _write_config(tmp_path, {})
    store = _seed()
    snapshot = usage_control.synchronize(store)
    assert not codex_connection.managed()
    (row,) = snapshot.permissions
    revoked = row.model_copy(update={"account": dataclasses.replace(row.account, subscription=False)})
    assert store.update_permissions(snapshot.revisions.permission, lambda _: (snapshot.cutover, (revoked,)))
    assert codex_connection.managed()
    assert codex_connection.provider_entries("delegate") == ()
    assert config_resolution.connection_order("codex", "orchestrate") == ()


@pytest.mark.parametrize(("kinds", "launch"), [(None, True), (frozenset({"subscription"}), True), (frozenset(), False)])
def test_claude_without_connection_settings_follows_subscription_permission(tmp_path: Path, monkeypatch, kinds, launch):
    from agent_toolkit._atk import claude_connection, config_resolution

    _write_config(tmp_path, {})
    monkeypatch.setattr(config_resolution, "allocation_kinds", lambda _engine, _snapshot=None: kinds)
    candidates = claude_connection.candidates("delegate")
    if launch:
        assert candidates.require_first().kind == "inherit"
    else:
        with pytest.raises(ValueError, match="期間配分の利用許可"):
            candidates.require_first()
