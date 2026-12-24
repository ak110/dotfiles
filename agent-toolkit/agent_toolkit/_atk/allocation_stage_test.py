from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_toolkit._atk import config_resolution, config_settings, usage_control, usage_materials
from agent_toolkit._common import antigravity_cli, model_catalog
from agent_toolkit._testing.config_support import (
    _isolate_platformdirs,
    _isolate_serve_environment_fixture,
    _main,
    _write_config,
)
from agent_toolkit._testing.limit_policies import review_fields

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]

_ASTRA = "gpt-6.3-astra"
_ACCOUNTS = {"codex": "fixture", "claude": "fixture", "agy": antigravity_cli.USAGE_ACCOUNT}


def _candidate(stage: str, engine: str, model: str, effort: str = "medium") -> dict[str, str]:
    return dict(stage=stage, engine=engine, account=_ACCOUNTS[engine], payment="subscription", model=model, effort=effort)


def test_commit_drops_only_candidates_outside_the_stage(tmp_path: Path, monkeypatch, capsys):
    store = usage_control.local_store()
    monkeypatch.setattr(usage_materials, "_products", lambda _: _ACCOUNTS)
    monkeypatch.setattr(config_resolution, "current_account", lambda product: f"{product}:{_ACCOUNTS[product]}")
    catalogs = {
        "codex": {_ASTRA: ["medium", "low"], "gpt-6-luna": ["medium"]},
        "agy": {"gemini-4-neon": ["medium"], "gemini-helium": ["medium"], "claude-sonnet-5-5": ["medium", "low"]},
    }
    monkeypatch.setattr(model_catalog, "cached", catalogs.get)
    assert _main(tmp_path, "config", "allocation", "claim") == 0
    read = json.loads(capsys.readouterr().out)["read"]
    source = tmp_path / "decision.json"

    def commit(candidates):
        decision = {
            "reason": "期限と残量を確認",
            **review_fields(),
            "candidates": candidates,
        }
        source.write_text(json.dumps({"read": read, "decision": decision}))
        return _main(tmp_path, "config", "allocation", "commit", "--decision-file", str(source))

    version18 = [
        candidate
        for stage in config_settings.MODEL_TYPES
        for candidate in (
            _candidate(stage, "codex", _ASTRA, "low" if stage.endswith("_fast") else "medium"),
            _candidate(stage, "claude", "sonnet[1m]"),
        )
    ]
    assert commit(version18) == 0
    dropped = json.loads(capsys.readouterr().out)["dropped"]
    assert dropped and all("対象外" in reason for reason in dropped)
    saved = store.snapshot().last_decision
    assert saved is not None and len(saved.decision.candidates) == len(version18) - len(dropped) > 0
    for candidate in (
        _candidate("chores_fast", "codex", _ASTRA, "low"),
        _candidate("review_fast", "claude", "sonnet[1m]"),
        _candidate("write", "codex", "gpt-6-luna"),
        _candidate("review", "agy", "gemini-4-neon"),
        _candidate("review", "agy", "gemini-4-hydrogen"),
        _candidate("execute", "agy", "gemini-helium"),
        _candidate("orchestrate", "claude", "sonnet[1m]"),
        _candidate("orchestrate", "agy", "claude-sonnet-5-5"),
        _candidate("execute", "claude", "sonnet[1m]"),
        _candidate("chores", "codex", "gpt-6-luna"),
    ):
        assert commit([candidate]) == 0
        result = json.loads(capsys.readouterr().out)
        (reason,) = result["dropped"]
        assert candidate["stage"] in reason and candidate["model"] in reason
        assert not result["stage_candidates"]
    candidates = [
        _candidate("write", "codex", _ASTRA),
        _candidate("review", "agy", "gemini-helium"),
        _candidate("review", "claude", "sonnet"),
        _candidate("review", "codex", _ASTRA, "low"),
        _candidate("chores_fast", "codex", "gpt-6-luna"),
        _candidate("review", "agy", "claude-sonnet-5-5"),
        _candidate("chores_fast", "agy", "claude-sonnet-5-5", "low"),
    ]
    assert commit(candidates) == 0
    saved = store.snapshot().last_decision
    assert saved is not None
    assert [item.model for item in saved.decision.candidates] == [item["model"] for item in candidates]


def test_decision_keeps_default_families_after_its_order(monkeypatch):
    """判断が工程の候補を1つに絞っても、既定の系列の残りを既定の順とeffortで末尾に補う。  pyfltr: allow-comment"""
    monkeypatch.setattr(config_resolution, "usable_user_candidates", lambda _stage, value, _kind: value)
    decisions = {
        "orchestrate": "claude:opus[1m]/medium",
        "review": "agy:claude-sonnet-5-5/low,claude:sonnet[1m]/high,codex:gpt-6.3-astra/low,agy:gemini-helium/medium",
    }
    monkeypatch.setattr(config_resolution, "_allocated_stage_candidates", lambda _snapshot, stage: decisions.get(stage))
    assert config_resolution.stage_model_candidates("orchestrate") == ("claude:opus[1m]/medium,codex:astra/high", "decision")
    assert config_resolution.stage_model_candidates("review") == (decisions["review"], "decision"), (
        "既定の系列をすべて載せた判断は、並び順とeffortをそのまま使う"
    )


def test_unpermitted_defaults_are_not_completed(monkeypatch):
    """許可された接続で使えない既定の系列は補わない。  pyfltr: allow-comment"""
    monkeypatch.setattr(
        config_resolution,
        "usable_user_candidates",
        lambda _stage, value, _kind: ",".join(raw for raw in value.split(",") if not raw.startswith("codex:")),
    )
    monkeypatch.setattr(config_resolution, "_allocated_stage_candidates", lambda *_: "claude:opus[1m]/medium")
    assert config_resolution.stage_model_candidates("orchestrate") == ("claude:opus[1m]/medium", "decision")


def test_user_candidates_are_not_completed(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config_resolution, "usable_user_candidates", lambda _stage, value, _kind: value)
    monkeypatch.setattr(config_resolution, "_allocated_stage_candidates", lambda *_: "claude:opus[1m]/medium")
    _write_config(tmp_path, {"orchestrate_models": "claude:opus[1m]/medium"})
    assert config_resolution.stage_model_candidates("orchestrate") == ("claude:opus[1m]/medium", "user")


def test_initial_candidates_keep_default_families(tmp_path: Path, monkeypatch):
    """移行の記録と移行前の保存値のどちらでも、欠けた既定の系列を末尾に補い、記録は書き換えない。  pyfltr: allow-comment"""
    monkeypatch.setattr(config_resolution, "usable_user_candidates", lambda _stage, value, _kind: value)
    store = usage_control.local_store()
    previous = "codex:gpt-6.3-astra/low,claude:sonnet[1m]/medium"
    completed = previous + ",agy:gemini-helium/medium,agy:claude-sonnet-5-5/medium"
    _write_config(tmp_path, {"review_model": previous})
    assert config_resolution.stage_model_candidates("review") == (completed, "initial")
    assert store.snapshot().cutover is None, "保存値と移行の記録は書き換えない"
    synchronized = usage_materials.synchronize(store)
    assert synchronized.cutover is not None
    assert dict(synchronized.cutover.initial_models)["review"] == previous
    assert config_resolution.stage_model_candidates("review") == (completed, "initial")


@pytest.mark.parametrize("stage", ["review", "review_fast", "chores_fast", "write"])
@pytest.mark.parametrize("origin", ["decision", "initial"])
def test_saved_hydrogen_is_replaced_in_place(monkeypatch, stage: str, origin: str):
    monkeypatch.setattr(config_resolution, "usable_user_candidates", lambda _stage, value, _kind: value)
    saved = "agy:gemini-4-hydrogen/high,claude:sonnet[1m]/low"
    monkeypatch.setattr(config_resolution, "_allocated_stage_candidates", lambda *_: saved if origin == "decision" else None)
    monkeypatch.setattr(config_resolution, "initial_stage_candidates", lambda *_: saved)
    candidates, source = config_resolution.stage_model_candidates(stage)
    assert source == origin
    assert candidates.startswith("agy:gemini-helium/high,claude:sonnet[1m]/low")
    assert candidates.count("helium") == 1 and "hydrogen" not in candidates


def test_replacement_keeps_order_and_leaves_other_stages_and_explicit_values(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config_resolution, "usable_user_candidates", lambda _stage, value, _kind: value)
    both = "agy:gemini-4-hydrogen/low,codex:gpt-6.3-astra/low,agy:gemini-helium/high"
    monkeypatch.setattr(config_resolution, "_allocated_stage_candidates", lambda *_: both)
    review, _ = config_resolution.stage_model_candidates("review")
    assert review.startswith("codex:gpt-6.3-astra/low,agy:gemini-helium/high") and review.count("helium") == 1
    assert config_resolution.stage_model_candidates("execute")[0].startswith(both)
    _write_config(tmp_path, {"review_models": "agy:gemini-4-hydrogen/medium"})
    assert config_resolution.stage_model_candidates("review") == ("agy:gemini-4-hydrogen/medium", "user")


def test_unavailable_helium_does_not_bring_hydrogen_back(monkeypatch):
    monkeypatch.setattr(
        config_resolution,
        "usable_user_candidates",
        lambda _stage, value, _kind: ",".join(raw for raw in value.split(",") if "helium" not in raw),
    )
    monkeypatch.setattr(
        config_resolution, "_allocated_stage_candidates", lambda *_: "agy:gemini-4-hydrogen/medium,codex:gpt-6.3-astra/low"
    )
    candidates, _ = config_resolution.stage_model_candidates("review")
    assert candidates == "codex:gpt-6.3-astra/low,claude:sonnet[1m]/medium,agy:claude-sonnet-5-5/medium"
