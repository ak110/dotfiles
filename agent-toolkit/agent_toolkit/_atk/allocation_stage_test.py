from __future__ import annotations

import json
import time
from pathlib import Path

from agent_toolkit._atk import config_resolution, config_settings, usage_control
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
    monkeypatch.setattr(usage_control, "_products", lambda _: _ACCOUNTS)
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
        _candidate("write", "codex", _ASTRA),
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


def test_synchronize_adds_review_agy_only_once(tmp_path: Path):
    store = usage_control.local_store()
    previous = "codex:gpt-6.3-astra/low,claude:sonnet[1m]/medium"
    _write_config(tmp_path, {"review_model": previous})
    first = usage_control.synchronize(store)
    assert first.cutover is not None
    old = first.cutover.model_copy(update={"initial_models": (("review", previous), ("write", "agy:gemini-4-neon/medium"))})
    assert store.update_permissions(first.revisions.permission, lambda current: (old, current.permissions))
    second = usage_control.synchronize(store)
    assert second.cutover is not None
    assert second.cutover.initial_models == (
        ("review", previous + ",agy:gemini-4-hydrogen/medium"),
        ("write", "agy:gemini-4-neon/medium"),
    )
    assert usage_control.synchronize(store) == second
    assert first.permissions == second.permissions
    assert config_settings.MODEL_DEFAULTS["review_model"] == (
        "codex:astra/medium,claude:sonnet[1m]/medium,agy:gemini-4-hydrogen/medium,agy:claude-sonnet-5-5/medium"
    )


def test_initial_review_without_cutover_adds_agy(tmp_path: Path):
    """期間配分の見直しが起きず移行の記録が無いホストでも、reviewの保存値にagyを補う。  pyfltr: allow-comment"""
    previous = "codex:gpt-6.3-astra/low,claude:sonnet[1m]/medium"
    _write_config(tmp_path, {"review_model": previous, "execute_model": "codex:gpt-6.3-astra/medium"})
    assert config_resolution.initial_stage_candidates(None, "review") == previous + ",agy:gemini-4-hydrogen/medium"
    assert config_resolution.initial_stage_candidates(None, "execute") == "codex:gpt-6.3-astra/medium"
    with_agy = previous + ",agy:gemini-4-neon/medium"
    _write_config(tmp_path, {"review_model": with_agy})
    assert config_resolution.initial_stage_candidates(None, "review") == with_agy
    assert usage_control.local_store().snapshot().cutover is None, "保存値と移行の記録は書き換えない"
