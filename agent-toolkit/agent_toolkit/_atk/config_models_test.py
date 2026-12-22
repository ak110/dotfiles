"""工程別モデルの設定を、公開の操作と試験専用の初回候補で確かめる。  pyfltr: allow-comment

候補の並びと出所は`atk config snapshot`（設定画面が読む値）、起動に渡る候補は`orchestrator.resolve_specs`で観測する。
製品の初回候補を読むのは`test_product_initial_candidates`だけで、ほかは`config`のfixtureが渡す固定の値を使う。
"""

from __future__ import annotations

import io
import json
import types
import typing

import pytest

from agent_toolkit._atk import config_settings, orchestrator
from agent_toolkit._common import codex_models, effort
from agent_toolkit._testing.config_support import (
    _config_file,
    _isolate_platformdirs,
    _main,
    _saved,
    _write_config,
    observe_stopping_subscriptions,
)

__all__ = ["_isolate_platformdirs"]

_STAGES = ["orchestrate", "execute", "review", "review_fast", "chores", "chores_fast", "write"]
_INITIAL = "claude:opus/high,codex:sol/low,agy:one/low,agy:two/low"
_BOTH = "claude:haiku/low,codex:luna/medium"


class _Result(typing.NamedTuple):
    code: int
    out: str
    err: str


class _Config:
    def __init__(self, tmp_path, monkeypatch, capsys) -> None:
        self._tmp_path, self._monkeypatch, self._capsys = tmp_path, monkeypatch, capsys

    def __call__(self, *arguments: str) -> _Result:
        self._capsys.readouterr()
        code = _main(self._tmp_path, "config", *arguments)
        return _Result(code, *self._capsys.readouterr())

    def screen(self, **operation: str) -> _Result:
        """設定画面と同じ操作を、`atk config update`の標準入力から渡す。  pyfltr: allow-comment"""
        stdin = types.SimpleNamespace(buffer=io.BytesIO(json.dumps(operation).encode()))
        with self._monkeypatch.context() as patch:
            patch.setattr("sys.stdin", stdin)
            return self("update")

    def candidates(self, stage: str) -> tuple[str, str]:
        """工程の現在の候補列と出所を返す。  pyfltr: allow-comment"""
        row = json.loads(self("snapshot", "--read-only").out)["settings"][f"{stage}_models"]["stage"]
        return row["candidates"], row["origin"]

    def migrate(self) -> None:
        """期間配分の最初の見直しを始め、その時の保存値を移行の記録に残す。  pyfltr: allow-comment"""
        assert self("allocation", "claim").code == 0


@pytest.fixture(name="config")
def _config_fixture(tmp_path, monkeypatch, capsys) -> _Config:
    for stage in _STAGES:
        monkeypatch.setitem(config_settings.MODEL_DEFAULTS, f"{stage}_model", _INITIAL)
    monkeypatch.setattr(effort, "fetch_agy_models", lambda key="": {"one": ["low", "high"], "two": ["low"]})
    return _Config(tmp_path, monkeypatch, capsys)


def _launch(model_type: str) -> list[tuple[str, str, str]]:
    return orchestrator.resolve_specs(rerun_action="再実行する", raise_error=True, model_type=model_type)


def _codex_model(name: str, *levels: str) -> dict[str, typing.Any]:
    return {"model": name, "supportedReasoningEfforts": [{"reasoningEffort": level} for level in levels]}


def test_product_initial_candidates(tmp_path, capsys):
    """利用ガイドの「候補の決まり方と確認」の表にある、設定がない時の候補を保つ。  pyfltr: allow-comment"""
    documented = {
        "orchestrate_model": "claude:opus[1m]/medium,codex:astra/high",
        "execute_model": "codex:astra/medium,claude:opus[1m]/medium,agy:gemini-4-neon/medium,agy:claude-opus-5-5/medium",
        "review_model": "codex:astra/medium,claude:sonnet[1m]/medium,agy:gemini-4-hydrogen/medium,agy:claude-sonnet-5-5/medium",
        "review_fast_model": "codex:luna/medium,claude:haiku/medium,agy:gemini-4-hydrogen/medium,agy:claude-sonnet-5-5/low",
        "chores_model": "claude:sonnet[1m]/low,codex:astra/medium,agy:gemini-4-neon/medium,agy:claude-sonnet-5-5/low",
        "chores_fast_model": "codex:luna/medium,agy:gemini-4-hydrogen/medium,claude:haiku/low,agy:claude-sonnet-5-5/low",
        "write_model": "agy:gemini-4-neon/medium,agy:gemini-4-hydrogen/medium,claude:opus[1m]/medium,codex:astra/medium",
    }
    assert _main(tmp_path, "config", "get", *documented) == 0
    assert dict(zip(documented, capsys.readouterr().out.splitlines(), strict=True)) == documented


def test_unset_stage_uses_initial_candidates_without_writing(tmp_path, config):
    assert config("get", "write_model") == (0, _INITIAL + "\n", "")
    assert config.candidates("write") == (_INITIAL, "initial")
    resolved = [("claude", "opus", "high"), ("codex", "gpt-6-sol", "low"), ("agy", "one", "low"), ("agy", "two", "low")]
    assert _launch("write") == resolved
    assert not _config_file(tmp_path).exists()


def test_get_keeps_an_empty_line_at_either_end(config):
    assert config("set", "write_models", _BOTH).code == 0
    assert config("get", "write_models", "execute_models").out == f"{_BOTH}\n\n"
    assert config("get", "execute_models", "write_models").out == f"\n{_BOTH}\n"


@pytest.mark.parametrize("stage", _STAGES)
def test_retired_stage_keys_are_rejected_with_migration_guidance(tmp_path, config, stage):
    key = f"{stage}_model"
    listed = [line.split(" ", 1)[0] for line in config("list").out.splitlines()]
    assert f"{key}s" in listed and key not in listed
    for arguments in (("set", key, _BOTH), ("set", key, "--clear"), ("temporary", "set", key, _BOTH)):
        result = config(*arguments)
        assert result.code == 2 and f"{key}s" in result.err and "atk config usage" in result.err
        assert "成功:" not in result.out
    assert not _config_file(tmp_path).exists()
    assert config.candidates(stage) == (_INITIAL, "initial")


@pytest.mark.parametrize("arguments", [[], ["show"], ["codex-primary"], ["unknown"]])
def test_engine_order_is_retired_with_guidance_and_never_writes(tmp_path, config, arguments):
    path = _write_config(tmp_path, {"claude_code_mode": "false"})
    before = path.read_bytes()
    result = config("engine-order", *arguments)
    assert result.code == 2 and not result.out
    assert "engine-order" in result.err and "atk config usage" in result.err
    assert path.read_bytes() == before


@pytest.mark.parametrize("stage", _STAGES)
def test_environment_then_temporary_then_saved_then_initial(tmp_path, monkeypatch, config, stage):
    key = f"{stage}_models"
    saved = f"agy:two/low,agy:one/high,{_BOTH}"
    assert config("set", key, saved).code == 0
    # この環境はClaudeとCodexの利用条件を確認できないため、保存値のうちagyの候補だけを指定順に使う。  pyfltr: allow-comment
    assert config.candidates(stage) == ("agy:two/low,agy:one/high", "user")
    assert config("temporary", "set", key, "claude:haiku").code == 0
    assert config.candidates(stage) == ("claude:haiku", "temporary")
    with monkeypatch.context() as launch:
        launch.setenv(f"AGENT_TOOLKIT_CONFIG_{stage.upper()}_MODEL", "agy:four")
        assert config.candidates(stage) == ("agy:four", "explicit")
        launch.setenv(f"AGENT_TOOLKIT_CONFIG_{stage.upper()}_MODEL", "")
        assert config.candidates(stage) == ("claude:haiku", "temporary")
    assert config("temporary", "clear", key).code == 0
    assert config("get", key).out == saved + "\n"
    assert config("set", key, "--clear").code == 0
    assert key not in _saved(tmp_path)
    assert config.candidates(stage) == (_INITIAL, "initial")


@pytest.mark.parametrize("stage", _STAGES)
@pytest.mark.parametrize(("single", "missing"), [("claude:haiku", "codex"), ("codex:luna", "claude")])
def test_only_writing_accepts_a_single_engine_and_keeps_it_when_unusable(tmp_path, config, stage, single, missing):
    key = f"{stage}_models"
    if stage == "write":
        assert config("set", key, single).code == 0
        assert config.candidates(stage) == (single, "user")
        return
    for result in (config("set", key, single), config.screen(action="set", key=key, value=single)):
        assert result.code == 2 and missing in result.err
    assert not _config_file(tmp_path).exists()
    assert config("set", key, _BOTH).code == 0
    assert config.candidates(stage) == (_INITIAL, "initial"), "使える候補がない保存値は初回候補に戻る"


def test_legacy_value_is_read_until_migration_and_then_only_the_recorded_value(tmp_path, monkeypatch, config):
    recorded = ("agy:two/high,agy:one/low", "initial")
    _write_config(tmp_path, {"execute_model": "agy:two/high"})
    assert config.candidates("execute") == recorded
    with monkeypatch.context() as older:
        # reviewがまだ無かった版で移行した記録を作る。  pyfltr: allow-comment
        older.delitem(config_settings.MODEL_DEFAULTS, "review_model")
        config.migrate()
    path = _write_config(tmp_path, dict.fromkeys(("execute_model", "chores_model", "review_model"), "agy:one/high"))
    before = path.read_bytes()
    assert config.candidates("execute") == recorded
    for stage in ("chores", "review"):
        assert config.candidates(stage) == (_INITIAL, "initial")
    config.migrate()
    assert config.candidates("execute") == recorded
    assert path.read_bytes() == before


def test_unreadable_legacy_value_falls_back_to_the_initial_candidates(tmp_path, config):
    _write_config(tmp_path, {"chores_model": "codex:a/b/c"})
    assert config.candidates("chores") == (_INITIAL, "initial")


@pytest.mark.parametrize("migrated", [False, True])
@pytest.mark.parametrize(
    ("legacy", "permitted", "added"),
    [
        ("agy:two/high", True, "claude:opus/high,codex:sol/low,agy:one/low"),
        ("agy:two/high", False, "agy:one/low"),
        ("codex:gpt-6-sol/high,claude:opus[1m]/low", True, "agy:one/low,agy:two/low"),
    ],
)
def test_missing_permitted_families_follow_the_legacy_order(tmp_path, config, migrated, legacy, permitted, added):
    if permitted:
        observe_stopping_subscriptions()
    _write_config(tmp_path, {"execute_model": legacy})
    if migrated:
        config.migrate()
    assert config.candidates("execute") == (f"{legacy},{added}", "initial")


@pytest.mark.parametrize(
    "value", ["codex:", "other:model", "codex:a/b/c", "claude:model/", "claude:a,", "claude:a，codex:b", "opencode:local/a@"]
)
def test_invalid_candidates_are_rejected_with_their_source(tmp_path, monkeypatch, config, value):
    result = config("set", "review_models", value)
    assert result.code == 2 and "受理可能書式" in result.err and "review_models" in result.err
    assert not _config_file(tmp_path).exists()
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", value)
    result = config("get", "review_model")
    assert result.code == 2 and "AGENT_TOOLKIT_CONFIG_REVIEW_MODEL" in result.err
    with pytest.raises(ValueError, match="受理可能書式"):
        _launch("review")


def test_orchestrate_rejects_opencode(monkeypatch, config):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_ORCHESTRATE_MODEL", "opencode:local/model")
    result = config("get", "orchestrate_model")
    assert result.code == 2 and "受理可能書式" in result.err


@pytest.mark.parametrize("name", ["unknown", "codex:", "nosuch:model", "codex:a/b/c"])
def test_unknown_model_types_are_rejected_at_launch(name):
    with pytest.raises(ValueError, match="unknown model_type"):
        _launch(name)


@pytest.mark.parametrize(
    ("value", "model", "variant"),
    [
        ("local/org/medium", "local/org/medium", "medium"),
        ("local/Qwen/model/high", "local/Qwen/model/high", "medium"),
        ("local/Qwen/model@thinking", "local/Qwen/model", "thinking"),
    ],
)
def test_opencode_paths_preserve_namespace_and_variant(monkeypatch, value, model, variant):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", f"opencode:{value}")
    assert _launch("execute") == _launch(f"opencode:{value}") == [("opencode", model, variant)]


def test_direct_candidates_preserve_order_and_bypass_saved_settings(tmp_path):
    path = _write_config(tmp_path, {"base_engine": "broken", "execute_model": "broken", "execute_models": "broken"})
    before = path.read_bytes()
    assert _launch("claude:sonnet/high,claude:sonnet/low,codex:gpt-6-sol") == [
        ("claude", "sonnet", "high"),
        ("claude", "sonnet", "low"),
        ("codex", "gpt-6-sol", "medium"),
    ]
    assert path.read_bytes() == before


def test_family_candidates_track_the_latest_catalog_entry(monkeypatch):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:sol/high")
    catalog = [_codex_model("gpt-6.10-sol", "high"), _codex_model("gpt-6.9-sol", "high", "max")]
    monkeypatch.setattr(codex_models, "list_models", lambda: catalog)
    assert _launch("execute") == [("codex", "gpt-6.10-sol", "high")]
    with pytest.raises(ValueError, match="gpt-6.10-sol"):
        _launch("codex:sol/max")


@pytest.mark.parametrize("stage", _STAGES)
def test_rejected_effort_keeps_saved_and_temporary_values(tmp_path, config, stage):
    key = f"{stage}_models"
    bad = "claude:haiku[1m]/ultra"
    assert config("set", key, _BOTH).code == 0
    assert config("temporary", "set", key, _BOTH, "--until", "2099-01-01T00:00:00Z").code == 0
    before = _saved(tmp_path), config("temporary", "show", "--json")
    assert "2099-01-01T00:00:00Z" in before[1].out
    rejected = [config("set", key, f"{_BOTH},{bad}"), config("temporary", "set", key, bad)]
    screen_actions = ("set", "temporary", "temporary-value")
    rejected += [config.screen(action=action, key=key, value=f"{bad},codex:luna/medium") for action in screen_actions]
    for result in rejected:
        assert result.code == 2 and key in result.err and bad in result.err and "low, medium, high" in result.err
    assert (_saved(tmp_path), config("temporary", "show", "--json")) == before


@pytest.mark.parametrize("setting", ["codex_credits_provider", "codex_payg_provider", "gemini_credits_api_key"])
@pytest.mark.parametrize("known", [True, False])
def test_effort_is_checked_across_configured_connections(monkeypatch, config, setting, known):
    """追加の接続の一覧も合わせて判定し、どこかの接続で推論強度の情報が欠ければ拒否しない。  pyfltr: allow-comment"""
    engine = "codex" if setting.startswith("codex") else "agy"
    extra = ["ultra"] if known else None
    monkeypatch.setattr(effort, "fetch_agy_models", lambda key="": {"chosen": extra if key else ["low"]})
    own = _codex_model("chosen", *extra) if extra else {"model": "chosen"}
    monkeypatch.setattr(codex_models, "list_models", lambda: [_codex_model("chosen", "low")])
    monkeypatch.setattr(codex_models, "list_models_at", lambda _command, **_: [own])
    assert config("set", "codex_payg_weekly_budget_usd", "unlimited").code == 0
    assert config("set", setting, "fixture").code == 0
    others = "claude:haiku" if engine == "codex" else "claude:haiku,codex:chosen/low"
    omitted = config("set", "execute_models", f"{others},{engine}:chosen")
    if not known:
        assert omitted.code == 0 and "未確認" in omitted.err
        return
    assert omitted.code == 2 and "medium" in omitted.err and "low, ultra" in omitted.err
    accepted = config("set", "execute_models", f"{others},{engine}:chosen/ultra")
    assert accepted.code == 0 and "未確認" not in accepted.err


def test_known_catalog_precedes_fetch_and_unknown_effort_is_only_a_warning(monkeypatch, config):
    failed = []

    def unavailable():
        failed.append("subscription")
        raise OSError("secret detail")

    monkeypatch.setattr(codex_models, "list_models", unavailable)
    monkeypatch.setattr(codex_models, "list_models_at", lambda _command, **_: [_codex_model("chosen", "low")])
    key = "execute_models"
    assert config("set", "codex_credits_provider", "fixture").code == 0
    for _ in range(2):
        result = config("set", key, "claude:haiku,codex:chosen/low")
        assert result.code == 0 and "未確認" not in result.err
    assert len(failed) == 1, "取得済みの一覧で判定できれば、別の接続の一覧を取りに行かない"
    value = "claude:future/high,codex:chosen/high"
    result = config("set", key, value)
    assert result.code == 0 and "secret detail" not in result.err
    assert all(f"{candidate} はeffort high が未確認" in result.err for candidate in value.split(","))
    assert config("get", key).out == value + "\n"


def test_family_and_custom_variant_use_advertised_values(monkeypatch, config):
    key = "execute_models"
    result = config("set", key, "claude:haiku,codex:luna/ultra")
    assert result.code == 2 and "low, medium, xhigh" in result.err
    monkeypatch.setattr(effort, "opencode_variants", lambda _model: ("custom",))
    value = "claude:haiku,codex:luna,opencode:p/m@custom"
    assert config("set", key, value).code == 0
    result = config("set", key, "claude:haiku,codex:luna,opencode:p/m")
    assert result.code == 2 and "custom" in result.err
    assert config("get", key).out == value + "\n"
