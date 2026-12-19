from __future__ import annotations

import functools
import typing

import pytest

from agent_toolkit._atk import config as config_module
from agent_toolkit._atk import config_resolution, config_screen, config_stage_models
from agent_toolkit._common import codex_models, usage_allocation, usage_settings
from agent_toolkit._testing.config_support import (
    _DEFAULTS,
    _config_file,
    _isolate_platformdirs,
    _isolate_serve_environment_fixture,
    _main,
    _write_config,
)

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]

_STAGES = ["execute", "review", "review_fast", "chores", "chores_fast", "orchestrate", "write"]


def _cutover(**models: str) -> usage_allocation.Snapshot:
    return usage_allocation.Snapshot(
        cutover=usage_allocation.Cutover(
            source_revision="synthetic",
            generation=1,
            members=("local",),
            initial_models=typing.cast("tuple[tuple[usage_allocation.Stage, str], ...]", tuple(models.items())),
        )
    )


@pytest.mark.parametrize("stage", _STAGES)
def test_cold_start_puts_codex_first_except_orchestration(stage):
    candidates, origin = config_resolution.stage_model_candidates(stage)
    assert origin == "initial"
    first = candidates.split(",", 1)[0]
    if stage == "orchestrate":
        assert first.startswith("claude:")
    elif stage == "chores":
        assert first == "claude:sonnet[1m]/low", candidates
    elif stage != "write":
        assert first.startswith("codex:luna/" if stage.endswith("_fast") else "codex:astra/"), candidates


def test_get_keeps_an_empty_line_at_either_end(tmp_path, capsys):
    value = "claude:haiku,codex:luna"
    _write_config(tmp_path, {"write_models": value})
    assert _main(tmp_path, "config", "get", "write_models", "execute_models") == 0
    assert capsys.readouterr().out == f"{value}\n\n"
    assert _main(tmp_path, "config", "get", "execute_models", "write_models") == 0
    assert capsys.readouterr().out == f"\n{value}\n"


def test_unset_stage_uses_initial_candidates_without_writing(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(
        codex_models,
        "list_models",
        lambda: [{"model": "gpt-6.3-astra", "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}],
    )
    assert _main(tmp_path, "config", "get", "write_model") == 0
    shown = capsys.readouterr()
    assert shown.out == _DEFAULTS["write_model"] + "\n"
    assert not shown.err
    assert config_module.resolve_model_candidates("write") == [
        ("agy", "gemini-4-neon", "medium"),
        ("agy", "gemini-4-hydrogen", "medium"),
        ("claude", "opus[1m]", "medium"),
        ("codex", "gpt-6.3-astra", "medium"),
    ]
    assert config_resolution.stage_model_candidates("write") == (_DEFAULTS["write_model"], "initial")
    assert not _config_file(tmp_path).exists()


def test_config_list_no_longer_shows_stage_models_as_settings(tmp_path, capsys):
    assert _main(tmp_path, "config", "list") == 0
    keys = [line.split(" ", 1)[0] for line in capsys.readouterr().out.splitlines()]
    assert not [key for key in keys if key in _DEFAULTS]


@pytest.mark.parametrize("stage", _STAGES)
def test_set_and_temporary_reject_stage_models_with_migration_guidance(tmp_path, capsys, stage):
    key = f"{stage}_model"
    for arguments in (
        ("config", "set", key, "claude:opus/high"),
        ("config", "set", key, "--clear"),
        ("config", "temporary", "set", key, "claude:opus/high"),
    ):
        assert _main(tmp_path, *arguments) == 2
        captured = capsys.readouterr()
        assert f"{key}s" in captured.err
        assert "atk config usage" in captured.err
        assert "成功:" not in captured.out
    assert not _config_file(tmp_path).exists()


@pytest.mark.parametrize("stage", _STAGES)
def test_environment_is_the_explicit_candidate_for_that_launch(tmp_path, monkeypatch, capsys, stage):
    key = f"{stage}_model"
    monkeypatch.setattr(config_resolution, "_allocation_snapshot", lambda: _cutover(**{stage: "codex:gpt-6-sol/high"}))
    # 移行の記録の値を先頭に置き、欠けた既定の系列だけを末尾に補う。  pyfltr: allow-comment
    recorded = config_resolution.with_default_families(stage, "codex:gpt-6-sol/high")
    assert config_resolution.stage_model_candidates(stage) == (recorded, "initial")
    monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{key.upper()}", "claude:sonnet/low")
    assert _main(tmp_path, "config", "get", key) == 0
    assert capsys.readouterr().out == "claude:sonnet/low\n"
    assert config_resolution.stage_model_candidates(stage) == ("claude:sonnet/low", "explicit")
    monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{key.upper()}", "")
    assert config_resolution.stage_model_candidates(stage) == (recorded, "initial")


@pytest.mark.parametrize("arguments", [[], ["show"], ["codex-primary"], ["unknown"]])
def test_engine_order_is_retired_with_guidance_and_never_writes(tmp_path, capsys, arguments):
    path = _write_config(tmp_path, {"claude_code_mode": "false"})
    before = path.read_bytes()
    assert _main(tmp_path, "config", "engine-order", *arguments) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "engine-order" in captured.err and "atk config usage" in captured.err
    assert path.read_bytes() == before


def test_legacy_value_is_read_until_cutover_and_then_only_the_recorded_value(tmp_path, monkeypatch):
    _write_config(tmp_path, {"execute_model": "claude:opus/high,codex:sol/low"})
    monkeypatch.setattr(config_resolution, "_allocation_snapshot", lambda: None)
    complete = functools.partial(config_resolution.with_default_families, "execute")
    assert config_resolution.stage_model_candidates("execute") == (complete("claude:opus/high,codex:sol/low"), "initial")
    recorded = _cutover(execute="codex:sol/high")
    monkeypatch.setattr(config_resolution, "_allocation_snapshot", lambda: recorded)
    _write_config(tmp_path, {"execute_model": "claude:sonnet/low"})
    assert config_resolution.stage_model_candidates("execute") == (complete("codex:sol/high"), "initial")
    # 移行の記録に無い工程は保存値を読み直さず、初回候補の既定値を使う。  pyfltr: allow-comment
    _write_config(tmp_path, {"review_model": "claude:sonnet/low"})
    assert config_resolution.stage_model_candidates("review") == (_DEFAULTS["review_model"], "initial")


def test_unreadable_legacy_value_falls_back_to_the_default(tmp_path, monkeypatch):
    _write_config(tmp_path, {"chores_model": "codex:a/b/c"})
    monkeypatch.setattr(config_resolution, "_allocation_snapshot", lambda: None)
    assert config_resolution.stage_model_candidates("chores") == (_DEFAULTS["chores_model"], "initial")


@pytest.mark.parametrize(
    "value",
    ["codex:", "other:model", "codex:a/b/c", "claude:model/", "claude:a,", "claude:a，codex:b", "opencode:local/a@"],
)
def test_invalid_environment_candidates_are_rejected(tmp_path, capsys, monkeypatch, value):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", value)
    assert _main(tmp_path, "config", "get", "review_model") == 2
    assert "AGENT_TOOLKIT_CONFIG_REVIEW_MODEL" in capsys.readouterr().err
    with pytest.raises(ValueError, match="受理可能書式"):
        config_module.resolve_model_candidates("review")


@pytest.mark.parametrize(
    ("value", "model", "effort"),
    [
        ("local/org/medium", "local/org/medium", "medium"),
        ("local/Qwen/model/high", "local/Qwen/model/high", "medium"),
        ("local/Qwen/model@thinking", "local/Qwen/model", "thinking"),
    ],
)
def test_opencode_paths_preserve_namespace_and_variant(monkeypatch, value, model, effort):
    candidate = f"opencode:{value}"
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", candidate)
    assert config_module.resolve_model_candidates("execute") == [("opencode", model, effort)]
    assert config_module.resolve_model_candidates(candidate) == [("opencode", model, effort)]


def test_orchestrate_rejects_opencode_from_environment(tmp_path, monkeypatch, capsys):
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


def test_execute_uses_medium_by_default_but_keeps_explicit_candidates(monkeypatch):
    monkeypatch.setattr(config_resolution, "_allocation_snapshot", lambda: None)
    parse = config_module.parse_unresolved_model_candidates
    assert parse("execute") == [
        ("codex", "astra", "medium"),
        ("claude", "opus[1m]", "medium"),
        ("agy", "gemini-4-neon", "medium"),
        ("agy", "claude-opus-5-5", "medium"),
    ]
    assert parse("codex:sol/low") == [("codex", "sol", "low")]
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:sol/low")
    assert parse("execute") == [("codex", "sol", "low")]


def test_family_candidates_track_the_latest_catalog_entry(monkeypatch):
    monkeypatch.setattr(config_resolution, "_allocation_snapshot", lambda: _cutover(execute="codex:astra/high"))
    # 系列名の解決だけを見るため、既定の系列を補わない。  pyfltr: allow-comment
    monkeypatch.setattr(config_resolution, "usable_user_candidates", lambda *_: "")
    monkeypatch.setattr(
        codex_models,
        "list_models",
        lambda: [
            {"model": "gpt-6.2-astra", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
            {"model": "gpt-6.3-astra", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
        ],
    )
    assert config_module.resolve_model_candidates("execute") == [("codex", "gpt-6.3-astra", "high")]
    with pytest.raises(ValueError):
        config_module.resolve_model_candidates("codex:astra/max")


@pytest.mark.parametrize("name", ["unknown", "codex:", "nosuch:model", "codex:a/b/c"])
def test_unknown_or_retired_model_types_are_rejected(name):
    with pytest.raises(ValueError, match="unknown model_type"):
        config_module.resolve_model_candidates(name)


@pytest.mark.parametrize("stage", _STAGES)
def test_shared_stage_override_and_precedence(tmp_path, monkeypatch, capsys, stage):
    key = f"{stage}_models"
    monkeypatch.setitem(config_stage_models.MODEL_CATALOGS, "agy", lambda: {"one": ["high"], "two": ["low"]})
    previous = config_resolution.stage_model_candidates(stage)
    if stage == "write":
        assert _main(tmp_path, "config", "set", key, "agy:one/high") == 0
        with monkeypatch.context() as exhausted:
            exhausted.setattr(config_resolution, "usable_user_candidates", lambda *_: "")
            assert config_resolution.stage_model_candidates(stage) == ("agy:one/high", "user")
    for single, missing in (("claude:haiku", "codex"), ("codex:luna", "claude")):
        if stage == "write":
            assert _main(tmp_path, "config", "set", key, single) == 0
            assert config_screen.saved_setting_value(key) == single
            continue
        assert _main(tmp_path, "config", "set", key, single) == 2
        assert missing in capsys.readouterr().err
        with pytest.raises(ValueError, match=missing):
            config_screen.update_settings({"action": "set", "key": key, "value": single})
    both = "claude:haiku/low,codex:luna/medium"
    assert _main(tmp_path, "config", "set", key, f"agy:one/high,agy:two/low,{both}") == 0
    assert config_module.resolve_model_candidates(stage)[:2] == [("agy", "one", "high"), ("agy", "two", "low")]
    both = f"agy:two/low,{both}"
    assert _main(tmp_path, "config", "set", key, both) == 0
    assert config_resolution.stage_model_candidates(stage) == ("agy:two/low", "user")
    assert _main(tmp_path, "config", "temporary", "set", key, "claude:haiku") == 0
    assert config_resolution.stage_model_candidates(stage) == ("claude:haiku", "temporary")
    with monkeypatch.context() as env:
        env.setenv(f"AGENT_TOOLKIT_CONFIG_{stage.upper()}_MODEL", "agy:four")
        assert config_resolution.stage_model_candidates(stage) == ("agy:four", "explicit")
    assert _main(tmp_path, "config", "temporary", "clear", key) == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "get", key) == 0
    assert capsys.readouterr().out == both + "\n"
    assert _main(tmp_path, "config", "set", key, "--clear") == 0
    assert config_resolution.stage_model_candidates(stage) == previous


@pytest.mark.parametrize("stage", _STAGES)
def test_rejected_effort_keeps_stage_and_temporary_deadline(tmp_path, capsys, stage):
    key = f"{stage}_models"
    valid = "claude:haiku/low,codex:luna/medium"
    bad = "claude:haiku[1m]/ultra,codex:luna/medium"
    assert _main(tmp_path, "config", "set", key, valid) == 0
    assert _main(tmp_path, "config", "set", key, f"{valid},{bad}") == 2
    error = capsys.readouterr().err
    assert key in error and bad.split(",")[0] in error and "low, medium, high" in error
    assert config_screen.saved_setting_value(key) == valid
    assert _main(tmp_path, "config", "temporary", "set", key, valid, "--until", "2099-01-01T00:00:00Z") == 0
    before = usage_settings.read_settings()
    for action in ("set", "temporary", "temporary-value"):
        with pytest.raises(ValueError, match="非対応"):
            config_screen.update_settings({"action": action, "key": key, "value": bad})
    assert usage_settings.read_settings() == before
    assert _main(tmp_path, "config", "temporary", "clear", key) == 0
    assert config_screen.saved_setting_value(key) == valid


@pytest.mark.parametrize("engine", ["codex", "agy"])
def test_levels_across_connections(tmp_path, monkeypatch, capsys, engine):
    key = "execute_models"
    catalogs = {"subscription": {"chosen": ["low"]}, "credits": {"chosen": ["ultra"]}, "payg": {"other": None}}
    monkeypatch.setattr(config_stage_models, "reference", lambda *_: "configured")
    monkeypatch.setattr(config_stage_models, "connection_catalog", lambda _, kind, *, fetch: catalogs[kind])
    prefix = "claude:haiku/low," + ("codex:luna/medium," if engine == "agy" else "")
    value = f"{prefix}{engine}:chosen/ultra"
    assert _main(tmp_path, "config", "set", key, value) == 0
    assert _main(tmp_path, "config", "set", key, f"{prefix}{engine}:chosen") == 2
    assert "low, ultra" in capsys.readouterr().err
    catalogs["payg"]["chosen"] = None
    assert _main(tmp_path, "config", "set", key, f"{prefix}{engine}:chosen") == 0
    assert "未確認" in capsys.readouterr().err


def test_unknown_effort_is_not_a_rejection_and_cache_precedes_fetch(tmp_path, monkeypatch, capsys):
    calls = []

    def catalog(_engine, kind, *, fetch):
        calls.append((kind, fetch))
        if fetch:
            raise OSError("secret detail")
        return {"chosen": ["low"]} if kind == "payg" else None

    monkeypatch.setattr(config_stage_models, "reference", lambda *_: "configured")
    monkeypatch.setattr(config_stage_models, "connection_catalog", catalog)
    key = "execute_models"
    assert _main(tmp_path, "config", "set", key, "codex:chosen/low,claude:haiku/low") == 0
    assert not any(fetch for _, fetch in calls)
    assert _main(tmp_path, "config", "set", key, "codex:chosen/high,claude:future/high") == 0
    error = capsys.readouterr().err
    assert "未確認" in error and "secret detail" not in error
    assert config_screen.saved_setting_value(key) == "codex:chosen/high,claude:future/high"


def test_family_and_custom_variant_use_advertised_values(tmp_path, monkeypatch, capsys):
    key = "execute_models"
    assert _main(tmp_path, "config", "set", key, "codex:luna/ultra,claude:haiku") == 2
    assert "xhigh" in capsys.readouterr().err
    monkeypatch.setattr(config_stage_models.effort, "opencode_variants", lambda _model: ("custom",))
    assert _main(tmp_path, "config", "set", key, "claude:haiku,codex:luna,opencode:p/m@custom") == 0
    assert _main(tmp_path, "config", "set", key, "claude:haiku,codex:luna,opencode:p/m") == 2
    assert "custom" in capsys.readouterr().err
    assert config_screen.saved_setting_value(key) == "claude:haiku,codex:luna,opencode:p/m@custom"
