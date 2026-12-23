from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import time
from pathlib import Path

import pytest

from agent_toolkit._atk import config_stage_models, config_usage, usage_control, usage_materials, usage_refresh
from agent_toolkit._common import (
    model_catalog,
    unavailable_candidates,
    usage_allocation,
    usage_demand,
    usage_observation,
    usage_settings,
)
from agent_toolkit._testing.config_support import (
    _isolate_platformdirs,
    _isolate_serve_environment_fixture,
    _main,
    _write_config,
    zero_credit_cap,
)
from agent_toolkit._testing.limit_policies import review_fields

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]


def _subscription(account: str) -> None:
    usage_settings.record_metadata(
        "codex",
        {
            "account": account,
            "contract": "pro",
            "reset_available_count": 0,
            "billing_account": account,
            "billing_observed_at": time.time(),
            "individual_limit": zero_credit_cap(),
        },
    )


def _seed():
    store = usage_control.local_store()
    now = time.time()
    _subscription("fixture")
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
    snapshot = usage_materials.synchronize(store)
    assert snapshot.cutover and len(snapshot.cutover.initial_models) == 7
    assert dict(snapshot.cutover.initial_models)["execute"] == "codex:test/high"
    (row,) = snapshot.permissions
    assert row.codex_auto_reset and row.account.subscription and not row.account.credits
    assert row.account.payg and row.account.payg.weekly_budget_usd == 0
    assert "fast" not in row.model_dump_json()
    assert [
        (limit["wait"], limit["reserve_percent"], limit["origin"]) for limit in usage_control.projection(snapshot)["limits"]
    ] == [
        ("always", None, "initial"),
        ("five-hour", None, "initial"),
    ]
    settings = json.loads(values["account_settings"])
    settings["codex:fixture"]["codex_subscription_permitted"] = "false"
    _write_config(tmp_path, values | {"execute_model": "codex:later/low", "account_settings": json.dumps(settings)})
    config_usage.update_temporary(None, None, None)
    again = usage_materials.synchronize(store)
    assert again.cutover == snapshot.cutover
    assert again.permissions[0].account.subscription
    payg = again.permissions[0].account.payg
    assert payg and payg.weekly_budget_usd == 100
    assert usage_materials.synchronize(store) == again


@pytest.mark.parametrize("args", [(), ("--json",), ("--refresh",), ("--refresh", "--json")])
def test_usage_leaves_allocation_unchanged(tmp_path: Path, monkeypatch, args):
    store = _seed()
    before = store.snapshot()

    def refresh(*, force: bool):
        assert force
        usage_refresh.record_codex(
            {"accountId": "fixture", "rateLimits": {"primary": {"usedPercent": 20, "resetsAt": time.time() + 60}}},
            contract="pro",
        )

    monkeypatch.setattr(usage_refresh, "ensure_fresh", refresh)
    assert _main(tmp_path, "config", "usage", *args) == 0
    assert store.snapshot() == before


@pytest.mark.parametrize("args", [("snapshot",), ("claim", "--work-revision", "work"), ("commit", "--decision-file", "input")])
def test_usage_rejects_allocation(tmp_path: Path, capsys, args):
    store = _seed()
    before = store.snapshot()
    code = _main(tmp_path, "config", "usage", "--allocation", *args)
    assert store.snapshot() == before
    assert code == 2
    error = capsys.readouterr().err
    assert "atk config allocation snapshot" in error
    assert "atk config set" not in error


@pytest.mark.parametrize("action", ["snapshot", "commit"])
def test_reset_check_is_only_for_claim(tmp_path: Path, capsys, action):
    store = _seed()
    before = store.snapshot()
    args = ("--decision-file", str(tmp_path / "input")) if action == "commit" else ()
    assert _main(tmp_path, "config", "allocation", action, "--reset-check", *args) == 2
    assert store.snapshot() == before
    assert "--reset-checkは配分のclaimだけ" in capsys.readouterr().err


@pytest.mark.parametrize("saved_claim", [False, True])
def test_public_review_round_trip(tmp_path: Path, capsys, monkeypatch, saved_claim):
    store = _seed()
    monkeypatch.setattr(model_catalog, "cached", lambda engine: {"gpt-6.3-astra": ["high"]} if engine == "codex" else None)

    def run(action, *args):
        assert _main(tmp_path, "config", "allocation", action, *args) == 0
        return json.loads(capsys.readouterr().out)

    assert run("snapshot")["cutover"] is None
    candidate = {
        "account": "fixture",
        "engine": "codex",
        "payment": "subscription",
        "model": "gpt-6.3-astra",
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
                        **review_fields(),
                        "next_review_at": time.time() + 300,
                        "candidates": [candidate | changes],
                    },
                }
            )
        )

    if saved_claim:
        monkeypatch.setattr(
            usage_control.delegated_session, "current_conversation_session_id", lambda env: "allocation-review-test"
        )
        monkeypatch.setattr(usage_control.managed_temp, "resolve_session_temp", lambda session: tmp_path)
        assert run("claim", "--save-claim", "--reset-check") == {"claim": None}
        with monkeypatch.context() as past:
            past.setattr(store, "_now", lambda: time.time() - 7200)
            assert store.begin_review("same", "old", lambda _: False, store.snapshot())
            store.finish_review("old", "same", "未保存")
        assert store.automatic_review().failures == 1
        assert store.begin_review("same", "current", lambda _: False, store.snapshot())
        original = usage_control.review
        calls = []

        def long_response(action, *args, **kwargs):
            data = original(action, *args, **kwargs)
            calls.append(action)
            data["padding"] = "長い判断材料" * 6000
            return data

        with monkeypatch.context() as context:
            context.setattr(usage_control, "review", long_response)
            saved_paths = run("claim", "--save-claim")
        assert calls == ["claim"]
        assert len(json.dumps(saved_paths)) < 2000
        result = json.loads(Path(saved_paths["submission"]).read_text(encoding="utf-8"))

        def read_parts(paths):
            with Path(paths["materials"]).open(encoding="utf-8") as stream:
                parts = list(iter(lambda: stream.read(1024), ""))
            assert len(parts) > 30
            return json.loads("".join(parts))

        materials = read_parts(saved_paths)
        assert materials["padding"] == "長い判断材料" * 6000
        assert "submission_schema" in materials and "claim" not in materials
        assert result["claim"] and not usage_control.review_due()
        source = Path(saved_paths["submission"])
        write()
        first = run("commit", "--decision-file", str(source))
        assert first["current"] and first["plan_revision"] == 1
        for path in saved_paths.values():
            Path(path).unlink()
        before_files = set(tmp_path.glob("*.json"))
        assert run("claim", "--save-claim") == {"claim": None}
        assert set(tmp_path.glob("*.json")) == before_files
        with monkeypatch.context() as context:
            context.setattr(usage_control, "review", long_response)
            reset = run("claim", "--save-claim", "--reset-check")
        assert read_parts(reset)["snapshot"]["last_decision"]
        source = Path(reset["submission"])
        result = json.loads(source.read_text(encoding="utf-8"))
        write()
        second = run("commit", "--decision-file", str(source))
        assert second["plan_revision"] == 2 and second["current"]
        store.finish_review("current", "same", "")
        assert store.automatic_review().failures == 0
        assert calls == ["claim", "claim"]
        for path in reset.values():
            Path(path).unlink()
        expired = run("claim", "--save-claim", "--reset-check")
        source = Path(expired["submission"])
        result = json.loads(source.read_text(encoding="utf-8"))
        write()
        with monkeypatch.context() as late:
            late.setattr(usage_control, "local_store", lambda: store)
            late.setattr(store, "_now", lambda: result["claim"]["expires_at"] + 1)
            with pytest.raises(ValueError):
                usage_control.review("commit", source)
        for path in expired.values():
            Path(path).unlink()
        assert set(tmp_path.glob("*.json")) == before_files
        return
    result = run("claim")
    assert result["claim"] and not usage_control.review_due()
    assert not run("claim")["claim"]
    source = tmp_path / "decision.json"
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
    assert "allocation" not in config_usage.usage_display_snapshot(usage_observation.snapshot(), {})
    monkeypatch.setattr(model_catalog, "cached", lambda _: {"gpt-6.3-astra": ["low"]})
    assert usage_control.review_due()
    assert not usage_control.projection()["current"]
    result = run("claim")
    assert result["claim"]
    monkeypatch.setattr(model_catalog, "cached", lambda _: {"gpt-6.3-astra": ["high"], "gpt-6.4-astra": ["high"]})
    write()
    assert run("commit", "--decision-file", str(source))["current"]


def test_draft_is_saved_after_changing_only_its_values(tmp_path: Path, monkeypatch):
    store = _seed()
    monkeypatch.setattr(model_catalog, "cached", lambda engine: {"gpt-6.3-astra": ["medium"]} if engine == "codex" else None)
    monkeypatch.setattr(usage_control.delegated_session, "current_conversation_session_id", lambda env: "draft-test")
    monkeypatch.setattr(usage_control.managed_temp, "resolve_session_temp", lambda session: tmp_path)
    choices: list[dict[str, object]] = []
    for reviewed in (1, 2):
        paths = usage_control.save_claim(work_revision=None, reset_check=reviewed == 2)
        source = Path(paths["submission"] or "")
        materials = json.loads(Path(paths["materials"] or "").read_text(encoding="utf-8"))
        submission = json.loads(source.read_text(encoding="utf-8"))
        before = store.snapshot()
        with pytest.raises(ValueError, match="reason"):
            usage_control.review("commit", source)
        assert store.snapshot() == before
        if reviewed == 1:
            choices = materials["candidate_choices"]
            assert {row["model"] for row in choices} == {"gpt-6.3-astra"}
            submission["decision"]["candidates"] = choices
        else:
            assert submission["decision"]["candidates"] == choices
        submission["decision"]["reason"] = "期限と精度を優先"
        source.write_text(json.dumps(submission), encoding="utf-8")
        assert usage_control.review("commit", source)["plan_revision"] == reviewed


def _submit(tmp_path: Path, claim: object, **decision: object) -> usage_control.Projection:
    source = tmp_path / "decision.json"
    source.write_text(
        json.dumps(
            {"claim": claim, "decision": {"reason": "継続", **review_fields(), "next_review_at": time.time() + 600, **decision}}
        )
    )
    return usage_control.review("commit", source)


def test_wi_changes_keep_the_review_and_wait_for_the_next_check(tmp_path: Path, monkeypatch):
    store = _seed()
    claim = usage_control.review("claim", None)["claim"]
    monkeypatch.setattr(usage_demand, "activity", lambda: ["着手したWI"])
    _submit(tmp_path, claim)
    assert not usage_control.review_due()
    monkeypatch.setattr(usage_demand, "activity", lambda: [])
    assert usage_control.review_due()
    claim = usage_control.review("claim", None)["claim"]
    assert claim
    monkeypatch.setattr(store, "_now", lambda: claim["expires_at"] + 1)
    monkeypatch.setattr(usage_control, "local_store", lambda: store)
    with pytest.raises(ValueError, match="期限"):
        _submit(tmp_path, claim)


@pytest.mark.parametrize("rejected", [False, True], ids=["used-more", "limit-reached"])
def test_usage_during_the_review_is_refused_only_at_the_limit(tmp_path: Path, rejected: bool):
    store = _seed()
    claim = usage_control.review("claim", None)["claim"]
    row = store.snapshot().observations[0]
    assert row.windows
    now = time.time()
    window = dataclasses.replace(row.windows[0], used_percent=11, observed_at=now, rejected=rejected)
    later = row.model_copy(update={"observed_at": now, "windows": (window,)})
    store.record_observation(later, commit_guard=lambda: contextlib.nullcontext(True))
    if rejected:
        with pytest.raises(ValueError, match="上限が変わりました"):
            _submit(tmp_path, claim)
    else:
        assert _submit(tmp_path, claim)["current"]


def test_claim_loads_a_missing_model_catalog(tmp_path: Path, monkeypatch):
    _seed()
    models: dict[str, list[str]] = {}
    monkeypatch.setattr(model_catalog, "cached", lambda engine: models or None)
    monkeypatch.setattr(usage_refresh, "refresh_disabled", lambda: False)
    monkeypatch.setattr(config_stage_models, "refresh_model_catalogs", lambda: models.update({"gpt-6.3-astra": ["high"]}))
    claimed = usage_control.review("claim", None)
    assert claimed["claim"]
    assert claimed["catalogs"]["codex"] == {"gpt-6.3-astra": ["high"]}
    models.clear()
    candidate = {
        "stage": "review",
        "engine": "codex",
        "account": "fixture",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "payment": "subscription",
    }
    assert _submit(tmp_path, claimed["claim"], candidates=[candidate])["current"]


def test_withdraw_budget_after_claim(tmp_path: Path):
    store = _seed()
    _write_config(tmp_path, {"codex_payg_weekly_budget_usd": "unlimited"})
    result = usage_control.review("claim", None)
    _write_config(tmp_path, {"codex_payg_weekly_budget_usd": "0"})
    source = tmp_path / "decision.json"
    source.write_text(
        json.dumps(
            {"claim": result["claim"], "decision": {"reason": "旧版", **review_fields(), "next_review_at": time.time() + 60}}
        )
    )
    with pytest.raises(ValueError, match="上限が変わりました"):
        usage_control.review("commit", source)
    assert store.snapshot().last_decision is None
    assert usage_control.review("claim", None)["claim"] is not None


def _permit(tmp_path: Path, values: dict[str, str], **permitted: str) -> None:
    row = {f"codex_{kind}_permitted": value for kind, value in permitted.items()}
    _write_config(tmp_path, values | {"account_settings": json.dumps({"codex:fixture": row})})


def test_launch_uses_saved_candidates_and_current_permissions(tmp_path: Path, monkeypatch):
    from agent_toolkit._atk import config, config_resolution, config_settings

    values = {
        "execute_model": "codex:configured/low",
        "codex_credits_provider": "credits-fixture",
        "codex_payg_weekly_budget_usd": "0",
    }
    _write_config(tmp_path, values)
    _subscription("fixture")
    assert config_resolution.connection_order("codex", "delegate") == ("credits", "subscription")
    store = _seed()
    monkeypatch.setattr(model_catalog, "cached", lambda engine: {"gpt-6.3-astra": ["high"]} if engine == "codex" else None)
    claim = usage_control.review("claim", None)["claim"]
    (row,) = store.snapshot().permissions
    assert row.account.subscription and row.account.credits
    source = tmp_path / "decision.json"
    candidate = {"stage": "execute", "engine": "codex", "account": "fixture", "model": "gpt-6.3-astra", "effort": "high"}
    source.write_text(
        json.dumps(
            {
                "claim": claim,
                "decision": {
                    "reason": "精度を優先",
                    **review_fields(),
                    "next_review_at": time.time() + 300,
                    "candidates": [candidate | {"payment": "subscription"}],
                },
            }
        )
    )
    usage_control.review("commit", source)
    # 判断に載らない既定の系列のうち、この環境で使えるagyの候補が末尾に補われる。  pyfltr: allow-comment
    completed = [("agy", "gemini-4-neon", "medium"), ("agy", "claude-opus-5-5", "medium")]
    decided = [("codex", "gpt-6.3-astra", "high"), *completed]
    assert config.parse_unresolved_model_candidates("execute") == decided
    with config_resolution.payg_mode_scope("all", ("execute", ("codex", "gpt-6.3-astra", "high"))):
        assert config_resolution.connection_order("codex", "delegate") == ("subscription", "credits")
    assert config_resolution.connection_order("codex", "delegate") == ("credits", "subscription")
    assert config.parse_unresolved_model_candidates("review") == config.parse_stage_model_candidates(
        config_settings.MODEL_DEFAULTS["review_model"]
    )
    assert config.parse_unresolved_model_candidates("codex:explicit/low") == [("codex", "explicit", "low")]
    _write_config(tmp_path, values | {"codex_credits_provider": "", "execute_models": "codex:missing/high,agy:one,agy:two"})
    assert config.resolve_catalog(config.parse_unresolved_model_candidates("execute")) == [
        ("agy", "one", "medium"),
        ("agy", "two", "medium"),
    ]
    for model in ("one", "two"):
        unavailable_candidates.record_unavailable_candidate(
            "execute", "delegate", ("agy", model, "medium"), "rejected", now=datetime.datetime.now(datetime.UTC)
        )
        if model == "one":
            assert config.resolve_catalog(config.parse_unresolved_model_candidates("execute")) == [("agy", "two", "medium")]
    assert config_resolution.stage_model_candidates("execute") == (
        "codex:gpt-6.3-astra/high,agy:gemini-4-neon/medium,agy:claude-opus-5-5/medium",
        "decision",
    )
    _write_config(tmp_path, values)
    # 旧キーが一時指定に残っていても判断の候補を使う。  pyfltr: allow-comment
    monkeypatch.setattr(config_resolution, "temporary_settings", lambda: {"execute_model": "codex:temporary/low"})
    assert config.parse_unresolved_model_candidates("execute") == decided
    monkeypatch.setattr(config_resolution, "temporary_settings", dict)
    monkeypatch.setenv(config._config_env_name("execute_model"), "codex:environment/low")
    assert config.parse_unresolved_model_candidates("execute") == [("codex", "environment", "low")]
    monkeypatch.delenv(config._config_env_name("execute_model"))
    assert config.parse_unresolved_model_candidates("execute") == decided
    _write_config(tmp_path, values | {"codex_credits_provider": ""})
    assert config_resolution.connection_order("codex", "delegate") == ("subscription",)
    assert config.parse_unresolved_model_candidates("execute") == decided
    # 判断の候補がすべて許可外なら、移行時に一度だけ読んだ初回候補へ戻り、その後の保存値は読まない。  pyfltr: allow-comment
    _write_config(tmp_path, {"execute_model": "codex:later/low"})
    _subscription("other")
    assert config.parse_unresolved_model_candidates("execute") == [("codex", "configured", "low"), *completed]
    assert config_resolution.connection_order("codex", "delegate") == ("subscription",)


@pytest.mark.parametrize(
    ("before", "after", "explicit", "expected"),
    [
        ("credits-fixture", "credits-fixture", "inherit", ("credits", "subscription")),
        ("credits-fixture", "credits-fixture", "false", ("credits", "subscription")),
        ("", "credits-new", "inherit", ("credits", "subscription")),
        ("credits-fixture", "", "true", ("subscription",)),
    ],
    ids=["existing", "forbidden", "new", "explicit"],
)
def test_credits_follow_connection_not_legacy_values(tmp_path: Path, before, after, explicit, expected):
    from agent_toolkit._atk import config_resolution

    store = _seed()
    _write_config(tmp_path, {"codex_credits_provider": before} if before else {})
    migrated = usage_materials.synchronize(store)
    assert migrated.cutover
    row = {"codex_credits_permitted": explicit}
    _write_config(tmp_path, {"codex_credits_provider": after, "account_settings": json.dumps({"codex:fixture": row})})
    again = usage_materials.synchronize(store)
    assert again.cutover == migrated.cutover
    assert config_resolution.connection_order("codex", "delegate") == expected
    assert again.permissions[0].account.credits is ("credits" in expected)


def test_credits_use_dedicated_provider_without_subscription(tmp_path: Path):
    from agent_toolkit._atk import config_resolution

    _write_config(tmp_path, {"codex_credits_provider": "credits-fixture"})
    assert config_resolution.connection_order("codex", "delegate") == ("credits",)


def test_unreadable_permissions_close_the_launch(monkeypatch):
    from agent_toolkit._atk import config_resolution

    original = config_resolution.resolve_mutable_setting

    def unreadable(key: str, **kwargs) -> str:
        if key == "codex_credits_provider":
            raise ValueError("broken")
        return original(key, **kwargs)

    _subscription("fixture")
    monkeypatch.setattr(config_resolution, "resolve_mutable_setting", unreadable)
    assert config_resolution.allocation_kinds("codex") == frozenset()
    assert config_resolution.connection_order("codex", "delegate") == ()


def test_unconfigured_host_ignores_retired_permission(tmp_path: Path):
    from agent_toolkit._atk import codex_connection

    _write_config(tmp_path, {})
    _subscription("fixture")
    assert not codex_connection.managed()
    _permit(tmp_path, {}, subscription="false")
    assert not codex_connection.managed()
    assert codex_connection.provider_entries("delegate") == (("subscription", "openai"),)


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
    usage_settings.record_metadata(
        engine,
        {
            "account": "fixture",
            "account_key": "fixture",
            "billing_account": "fixture",
            "billing_observed_at": time.time(),
            "individual_limit": zero_credit_cap(),
            "extra_usage_enabled": False,
        },
    )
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
    assert "subscription" in config_resolution.allocation_kinds(engine)
    monkeypatch.setattr(usage_settings, "read_metadata", original)
    assert "subscription" in config_resolution.allocation_kinds(engine)
    _write_config(tmp_path, values | {"account_settings": json.dumps({f"{engine}:fixture": {}})})
    assert "subscription" in config_resolution.allocation_kinds(engine)


@pytest.mark.parametrize("permitted", ["true", "false"])
def test_claude_ignores_legacy_subscription_permission(tmp_path: Path, permitted):
    from agent_toolkit._atk import claude_connection, config_resolution

    usage_settings.record_metadata(
        "claude",
        {
            "account": "fixture@example.com",
            "account_key": "fixture",
            "billing_account": "fixture@example.com",
            "billing_observed_at": time.time(),
            "extra_usage_enabled": False,
        },
    )
    account = config_resolution.current_account("claude")
    assert account
    _write_config(tmp_path, {"account_settings": json.dumps({account: {"claude_subscription_permitted": permitted}})})
    candidates = claude_connection.candidates("delegate")
    assert candidates.require_first().kind == "inherit"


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
    monkeypatch.setattr(model_catalog, "cached", lambda _: {"gpt-6.3-astra": ["high"]})
    result = usage_control.review("claim", None)
    candidate = {"stage": "execute", "engine": "codex", "account": "fixture", "model": "gpt-6.3-astra", "effort": "high"}
    decision = {
        "reason": "金曜修正の期限を優先し、週枠は月曜のリリースに残す",
        **review_fields(),
        "next_review_at": time.time() + 300,
        "candidates": [candidate | {"payment": "payg"}, candidate | {"payment": "subscription"}],
    }
    source = tmp_path / "decision.json"
    source.write_text(json.dumps({"claim": result["claim"], "decision": decision}))
    saved = usage_control.review("commit", source)
    assert saved["reason"] == decision["reason"]
    model = ("codex", "gpt-6.3-astra", "high")
    assert config_resolution.prefer_metered("execute", model)
    assert not config_resolution.prefer_metered("review", model)
    assert not config_resolution.prefer_metered("execute", ("codex", "other", "high"))
    usage_settings.record_metadata("codex", {"account": "other", "contract": "pro"})
    assert not config_resolution.prefer_metered("execute", model)


@pytest.mark.parametrize(("budget", "covered"), [(0, False), (9, False), (10, True)])
def test_manual_reserve_checks_claude_budget_after_holds_and_delay(tmp_path, monkeypatch, budget, covered):
    from agent_toolkit._atk import config_resolution
    from agent_toolkit._common import payg_budget, payg_spending, usage_demand

    now = time.time()
    usage_settings.record_metadata("claude", {"account": "fixture", "account_key": "fixture"})
    usage_observation.observe(
        [usage_observation.QuotaWindow("claude", "fixture", "weekly_all", 25, now + 3600, now)],
    )
    _write_config(
        tmp_path,
        {
            "claude_payg_weekly_budget_usd": str(budget),
            "claude_payg_env": "ANTHROPIC_API_KEY=fake\n",
            "codex_payg_weekly_budget_usd": "100",
        },
    )
    monkeypatch.setattr(
        usage_demand,
        "forecast",
        lambda: {
            "manual_half_hours_last_day": 1,
            "matching_half_hours": 2,
            "manual_window_percent": 17.5,
        },
    )
    monkeypatch.setattr(payg_spending.Spending, "estimate_usd", lambda *_: 2)

    def status(engine):
        assert engine == "claude" and budget
        return payg_budget.PaygBudgetStatus(
            engine, str(budget), budget, False, 1, payg_budget.week_start_jst(), True, reserved_usd=2, margin_usd=1
        )

    monkeypatch.setattr(config_resolution, "payg_budget_status", status)
    result = usage_control.review("claim", None)
    assert "concurrency" not in result
    forecast = result["demand"]["claude"]
    assert forecast["payg_covers_history"] is covered
    assert usage_control.review("claim", None)["claim"] is None


def test_deadline_change_coalesces_and_replaces_inflight_review(tmp_path, capsys):
    _seed()

    def claim(work):
        assert _main(tmp_path, "config", "allocation", "claim", "--work-revision", work) == 0
        return json.loads(capsys.readouterr().out)["claim"]

    first = claim("次版")
    urgent = claim("重要バグ:金曜修正・月曜リリース")
    assert first and urgent and first["token"] != urgent["token"]
    assert claim("重要バグ:金曜修正・月曜リリース") is None
    source = tmp_path / "decision.json"

    def submit(ticket):
        source.write_text(
            json.dumps(
                {
                    "claim": ticket,
                    "decision": {"reason": "金曜修正を優先", **review_fields(), "next_review_at": time.time() + 600},
                }
            )
        )
        return usage_control.review("commit", source)

    with pytest.raises(ValueError, match="上限が変わりました"):
        submit(first)
    assert submit(urgent)["current"]
    assert claim("重要バグ:金曜修正・月曜リリース") is None
    assert claim("月曜リリース後に次版を再開")


def test_review_compares_model_versions_and_reuses_plan(tmp_path, monkeypatch, capsys):
    from agent_toolkit._atk import config, config_resolution

    _seed()
    models = {}
    monkeypatch.setattr(model_catalog, "cached", lambda engine: models if engine == "codex" else None)

    def run(action, *args):
        assert _main(tmp_path, "config", "allocation", action, *args) == 0
        return json.loads(capsys.readouterr().out)

    cold = run("claim", "--work-revision", "1")
    assert not cold["catalogs"]["codex"]
    models.update({"gpt-6.2-astra": ["medium"], "gpt-6.3-astra": ["high"]})
    assert usage_control.review_due()
    for revision, (model, reason) in enumerate(
        [
            ("gpt-6.3-astra", "金曜の修正は同じ版のレビュー精度の評判を暫定採用。費用より見逃しを減らす"),
            ("gpt-6.2-astra", "誤指摘の修正が2回続いた。精度を優先し、待たずに別の小修正を先行する"),
        ],
        1,
    ):
        result = run("claim", "--work-revision", str(revision))
        assert result["catalogs"]["codex"] == models
        assert result["claim"] and result["claim"] != cold["claim"]
        level = models[model][0]
        decision = {
            "reason": reason,
            **review_fields(),
            "next_review_at": time.time() + 300,
            "candidates": [
                dict(
                    stage="review",
                    engine="codex",
                    account="fixture",
                    model=model,
                    effort=level,
                    payment="subscription",
                    fast=True,
                )
            ],
        }
        source = tmp_path / "decision.json"
        source.write_text(json.dumps({"claim": result["claim"], "decision": decision}))
        saved = run("commit", "--decision-file", str(source))
        assert saved["plan_revision"] == revision
        assert saved["reason"] == reason
        assert config.parse_unresolved_model_candidates("review") == [
            ("codex", model, level),
            ("agy", "gemini-helium", "medium"),
            ("agy", "claude-sonnet-5-5", "medium"),
        ]
        speed = config_resolution.allocated_codex_fast("review", model, "subscription", effort=level)
        assert speed is not None and speed.tier == "priority"
        repeated = run("claim")
        assert repeated["claim"] is None and repeated["concurrency"] == 2
    usage_settings.record_metadata("codex", {"account": "other", "contract": "pro"})
    assert config.parse_unresolved_model_candidates("review") != [("codex", "gpt-6.2-astra", "medium")]
    assert config_resolution.allocated_codex_fast("review", "gpt-6.2-astra", "subscription") is None


def test_only_material_changes_reopen_regular_review(tmp_path, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    store = usage_allocation.Store(tmp_path, "fixture", clock=lambda: now)
    monkeypatch.setattr(usage_control, "local_store", lambda: store)
    monkeypatch.setattr(usage_materials, "synchronize", lambda store: store.snapshot())
    row = usage_allocation.Observation(
        engine="codex",
        account="test",
        observed_at=now,
        windows=(usage_observation.QuotaWindow("codex", "test", "weekly", 100, now + 2000, now, rejected=False),),
        reset_rights=(usage_allocation.ResetRight(kind="weekly", expires_at=now + 2100),),
    )
    assert store.record_inputs(store.snapshot().revisions, permissions=(), observations=(row,))

    def decide():
        claim = usage_control.review("claim", None)["claim"]
        assert claim and not usage_control.review("claim", None)["claim"]
        path = tmp_path / "decision.json"
        path.write_text(
            json.dumps({"claim": claim, "decision": {"reason": "継続", **review_fields(), "next_review_at": now + 1800}})
        )
        usage_control.review("commit", path)
        assert not usage_control.review_due()

    reputation = tmp_path / "model-reputation.md"
    reputation.write_text("初版", encoding="utf-8")
    monkeypatch.setattr(usage_materials, "_REPUTATION", reputation)
    decide()
    (tmp_path / "other.md").write_text("変更", encoding="utf-8")
    reputation.write_text("初版", encoding="utf-8")
    assert not usage_control.review_due()
    assert not usage_control.review("claim", None)["claim"]
    reputation.write_text("新版", encoding="utf-8")
    assert usage_control.review_due()
    decide()
    now += 1800
    assert usage_control.review("claim", None) == {"claim": None, "snapshot": None, "concurrency": 2}
    assert not usage_control.review_due()
    saved = store.snapshot().current
    assert saved and saved.revision == 2 and saved.decision.next_review_at == now
    now += 200
    decide()
    now += 100
    decide()
    assert row.windows
    rejected = row.model_copy(update={"windows": (dataclasses.replace(row.windows[0], rejected=True),)})
    assert store.record_inputs(store.snapshot().revisions, permissions=(), observations=(rejected,))
    decide()
    assert not usage_control.review("claim", None)["claim"]


def test_review_is_saved_while_usage_moves_and_refused_when_limits_change(tmp_path, monkeypatch):
    now = time.time()
    store = _seed()
    monkeypatch.setattr(model_catalog, "cached", lambda _: None)
    claim_file = tmp_path / "decision.json"

    def window(**changes):
        return {
            "window_id": "codex:primary",
            "scope": "all",
            "used_percent": 10,
            "rejected": False,
            "resets_at": 600 * round(now / 600) + 600_000,
            "contract": "pro",
        } | changes

    latest = {"value": window()}
    monkeypatch.setattr(usage_materials, "quota_windows", lambda: {"codex": [latest["value"]]})
    slots: list[int] = []
    monkeypatch.setattr(usage_demand, "activity", lambda: slots)

    def commit():
        decision = {"reason": "継続", **review_fields(), "next_review_at": time.time() + 600}
        claim_file.write_text(json.dumps({"claim": claim, "decision": decision}))
        return usage_control.review("commit", claim_file)

    claim = usage_control.review("claim", None)["claim"]
    latest["value"] = window(used_percent=70, resets_at=latest["value"]["resets_at"] + 4)
    slots.append(1)
    row = store.snapshot().observations[0]
    moved = row.model_copy(
        update={"observed_at": time.time(), "windows": (dataclasses.replace(row.windows[0], used_percent=70),)}
    )
    store.record_observation(moved, commit_guard=lambda: contextlib.nullcontext(True))
    assert commit()["current"]
    latest["value"] = window(used_percent=90)
    assert usage_control.projection()["current"] and not usage_control.review_due()

    latest["value"] = window(used_percent=0)
    claim = usage_control.review("claim", None)["claim"]
    assert claim
    latest["value"] = window(used_percent=0, resets_at=window()["resets_at"] + 900)
    assert commit()["current"]
    latest["value"] = window(used_percent=0, resets_at=window()["resets_at"] + 1800)
    assert usage_control.projection()["current"] and not usage_control.review_due()

    latest["value"] = window(rejected=True)
    assert usage_control.review_due()
    claim = usage_control.review("claim", None)["claim"]
    assert claim
    latest["value"] = window(resets_at=window()["resets_at"] + 604_800)
    with pytest.raises(ValueError, match="上限が変わりました"):
        commit()
    claim = usage_control.review("claim", None)["claim"]
    assert claim and commit()["current"]


@pytest.mark.parametrize("ordinary,expected", [(True, True), (False, False), (None, False)])
def test_codex_subscription_from_authenticated_refresh_before_first_launch(tmp_path: Path, ordinary, expected):
    from agent_toolkit._atk import codex_connection, usage_refresh

    _write_config(tmp_path, {"codex_payg_weekly_budget_usd": "0"})
    raw = {
        "accountId": "fixture",
        "ordinaryUsageAllowed": ordinary,
        "spendControlReached": False,
        "rateLimits": {
            "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
            "primary": {"usedPercent": 23, "windowDurationMins": 10080, "resetsAt": int(time.time()) + 86400},
        },
    }
    usage_refresh.record_codex(raw, account="fixture", contract="promax")
    snapshot = usage_materials.synchronize(usage_control.local_store())
    assert any(row.account.account.product == "codex" for row in snapshot.permissions)
    assert usage_materials.quota_windows()["codex"][0]["used_percent"] == 23
    for role in ("delegate", "orchestrate"):
        assert codex_connection.provider_entries(role) == ((("subscription", "openai"),) if expected else ())
    _permit(tmp_path, {}, subscription="false")
    assert bool(codex_connection.provider_entries("delegate")) is expected


def test_claim_exposes_only_connection_specific_available_models(tmp_path, monkeypatch):
    from agent_toolkit._atk import config_stage_models
    from agent_toolkit._common import unavailable_candidates

    _seed()
    _write_config(tmp_path, {"codex_payg_weekly_budget_usd": "100", "codex_payg_provider": "metered"})
    scope = config_stage_models.connection_scope("codex", "payg")
    monkeypatch.setattr(
        model_catalog, "cached", lambda engine: {"new": None, "old": None} if engine == scope else {"new": None}
    )
    unavailable_candidates.record_unavailable_candidate(
        "execute", "delegate", ("codex", "new", "high"), "modelRejected", scope=scope, now=datetime.datetime.now(datetime.UTC)
    )
    result = usage_control.review("claim", None)
    assert "concurrency" not in result
    rows = {row["connection"]: row for row in result["model_observations"] if row["engine"] == "codex"}
    assert rows["payg"]["models"] == ["old"]
    assert rows["payg"]["rejected_models"] == ["new"]
    assert rows["subscription"]["models"] == ["new"]
    assert rows["subscription"]["rejected_models"] == []


@pytest.mark.parametrize(
    ("offset", "accepted"),
    [(0, True), (1, True), (-1, True), (3600, False), (None, False)],
    ids=["一致", "1秒後", "1秒前", "1時間ずれ", "週窓が未観測"],
)
def test_reset_hold_window_end_must_match_the_observed_weekly_window(monkeypatch, offset, accepted):
    """温存の週窓は観測した週の枠の解除予定と照合し、揺れの範囲を超えて違う値は保存させない。  pyfltr: allow-comment"""
    from agent_toolkit._common import usage_permissions as permissions

    observed = time.time() + 86400
    row = usage_allocation.Permission(
        account=permissions.Permissions(permissions.Account("codex", "known"), subscription=True),
        connection_refs=("subscription",),
        codex_auto_reset=True,
    )
    snapshot = usage_allocation.Snapshot(permissions=(row,))
    monkeypatch.setattr(usage_materials, "codex_weekly_end", lambda account: observed if offset is not None else None)
    window_end = observed + (offset or 0)
    hold = usage_allocation.ResetHold(account="known", window_end=window_end)
    decision = usage_allocation.Decision(reason="温存", next_review_at=time.time() + 600, reset_hold=hold)
    if accepted:
        usage_control._validate(snapshot, decision)  # noqa: SLF001
    else:
        with pytest.raises(ValueError, match="観測した週の枠の次回リセット時刻"):
            usage_control._validate(snapshot, decision)  # noqa: SLF001
