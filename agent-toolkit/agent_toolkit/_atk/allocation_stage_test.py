from __future__ import annotations

import json
import time
from pathlib import Path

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


def test_commit_checks_the_stage_before_saving(tmp_path: Path, monkeypatch, capsys):
    store = usage_control.local_store()
    monkeypatch.setattr(usage_materials, "_products", lambda _: _ACCOUNTS)
    monkeypatch.setattr(config_resolution, "current_account", lambda product: f"{product}:{_ACCOUNTS[product]}")
    catalogs = {
        "codex": {_ASTRA: ["medium", "low"], "gpt-6-luna": ["medium"]},
        "agy": {"gemini-4-neon": ["medium"], "gemini-4-hydrogen": ["medium"], "claude-sonnet-5-5": ["medium", "low"]},
    }
    monkeypatch.setattr(model_catalog, "cached", catalogs.get)
    assert _main(tmp_path, "config", "allocation", "claim") == 0
    claim = json.loads(capsys.readouterr().out)["claim"]
    before = store.snapshot()
    source = tmp_path / "decision.json"

    def commit(candidates):
        decision = {
            "reason": "期限と残量を確認",
            **review_fields(),
            "next_review_at": time.time() + 300,
            "candidates": candidates,
        }
        source.write_text(json.dumps({"claim": claim, "decision": decision}))
        return _main(tmp_path, "config", "allocation", "commit", "--decision-file", str(source))

    version18 = [
        candidate
        for stage in config_settings.MODEL_TYPES
        for candidate in (
            _candidate(stage, "codex", _ASTRA, "low" if stage.endswith("_fast") else "medium"),
            _candidate(stage, "claude", "sonnet[1m]"),
        )
    ]
    assert commit(version18) == 2
    error = capsys.readouterr().err
    assert any(item["stage"] in error and item["model"] in error for item in version18)
    for candidate in (
        _candidate("chores_fast", "codex", _ASTRA, "low"),
        _candidate("review_fast", "claude", "sonnet[1m]"),
        _candidate("write", "codex", "gpt-6-luna"),
        _candidate("review", "agy", "gemini-4-neon"),
        _candidate("orchestrate", "claude", "sonnet[1m]"),
        _candidate("orchestrate", "agy", "claude-sonnet-5-5"),
        _candidate("execute", "claude", "sonnet[1m]"),
        _candidate("chores", "codex", "gpt-6-luna"),
    ):
        assert commit([candidate]) == 2
        error = capsys.readouterr().err
        assert candidate["stage"] in error and candidate["model"] in error
        assert store.snapshot() == before
    candidates = [
        _candidate("write", "codex", _ASTRA),
        _candidate("review", "agy", "gemini-4-hydrogen"),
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
        "review": "agy:claude-sonnet-5-5/low,claude:sonnet[1m]/high,codex:gpt-6.3-astra/low,agy:gemini-4-hydrogen/medium",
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
    completed = previous + ",agy:gemini-4-hydrogen/medium,agy:claude-sonnet-5-5/medium"
    _write_config(tmp_path, {"review_model": previous})
    assert config_resolution.stage_model_candidates("review") == (completed, "initial")
    assert store.snapshot().cutover is None, "保存値と移行の記録は書き換えない"
    synchronized = usage_materials.synchronize(store)
    assert synchronized.cutover is not None
    assert dict(synchronized.cutover.initial_models)["review"] == previous
    assert config_resolution.stage_model_candidates("review") == (completed, "initial")
