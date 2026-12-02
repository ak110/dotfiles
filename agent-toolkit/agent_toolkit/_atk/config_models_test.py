"""config modelsの契約を検証する。"""

from __future__ import annotations

import subprocess

import pytest

from agent_toolkit._atk import config as config_module
from agent_toolkit._atk import config_settings
from agent_toolkit._common import codex_models, effort
from agent_toolkit._testing.config_support import (
    _DEFAULTS,
    _config_file,
    _isolate_platformdirs,
    _isolate_serve_environment_fixture,
    _main,
    _saved,
    _write_config,
)

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]


@pytest.fixture(autouse=True)
def model_catalogs(monkeypatch):
    monkeypatch.setitem(
        config_module._MODEL_CATALOGS,
        "agy",
        lambda: {
            "gemini-4-argon": ["medium"],
            "gemini-4-hydrogen": ["medium"],
            "gemini-4-neon": ["medium"],
        },
    )
    monkeypatch.setitem(config_module._MODEL_CATALOGS, "codex", lambda: {"gpt-6-sol": ["high", "medium"], "sol": None})


def test_unset_write_model_displays_and_resolves_default(tmp_path, capsys):
    assert _main(tmp_path, "config", "get", "write_model") == 0
    shown = capsys.readouterr()
    assert shown.out == _DEFAULTS["write_model"] + "\n"
    assert not shown.err

    assert _main(tmp_path, "config", "list") == 0
    listed = capsys.readouterr()
    assert f"write_model {_DEFAULTS['write_model']}" in listed.out.splitlines()
    assert not listed.err

    assert config_module.resolve_model_candidates("write") == [("agy", "gemini-4-neon", "medium")]
    assert not _config_file(tmp_path).exists()


def test_config_list_orders_stage_models_top_down_with_write_last(tmp_path, capsys):
    expected = [
        "cli_model",
        "orchestrate_model",
        "execute_model",
        "review_model",
        "review_fast_model",
        "chores_model",
        "chores_fast_model",
        "write_model",
    ]
    assert _main(tmp_path, "config", "list") == 0
    keys = [line.split(" ", 1)[0] for line in capsys.readouterr().out.splitlines()]
    assert [key for key in keys if key.endswith("_model")] == expected
    assert keys.index("codex_fast_mode") > keys.index("write_model")


@pytest.mark.parametrize("stage", ["execute", "review", "review_fast", "chores", "chores_fast", "orchestrate", "write"])
def test_public_model_round_trip_and_environment_precedence(tmp_path, monkeypatch, capsys, stage):
    key = f"{stage}_model"
    assert _main(tmp_path, "config", "get", key) == 0
    assert capsys.readouterr().out == _DEFAULTS[key] + "\n"
    assert not _config_file(tmp_path).exists()
    saved = "claude:opus/high,agy:gemini-4-argon/medium,codex:gpt-6-sol"
    assert _main(tmp_path, "config", "set", key, saved) == 0
    assert not capsys.readouterr().err
    assert config_module.parse_unresolved_model_candidates(stage) == [
        ("claude", "opus", "high"),
        ("agy", "gemini-4-argon", "medium"),
        ("codex", "gpt-6-sol", "medium"),
    ]
    monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{key.upper()}", "claude:sonnet/low")
    assert _main(tmp_path, "config", "get", key) == 0
    assert capsys.readouterr().out == "claude:sonnet/low\n"
    assert _main(tmp_path, "config", "show") == 0
    assert f"{key} claude:sonnet/low\n" in capsys.readouterr().out
    assert _main(tmp_path, "config", "set", key, saved) != 0
    captured = capsys.readouterr()
    assert "優先" in captured.err and "保存済み" in captured.err
    assert "成功:" not in captured.out
    assert _saved(tmp_path)[key] == saved
    monkeypatch.delenv(f"AGENT_TOOLKIT_CONFIG_{key.upper()}")
    assert config_module.resolve_mutable_setting(key) == saved
    monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{key.upper()}", "")
    assert config_module.resolve_mutable_setting(key) == saved


@pytest.mark.parametrize("name", ["codex-balanced", "codex-near-primary", "codex-primary", "claude-balanced", "claude-primary"])
def test_engine_orders_save_exact_seven_stage_values_and_preserve_write(tmp_path, capsys, name):
    expected = config_settings.engine_order_models(name)
    kept = {"write_model": "agy:gemini-4-argon/high", "codex_fast_mode": "true", "dotfiles_mode": "minimal"}
    _write_config(tmp_path, kept)
    assert _main(tmp_path, "config", "engine-order", name) == 0
    assert not capsys.readouterr().err
    assert _saved(tmp_path) == {**kept, **expected}
    assert _main(tmp_path, "config", "get", *expected) == 0
    assert capsys.readouterr().out.splitlines() == list(expected.values())


def test_engine_order_preserves_custom_model_names_and_efforts(tmp_path, capsys):
    _write_config(
        tmp_path,
        {
            "execute_model": "codex:astra/xhigh,claude:opus/high",
            "cli_model": "claude:sonnet/low,codex:sol/medium",
        },
    )
    assert _main(tmp_path, "config", "engine-order", "claude-primary") == 0
    capsys.readouterr()
    saved = _saved(tmp_path)
    assert saved["execute_model"] == "claude:opus/high,codex:astra/xhigh,agy:gemini-4-neon/medium"
    assert saved["cli_model"] == "claude:sonnet/low,codex:sol/medium"
    assert _main(tmp_path, "config", "engine-order", "codex-balanced") == 0
    capsys.readouterr()
    saved = _saved(tmp_path)
    assert saved["execute_model"] == "agy:gemini-4-neon/medium,codex:astra/xhigh,claude:opus/high"
    assert saved["cli_model"] == "claude:sonnet/low,codex:sol/medium"
    assert "agy:" not in saved["orchestrate_model"]
    assert "agy:" not in saved["cli_model"]
    assert _main(tmp_path, "config", "engine-order", "codex-primary") == 0
    capsys.readouterr()
    saved = _saved(tmp_path)
    assert saved["execute_model"] == "codex:astra/xhigh,claude:opus/high,agy:gemini-4-neon/medium"
    assert saved["cli_model"] == "codex:sol/medium,claude:sonnet/low"


@pytest.mark.parametrize("arguments", [[], ["show"]])
@pytest.mark.parametrize("exists", [False, True])
def test_engine_order_listing_never_writes_settings(tmp_path, capsys, arguments, exists):
    if exists:
        _write_config(tmp_path, {"codex_fast_mode": "true"})
    before = _config_file(tmp_path).read_bytes() if exists else None
    assert _main(tmp_path, "config", "engine-order", *arguments) == 0
    shown = capsys.readouterr()
    assert not shown.err
    assert [line[:-1] for line in shown.out.splitlines() if not line.startswith(" ")] == [
        "codex-balanced",
        "codex-near-primary",
        "codex-primary",
        "claude-balanced",
        "claude-primary",
    ]
    assert (_config_file(tmp_path).read_bytes() if exists else None) == before


@pytest.mark.parametrize(
    "value",
    [
        "",
        "codex:",
        "other:model",
        "codex:a/b/c",
        "claude:model/",
        "claude:a,",
        "claude:a，codex:b",
        "claude:a, codex:b",
        "opencode:local",
        "opencode:local/a@",
    ],
)
def test_invalid_candidates_are_atomic_for_cli_and_environment(tmp_path, capsys, monkeypatch, value):
    path = _write_config(tmp_path, {"review_model": "claude:sonnet"})
    before = path.read_bytes()
    assert _main(tmp_path, "config", "set", "review_model", value) == 2
    assert "受理可能書式" in capsys.readouterr().err
    assert path.read_bytes() == before
    if value:
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", value)
        assert _main(tmp_path, "config", "get", "review_model") == 2
        assert "AGENT_TOOLKIT_CONFIG_REVIEW_MODEL" in capsys.readouterr().err
        assert path.read_bytes() == before


@pytest.mark.parametrize("stage", ["execute", "review", "review_fast", "chores", "chores_fast", "write"])
@pytest.mark.parametrize(
    ("value", "model", "effort"),
    [
        ("local/org/medium", "local/org/medium", "medium"),
        ("local/Qwen/model/high", "local/Qwen/model/high", "medium"),
        ("local/Qwen/model@thinking", "local/Qwen/model", "thinking"),
    ],
)
def test_opencode_paths_preserve_namespace_and_variant(tmp_path, capsys, stage, value, model, effort):
    candidate = f"opencode:{value}"
    assert _main(tmp_path, "config", "set", f"{stage}_model", candidate) == 0
    assert not capsys.readouterr().err
    assert config_module.resolve_model_candidates(stage) == [("opencode", model, effort)]
    assert config_module.resolve_model_candidates(candidate) == [("opencode", model, effort)]


def test_orchestrate_rejects_opencode_from_cli_and_environment(tmp_path, monkeypatch, capsys):
    assert _main(tmp_path, "config", "set", "orchestrate_model", "opencode:local/model") == 2
    assert "受理可能書式" in capsys.readouterr().err
    assert not _config_file(tmp_path).exists()
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_ORCHESTRATE_MODEL", "opencode:local/model")
    assert _main(tmp_path, "config", "get", "orchestrate_model") == 2
    assert "受理可能書式" in capsys.readouterr().err


def test_direct_candidates_preserve_order_and_bypass_saved_settings(tmp_path):
    path = _write_config(tmp_path, {"base_engine": "broken", "execute_model": "broken"})
    before = path.read_bytes()
    assert config_module.resolve_model_candidates("claude:sonnet/high,claude:sonnet/low,codex:gpt-6-sol") == [
        ("claude", "sonnet", "high"),
        ("claude", "sonnet", "low"),
        ("codex", "gpt-6-sol", "medium"),
    ]
    assert path.read_bytes() == before


def test_execute_uses_medium_by_default_but_keeps_explicit_candidates(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", raising=False)
    parse = config_module.parse_unresolved_model_candidates
    assert parse("execute") == [
        ("agy", "gemini-4-neon", "medium"),
        ("codex", "sol", "medium"),
        ("claude", "opus[1m]", "medium"),
    ]
    assert parse("codex:sol/low") == [("codex", "sol", "low")]
    _write_config(tmp_path, {"execute_model": "codex:sol/high"})
    assert parse("execute") == [("codex", "sol", "high")]
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:sol/low")
    assert parse("execute") == [("codex", "sol", "low")]


def test_hydrogen_model_accepted_without_warning(tmp_path, capsys):
    assert _main(tmp_path, "config", "set", "chores_fast_model", "agy:gemini-4-hydrogen/medium") == 0
    assert not capsys.readouterr().err
    assert config_module.resolve_mutable_setting("chores_fast_model") == "agy:gemini-4-hydrogen/medium"


def test_family_catalog_tracks_latest_without_rewriting_saved_value(tmp_path, monkeypatch, capsys):
    assert _main(tmp_path, "config", "set", "execute_model", "codex:sol/high") == 0
    capsys.readouterr()
    monkeypatch.setattr(
        codex_models,
        "list_models",
        lambda: [
            {"model": "gpt-6-sol", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
            {"model": "gpt-6.1-sol", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
        ],
    )
    assert config_module.resolve_model_candidates("execute") == [("codex", "gpt-6.1-sol", "high")]
    assert _saved(tmp_path) == {"execute_model": "codex:sol/high"}
    with pytest.raises(ValueError):
        config_module.resolve_model_candidates("codex:sol/max")


@pytest.mark.parametrize(
    "name", ["high_tier", "medium_tier", "low_tier", "execute_fast", "unknown", "codex:", "nosuch:model", "codex:a/b/c"]
)
def test_unknown_or_retired_model_types_are_rejected(name):
    with pytest.raises(ValueError, match="unknown model_type"):
        config_module.resolve_model_candidates(name)


def test_show_and_guidance_preserve_engineering_key_order(tmp_path, capsys):
    assert _main(tmp_path, "config", "show") == 0
    output = capsys.readouterr().out
    keys = [line.partition(" ")[0] for line in output.splitlines()]
    assert keys[:12] == ["config_dir", "state_dir", "data_dir", "private_notes", *_DEFAULTS]
    assert not _config_file(tmp_path).exists()
    assert _main(tmp_path, "config", "set", "missing-key", "x") == 2
    error = capsys.readouterr().err
    positions = [error.index(key) for key in _DEFAULTS]
    assert positions == sorted(positions)


def test_former_apply_preset_command_is_rejected(tmp_path, capsys):
    assert _main(tmp_path, "config", "apply-preset", "codex-primary") == 2
    assert "engine-order" in capsys.readouterr().err
    assert not _config_file(tmp_path).exists()


@pytest.mark.parametrize("name", ["unknown", "opencode-balanced", "opencode-near-primary"])
def test_removed_and_unknown_engine_orders_are_rejected_without_writing(tmp_path, capsys, name):
    assert _main(tmp_path, "config", "engine-order", name) == 2
    assert not capsys.readouterr().out
    assert not _config_file(tmp_path).exists()


def test_unknown_model_and_effort_warn_but_persist(tmp_path, capsys):
    value = "codex:new-model/hgih"
    assert _main(tmp_path, "config", "set", "chores_model", value) == 0
    diagnostic = capsys.readouterr().err
    assert "モデル名" in diagnostic and "effort" in diagnostic and value in diagnostic
    assert diagnostic.count("警告: ") == 2 and diagnostic.count("次の操作: ") == 1
    assert _saved(tmp_path) == {"chores_model": value}


def test_live_catalog_accepts_new_model_and_checks_its_effort(tmp_path, capsys, monkeypatch):
    monkeypatch.setitem(config_module._MODEL_CATALOGS, "codex", lambda: {"new-from-host": ["low"]})
    assert _main(tmp_path, "config", "set", "write_model", "codex:new-from-host/low") == 0
    assert not capsys.readouterr().err
    assert _main(tmp_path, "config", "set", "write_model", "codex:new-from-host/high") == 0
    observed = capsys.readouterr().err
    assert "effort" in observed and "モデル名" not in observed


def test_missing_catalog_is_reported_once_without_refusing_save(tmp_path, capsys, monkeypatch):
    def missing():
        raise FileNotFoundError("synthetic: agyが見つかりません")

    monkeypatch.setitem(config_module._MODEL_CATALOGS, "agy", missing)
    value = "agy:one/low,agy:two/high,claude:unlisted/medium"
    assert _main(tmp_path, "config", "set", "write_model", value) == 0
    observed = capsys.readouterr().err
    assert observed.count("警告:") == 1
    assert "候補を確かめていません" in observed and "agyが見つかりません" in observed
    assert _saved(tmp_path)["write_model"] == value


def test_claude_model_is_not_checked_but_unknown_effort_warns(tmp_path, capsys):
    assert _main(tmp_path, "config", "set", "write_model", "claude:new-from-host/ultra") == 0
    assert not capsys.readouterr().err
    assert _main(tmp_path, "config", "set", "write_model", "claude:new-from-host/hgih") == 0
    assert "effort" in capsys.readouterr().err


def test_catalog_failure_is_deferred_and_explicit_id_needs_no_catalog(tmp_path, monkeypatch, capsys):
    assert _main(tmp_path, "config", "set", "execute_model", "codex:sol/max") == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "get", "execute_model") == 0
    assert capsys.readouterr().out == "codex:sol/max\n"
    with pytest.raises(ValueError):
        config_module.resolve_model_candidates("execute")
    assert _main(tmp_path, "config", "set", "execute_model", "codex:gpt-6-sol/high") == 0

    def fail_catalog():
        raise AssertionError("完全IDはカタログ取得を必要としない")

    monkeypatch.setattr(codex_models, "list_models", fail_catalog)
    assert config_module.resolve_model_candidates("execute") == [("codex", "gpt-6-sol", "high")]


@pytest.mark.parametrize(
    ("available", "action"),
    [(False, "Antigravity CLIを導入"), (True, "Antigravityにログインし直し")],
)
def test_catalog_warning_keeps_saving_and_explains_how_to_restore_agy(tmp_path, monkeypatch, capsys, available, action):
    def binary(_env):
        if not available:
            raise FileNotFoundError
        return "agy"

    def models(command, **_kwargs):
        return subprocess.CompletedProcess(command, 1, "", "authentication failed: secret-in-diagnostic")

    monkeypatch.setattr(effort.antigravity_cli, "binary", binary)
    monkeypatch.setattr(effort.process_tree, "run_with_timeout", models)
    monkeypatch.setitem(config_module._MODEL_CATALOGS, "agy", effort.agy_models)
    value = "agy:user-model/high"
    assert _main(tmp_path, "config", "set", "execute_model", value) == 0
    error = capsys.readouterr().err
    assert "一覧を取得できず" in error
    assert action in error
    assert "secret-in-diagnostic" not in error
    assert _saved(tmp_path)["execute_model"] == value
