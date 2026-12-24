from __future__ import annotations

import datetime
import json
import time
from pathlib import Path

import pytest

from agent_toolkit._atk import (
    codex_global_resets,
    config_stage_models,
    config_usage,
    usage_control,
    usage_materials,
    usage_refresh,
)
from agent_toolkit._common import (
    model_catalog,
    stop_reasons,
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
from agent_toolkit._testing.limit_policies import review_fields, seed, submit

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
    seed(store, observations=(row,))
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
    monkeypatch.setattr(
        usage_control.delegated_session, "current_conversation_session_id", lambda env: "allocation-review-test"
    )
    monkeypatch.setattr(usage_control.managed_temp, "resolve_session_temp", lambda session: tmp_path)

    def run(action, *args):
        assert _main(tmp_path, "config", "allocation", action, *args) == 0
        return json.loads(capsys.readouterr().out)

    assert run("snapshot")["cutover"] is None
    if saved_claim:
        paths = run("claim", "--save-claim")
        assert set(paths) == {"materials", "submission"}
        source = Path(paths["submission"])
        result = json.loads(source.read_text(encoding="utf-8"))
        materials = json.loads(Path(paths["materials"]).read_text(encoding="utf-8"))
        assert "decision_schema" in materials and not {"read", "decision_draft"} & set(materials)
    else:
        source = tmp_path / "decision.json"
        result = run("claim")
    assert usage_control.review_due(), "材料を読んだだけでは見直しは済んでいない"
    candidate = {"engine": "codex", "payment": "subscription", "model": "gpt-6.3-astra", "effort": "high", "stage": "execute"}
    bad = ({"model": "unknown"}, {"effort": "low"}, {"payment": "credits"}, {"payment": "payg"}, {"stage": "none"})
    rows = [candidate | {"account": "other"}, *(candidate | change for change in bad), "読めない行"]
    decision = {"reason": "期限と精度を優先", **review_fields(), "candidates": rows}
    source.write_text(json.dumps({"read": result["read"], "decision": decision}))
    saved = run("commit", "--decision-file", str(source))
    dropped = saved.pop("dropped")
    assert len(dropped) == len(bad) + 1 and all(f"candidates[{index}]" in row for index, row in enumerate(dropped, 1))
    assert saved["current"] and saved["plan_revision"] == 1 and saved["next_check_at"] is None
    kept = store.snapshot().last_decision
    assert kept and [(row.model, row.account) for row in kept.decision.candidates] == [("gpt-6.3-astra", "fixture")]
    assert _main(tmp_path, "config", "usage", "--json") == 0
    assert json.loads(capsys.readouterr().out)["allocation"] == saved
    assert "allocation" not in config_usage.usage_display_snapshot(usage_observation.snapshot(), {})
    monkeypatch.setattr(model_catalog, "cached", lambda _: {"gpt-6.3-astra": ["low"]})
    assert not usage_control.review_due(), "effortの一覧だけの変化では見直さない"
    monkeypatch.setattr(model_catalog, "cached", lambda _: {"gpt-6.3-astra": ["high"], "gpt-6.4-astra": ["high"]})
    assert usage_control.review_due() and not usage_control.projection()["current"]


def test_draft_is_saved_after_changing_only_its_values(tmp_path: Path, monkeypatch):
    store = _seed()
    monkeypatch.setattr(model_catalog, "cached", lambda engine: {"gpt-6.3-astra": ["medium"]} if engine == "codex" else None)
    choices: list[dict[str, object]] = []
    source = tmp_path / "decision.json"
    for reviewed in (1, 2):
        claimed = usage_control.claim(reset_check=reviewed == 2)
        draft = claimed["decision_draft"]
        source.write_text(json.dumps({"read": claimed["read"], "decision": draft}), encoding="utf-8")
        before = store.snapshot()
        with pytest.raises(ValueError, match="reason"):
            usage_control.commit(source)
        assert store.snapshot() == before
        if reviewed == 1:
            choices = claimed["candidate_choices"]
            assert {row["model"] for row in choices} == {"gpt-6.3-astra"}
            draft["candidates"] = choices
        else:
            assert draft["candidates"] == choices
        draft["reason"] = "期限と精度を優先"
        source.write_text(json.dumps({"read": claimed["read"], "decision": draft}), encoding="utf-8")
        saved = usage_control.commit(source)
        assert saved["plan_revision"] == reviewed and not saved["dropped"]


def test_unreadable_parts_are_replaced_and_the_rest_is_saved(tmp_path: Path):
    """書式を誤った上限の方針と過ぎた時刻は、直前の方針と指定なしへ替えて保存する。  pyfltr: allow-comment"""
    store = _seed()
    submit(tmp_path, usage_control.claim(), limits=[{"engine": "claude", "wait": "never"}])
    saved = submit(
        tmp_path,
        usage_control.claim(),
        limits=[{"engine": "claude", "wait": "always", "continue_with": "connection"}, {"engine": "codex", "wait": "always"}],
        next_review_at=time.time() - 1,
        reset_hold={"account": "fixture", "window_end": 1.0},
    )
    assert [row.partition(":")[0] for row in saved["dropped"]] == ["limits[0]", "next_review_at", "reset_hold"]
    decision = store.snapshot().last_decision
    assert decision and decision.revision == 2 and decision.decision.reset_hold is None
    assert {row.engine: row.wait for row in decision.decision.limits} == {"claude": "never", "codex": "always"}


def _reached(*, percent: float = 10, rejected: bool = False, resets_in: float = 6 * 86400) -> None:
    now = time.time()
    usage_observation.observe(
        [
            usage_observation.QuotaWindow(
                "codex", "fixture", "codex:primary", percent, now + resets_in, now, duration_seconds=604800, rejected=rejected
            )
        ]
    )


def test_ordinary_use_starts_no_review(tmp_path: Path, monkeypatch):
    """使用率と手動の利用が動く間と、時間がたっただけの間は、何回起動しても見直さない。  pyfltr: allow-comment"""
    _seed()
    _reached()
    submit(tmp_path, usage_control.claim())
    monkeypatch.setattr(usage_demand, "activity", lambda: ["手動の利用"])
    for percent in (12, 15, 20):
        _reached(percent=percent)
        assert not usage_control.review_due()
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 7200)
    assert not usage_control.review_due() and usage_control.projection()["current"]


@pytest.mark.parametrize(
    "change",
    [
        lambda: _reached(rejected=True),
        lambda: _reached(percent=100),
        lambda: _reached(percent=60),
        lambda: _reached(resets_in=6.9 * 86400),
        lambda: _reached(percent=0),
    ],
    ids=["拒否", "使い切り", "見込みから外れた", "枠の切り替わり", "未使用の枠への切り替わり"],
)
def test_each_change_of_a_window_starts_one_review(tmp_path: Path, change):
    _seed()
    _reached()
    submit(tmp_path, usage_control.claim())
    assert not usage_control.review_due()
    change()
    assert usage_control.review_due()
    submit(tmp_path, usage_control.claim())
    change()
    assert not usage_control.review_due()


def test_an_observation_saved_before_the_rejection_field_starts_a_review(tmp_path: Path):
    """旧版が保存した行が残るホストで、見直しが始まらなかった（2026-12-24）。  pyfltr: allow-comment"""
    _seed()
    _reached()
    submit(tmp_path, usage_control.claim())
    _reached(percent=100)
    with usage_observation._database(usage_observation.state_dir()) as db:
        db.execute("UPDATE latest SET payload=json_remove(payload, '$.window.rejected')")
    assert usage_control.review_due()


def test_recovery_starts_a_review_without_a_new_observation(tmp_path: Path, monkeypatch):
    _seed()
    _reached(percent=100, resets_in=600)
    submit(tmp_path, usage_control.claim())
    assert not usage_control.review_due()
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 601)
    assert usage_control.review_due()


def test_review_at_the_time_chosen_by_the_last_decision(tmp_path: Path, monkeypatch):
    _seed()
    real = time.time
    submit(tmp_path, usage_control.claim(), next_review_at=real() + 600)
    assert not usage_control.review_due()
    monkeypatch.setattr(time, "time", lambda: real() + 601)
    assert usage_control.review_due()
    submit(tmp_path, usage_control.claim())
    assert not usage_control.review_due()


def test_change_during_the_review_is_saved_and_reviewed_next(tmp_path: Path):
    """判断の間に上限へ届いても1回で保存し、次の見直しの契機に残す。  pyfltr: allow-comment"""
    _seed()
    _reached()
    claimed = usage_control.claim()
    _reached(rejected=True)
    assert submit(tmp_path, claimed)["plan_revision"] == 1
    assert usage_control.review_due()
    submit(tmp_path, usage_control.claim())
    assert not usage_control.review_due()


def test_reset_check_does_not_hide_a_change_from_the_next_review(tmp_path: Path):
    _seed()
    _reached()
    submit(tmp_path, usage_control.claim())
    _reached(rejected=True)
    submit(tmp_path, usage_control.claim(reset_check=True))
    assert usage_control.review_due()


def test_claim_loads_a_missing_model_catalog(tmp_path: Path, monkeypatch):
    _seed()
    models: dict[str, list[str]] = {}
    monkeypatch.setattr(model_catalog, "cached", lambda engine: models or None)
    monkeypatch.setattr(usage_refresh, "refresh_disabled", lambda: False)
    monkeypatch.setattr(config_stage_models, "refresh_model_catalogs", lambda: models.update({"gpt-6.3-astra": ["high"]}))
    claimed = usage_control.claim()
    assert claimed["catalogs"]["codex"] == {"gpt-6.3-astra": ["high"]}
    models.clear()
    candidate = {
        "stage": "review",
        "engine": "codex",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "payment": "subscription",
    }
    assert submit(tmp_path, claimed, candidates=[candidate])["stage_candidates"]


def test_withdraw_budget_after_claim(tmp_path: Path, monkeypatch):
    _seed()
    monkeypatch.setattr(model_catalog, "cached", lambda _: {"gpt-6.3-astra": ["high"]})
    values = {"codex_payg_provider": "metered"}
    _write_config(tmp_path, values | {"codex_payg_weekly_budget_usd": "unlimited"})
    claimed = usage_control.claim()
    candidate = {"stage": "execute", "engine": "codex", "model": "gpt-6.3-astra", "effort": "high"}
    choices = [candidate | {"payment": payment} for payment in ("payg", "subscription")]
    _write_config(tmp_path, values | {"codex_payg_weekly_budget_usd": "0"})
    saved = submit(tmp_path, claimed, candidates=choices)
    assert [row["payment"] for row in saved["stage_candidates"]] == ["subscription"]
    assert "許可されていない支払い区分" in saved["dropped"][0]
    assert usage_control.review_due(), "判断の後の予算の変化を、次の見直しで扱う"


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
    claimed = usage_control.claim()
    (row,) = store.snapshot().permissions
    assert row.account.subscription and row.account.credits
    candidate = {"stage": "execute", "engine": "codex", "model": "gpt-6.3-astra", "effort": "high", "payment": "subscription"}
    submit(tmp_path, claimed, candidates=[candidate])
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
        stop_reasons.record(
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
    candidate = {"stage": "execute", "engine": "codex", "model": "gpt-6.3-astra", "effort": "high"}
    reason = "金曜修正の期限を優先し、週枠は月曜のリリースに残す"
    choices = [candidate | {"payment": "payg"}, candidate | {"payment": "subscription"}]
    assert submit(tmp_path, usage_control.claim(), reason, candidates=choices)["reason"] == reason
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
    forecast = usage_control.claim()["demand"]["claude"]
    assert forecast["payg_covers_history"] is covered


def test_changed_work_starts_a_review_once(tmp_path, capsys):
    _seed()

    def claim(work):
        assert _main(tmp_path, "config", "allocation", "claim", "--work-revision", work) == 0
        return json.loads(capsys.readouterr().out)

    first = claim("次版")
    urgent = claim("重要バグ:金曜修正・月曜リリース")
    submit(tmp_path, first)
    assert usage_control.review_due(), "判断の後に届いた急ぐ仕事を、次の見直しで扱う"
    submit(tmp_path, urgent)
    assert not usage_control.review_due()
    claim("重要バグ:金曜修正・月曜リリース")
    assert not usage_control.review_due()
    claim("月曜リリース後に次版を再開")
    assert usage_control.review_due()


def _reset_right(tmp_path: Path, monkeypatch, end: float | None) -> dict[str, float | None]:
    """リセット権の自動使用を許可し、週の枠の終わりを差し替えられるようにする。  pyfltr: allow-comment"""
    _seed()
    _write_config(tmp_path, {"account_settings": json.dumps({"codex:fixture": {"codex_auto_reset": "true"}})})
    observed = {"end": end}
    monkeypatch.setattr(codex_global_resets, "read", lambda: {})
    monkeypatch.setattr(usage_materials, "codex_weekly_end", lambda _: observed["end"])
    return observed


def test_an_older_review_keeps_the_later_choice_of_the_reset_right(tmp_path, monkeypatch):
    """前の材料で始めた見直しの保存は、何度保存し直しても、後から決まった温存を消さない。  pyfltr: allow-comment"""
    end = time.time() + 86400
    _reset_right(tmp_path, monkeypatch, end)
    old = usage_control.claim()
    later = usage_control.claim()
    assert later["decision_schema"]["properties"]["reset_hold"]["type"] == "boolean"
    assert later["decision_draft"]["reset_hold"] is False
    assert not submit(tmp_path, later, reset_hold=True)["dropped"]
    for _ in range(2):
        (kept,) = submit(tmp_path, old, "前の材料での判断")["dropped"]
        assert "温存する" in kept and usage_control.reset_held("fixture", end)
    current = usage_control.claim()
    assert current["decision_draft"]["reset_hold"] is True
    submit(tmp_path, current, reset_hold=False)
    assert not usage_control.reset_held("fixture", end)


def test_a_hold_that_could_not_be_saved_is_saved_by_the_same_worker(tmp_path, monkeypatch):
    end = time.time() + 86400
    observed = _reset_right(tmp_path, monkeypatch, None)
    claimed = usage_control.claim()
    (dropped,) = submit(tmp_path, claimed, reset_hold=True)["dropped"]
    assert "温存は保存されていない" in dropped and not usage_control.reset_held("fixture", end)
    observed["end"] = end
    assert not submit(tmp_path, claimed, reset_hold=True)["dropped"]
    assert usage_control.reset_held("fixture", end)
    observed["end"] = None
    assert not submit(tmp_path, usage_control.claim(), reset_hold=True)["dropped"]
    assert usage_control.reset_held("fixture", end), "週の枠を観測できない間も、直前の温存を続ける"


@pytest.mark.parametrize("wallet", ["claude", "codex", "gemini"])
def test_each_change_of_a_payg_budget_starts_one_review(tmp_path, monkeypatch, wallet):
    from agent_toolkit._atk import config_resolution
    from agent_toolkit._common import payg_budget

    _seed()
    usage_settings.record_metadata("claude", {"account": "fixture", "account_key": "fixture"})
    now = time.time()
    usage_observation.observe([usage_observation.QuotaWindow("claude", "fixture", "weekly_all", 25, now + 86400, now)])
    reference = {
        "claude": {"claude_payg_env": "ANTHROPIC_API_KEY=fake\n"},
        "codex": {"codex_payg_provider": "metered"},
        "gemini": {"gemini_payg_api_key": "fake"},
    }
    _write_config(tmp_path, reference[wallet] | {f"{wallet}_payg_weekly_budget_usd": "100"})
    start = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=3)
    state: dict = {"used": 40.0, "start": start, "reserved": 0.0}

    def status(engine):
        assert engine == wallet
        spent = state["used"] + state["reserved"] + 5
        return payg_budget.PaygBudgetStatus(
            engine, "100", 100, False, state["used"], state["start"], spent < 100, reserved_usd=state["reserved"], margin_usd=5
        )

    monkeypatch.setattr(config_resolution, "payg_budget_status", status)
    submit(tmp_path, usage_control.claim())
    for used in (42.0, 50.0):
        state["used"] = used
        assert not usage_control.review_due()
    changes = ({"used": 60.0}, {"used": 96.0}, {"used": 0.0, "start": start + datetime.timedelta(days=7)})
    for change in changes:
        for reserved in (50.0, 0.0):
            state["reserved"] = reserved
            assert not usage_control.review_due(), "仮計上の増減だけでは始めない"
        state |= change
        assert usage_control.review_due(), change
        submit(tmp_path, usage_control.claim())
        assert not usage_control.review_due(), change


def test_a_review_whose_process_died_is_shown_as_a_failure(monkeypatch):
    store = _seed()
    alive = {"one"}
    monkeypatch.setattr(usage_control.agents_generation_index, "generation_process_alive", lambda process: process in alive)
    materials = usage_allocation.Materials(at=time.time())
    assert store.begin_review(materials, "one", lambda process: process in alive)
    assert usage_control.projection()["automatic_review"] == {"running": True, "failure": None}
    alive.clear()
    shown = usage_control.projection()["automatic_review"]
    assert not shown["running"] and shown["failure"] and "途中で" in shown["failure"]["reason"]
    assert not store.begin_review(materials, "two", lambda process: process in alive), "同じ材料では始め直さない"
    changed = usage_allocation.Materials(at=time.time(), windows={"枠": usage_allocation.WindowMaterial(exhausted=True)})
    assert store.begin_review(changed, "two", lambda process: process in alive)
    failure = store.review_state().failure
    assert failure and "途中で" in failure.reason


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
    from agent_toolkit._common import stop_reasons

    _seed()
    _write_config(tmp_path, {"codex_payg_weekly_budget_usd": "100", "codex_payg_provider": "metered"})
    scope = config_stage_models.connection_scope("codex", "payg")
    monkeypatch.setattr(
        model_catalog, "cached", lambda engine: {"new": None, "old": None} if engine == scope else {"new": None}
    )
    stop_reasons.record(
        "execute", "delegate", ("codex", "new", "high"), "modelRejected", scope=scope, now=datetime.datetime.now(datetime.UTC)
    )
    result = usage_control.claim()
    rows = {row["connection"]: row for row in result["model_observations"] if row["engine"] == "codex"}
    assert rows["payg"]["models"] == ["old"]
    assert rows["payg"]["rejected_models"] == ["new"]
    assert rows["subscription"]["models"] == ["new"]
    assert rows["subscription"]["rejected_models"] == []
