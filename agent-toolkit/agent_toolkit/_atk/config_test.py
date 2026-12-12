"""configの契約を検証する。"""

from __future__ import annotations

import datetime
import io
import json
import pathlib
import socket
import subprocess
import sys

import platformdirs
import pytest

from agent_toolkit._atk import (
    claude_connection,
    codex_connection,
    config_resolution,
    config_screen,
    config_settings,
    config_stage_models,
    config_usage,
)
from agent_toolkit._atk import config as config_module
from agent_toolkit._common import codex_fast_mode, state_paths, usage_settings
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.config_support import (
    _config_file,
    _isolate_platformdirs,
    _isolate_serve_environment_fixture,
    _main,
    _saved,
    _write_config,
)

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]


def test_shared_config_reaches_second_clone_and_local_duplicate_moves_to_shared(tmp_path, monkeypatch, capsys):
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    first = tmp_path / "first"
    second = tmp_path / "second"
    subprocess.run(["git", "clone", str(remote), str(first)], cwd=tmp_path, check=True)
    for key, value in (("user.name", "Config Test"), ("user.email", "config@example.invalid")):
        subprocess.run(["git", "config", key, value], cwd=first, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-m", "initialize"], cwd=first, check=True)
    subprocess.run(["git", "push", "-u", "origin", "HEAD"], cwd=first, check=True)
    subprocess.run(["git", "clone", str(remote), str(second)], cwd=tmp_path, check=True)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(first))
    model = "codex:sol/medium"
    assert _main(tmp_path, "config", "set", "review_model", model) == 0
    subprocess.run(["git", "pull", "--ff-only"], cwd=second, check=True)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(second))
    capsys.readouterr()
    assert _main(tmp_path, "config", "get", "review_model") == 0
    assert capsys.readouterr().out == model + "\n"
    override = "claude:sonnet/medium"
    assert _main(tmp_path, "config", "temporary", "set", "review_model", override) == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "get", "review_model") == 0
    assert capsys.readouterr().out == override + "\n"
    with monkeypatch.context() as other_host:
        other_host.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(first))
        other_host.setattr(platformdirs, "user_state_dir", lambda *_args, **_kw: str(tmp_path / "first-state"))
        assert _main(tmp_path, "config", "get", "review_model") == 0
        assert capsys.readouterr().out == model + "\n"
    assert _main(tmp_path, "config", "temporary", "clear") == 0
    capsys.readouterr()
    _write_config(tmp_path, {"review_model": "claude:sonnet/medium"})
    assert config_module.resolve_mutable_setting("review_model") == model
    assert _main(tmp_path, "config", "get", "review_model") == 0
    captured = capsys.readouterr()
    assert captured.out == model + "\n"
    assert "review_model: この端末の値 claude:sonnet/medium を使わず" in captured.err
    assert "review_model" not in config_settings.load_config_strict()


@pytest.mark.parametrize(
    ("source", "automatic", "result"),
    [
        (None, None, None),
        ("current", True, "高速・同額期間（今回確認）"),
        ("previous", True, "高速・同額期間（直前の成功判定）"),
        ("unavailable", True, "確認不能"),
        ("allocation", False, "高速（期間配分の判断）"),
        ("current", False, "廃止した設定の明示指定"),
        ("current", None, "出所の記録なし"),
    ],
)
def test_config_show_auto_fast_without_app_server(tmp_path, monkeypatch, capsys, source, automatic, result):
    def unexpected(*_args, **_kwargs):
        pytest.fail("設定参照でCodex app-serverを起動した")

    monkeypatch.setattr(config_module, "is_human_terminal", lambda _stream=None: True)
    monkeypatch.setattr(config_module.codex_models, "with_app_server", unexpected)
    monkeypatch.setattr(socket.socket, "connect", unexpected)
    if source is not None:
        decision = codex_fast_mode.FastTier("priority", "planType=business", source, automatic=automatic)
        metadata = codex_fast_mode.outgoing_metadata(None, decision, record_start=True)
        params = {}
        with codex_fast_mode.apply_outgoing_metadata(params, metadata):
            assert params["serviceTier"] == "priority"

    assert _main(tmp_path, "config", "show") == 0
    shown = capsys.readouterr()
    assert not [line for line in shown.out.splitlines() if line.startswith("codex_fast_mode")]
    expected = "起動時判定の記録なし"
    start = config_usage.fast_start_snapshot()
    if result is not None:
        expected = f"最後の起動時判定 {result} — "
        assert isinstance(start, dict)
        value = f"{start['speed']}（{start['source']}）" if "speed" in start else start["source"]
        assert value == result
        assert datetime.datetime.fromisoformat(start["at"]).tzinfo is not None
    else:
        assert start is None
    assert f"Codexの速度: {expected}" in shown.err


def test_show_line_can_be_copied_to_set(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    value = "claude:opus/high,codex:sol/medium"
    assert _main(tmp_path, "config", "set", "write_model", value) == 0
    capsys.readouterr()
    for argv in (("config", "show"), ("config",)):
        assert _main(tmp_path, *argv) == 0
        lines = capsys.readouterr().out.splitlines()
        assert all(" " in line and not line.partition(" ")[0].endswith(":") for line in lines)
        key, copied = next(line for line in lines if line.startswith("write_model ")).split(" ", 1)
        assert _main(tmp_path, "config", "set", key, copied) == 0
        capsys.readouterr()
        assert _main(tmp_path, "config", "get", key) == 0
        assert capsys.readouterr().out.rstrip("\n") == value


def test_shared_settings_and_engine_order_without_local_copy(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "notes"))
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(
        tmp_path / "notes", initial_branch="main", origin=str(remote), files={".gitkeep": ""}
    )
    git_repository.commit_all(notes, "initialize")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_args, **_kwargs: True)
    assert not claude_connection.managed()
    assert not codex_connection.managed()
    config_screen.update_settings({"action": "set", "key": "codex_payg_provider", "value": "custom-payg"})
    assert codex_connection.managed()
    assert claude_connection.candidates("delegate", cli=True).require_first().kind == "inherit"
    assert codex_connection.provider_entries("delegate") == (("subscription", "openai"),)
    assert _saved(tmp_path) == {"codex_payg_provider": "custom-payg"}
    assert _main(tmp_path, "config", "engine-order", "claude-primary") == 0
    config_screen.update_settings({"action": "set", "key": "serve_port", "value": "45401"})
    shared = json.loads((notes / "atk-config.json").read_text(encoding="utf-8"))
    assert shared["review_model"].startswith("claude:")
    assert "serve_port" not in shared and "codex_payg_provider" not in shared
    assert _saved(tmp_path) == {"codex_payg_provider": "custom-payg", "serve_port": "45401"}


@pytest.mark.parametrize("value", ["auto", "true", "false"])
def test_retired_codex_fast_mode_is_ignored_in_every_store_and_cannot_be_set(
    value: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    usage_settings.record_metadata("codex", {"account": "codex-a", "contract": "business"})
    table = json.dumps({"codex:codex-a": {"codex_fast_mode": value, "codex_auto_reset": "true"}})
    path = _write_config(tmp_path, {"codex_fast_mode": value, "account_settings": table})
    original = path.read_bytes()
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_FAST_MODE", value)
    assert _main(tmp_path, "config", "get", "codex_fast_mode") == 2
    assert _main(tmp_path, "config", "set", "--account", "current", "codex_fast_mode", value) == 2
    assert _main(tmp_path, "config", "temporary", "set", "codex_fast_mode", value) == 2
    capsys.readouterr()
    assert _main(tmp_path, "config", "show") == 0
    assert not [line for line in capsys.readouterr().out.splitlines() if line.startswith("codex_fast_mode")]
    assert _main(tmp_path, "config", "get", "--account", "current", "codex_auto_reset") == 0
    assert capsys.readouterr().out == "true\n"
    assert path.read_bytes() == original
    assert "codex_fast_mode" not in config_settings.MUTABLE_KEY_DEFAULTS
    assert all("codex_fast_mode" not in keys for keys in config_settings.ACCOUNT_SETTING_KEYS.values())
    view = config_usage.account_settings_view({"claude": {}, "codex": {"account": "codex-a", "contract": "business"}})
    assert [item["key"] for item in view["codex"]] == list(config_settings.ACCOUNT_SETTING_KEYS["codex"])


_RETIRED_LIMIT_KEYS = {
    "claude_worker_quota_guard": "false",
    "claude_worker_quota_margin_percent": "50",
    "claude_usage_limit_wait": "always",
    "codex_worker_quota_guard": "true",
    "codex_worker_quota_margin_percent": "30",
    "codex_usage_limit_wait": "never",
}


@pytest.mark.parametrize(("key", "value"), sorted(_RETIRED_LIMIT_KEYS.items()))
def test_retired_limit_keys_are_ignored_in_every_store_and_cannot_be_set(
    key: str, value: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    usage_settings.record_metadata("claude", {"account": "host-a", "contract": "max", "account_key": "key-a"})
    usage_settings.record_metadata("codex", {"account": "codex-a", "contract": "pro"})
    engine = key.split("_", 1)[0]
    row = "claude:key-a" if engine == "claude" else "codex:codex-a"
    table = json.dumps({row: {key: value}})
    path = _write_config(tmp_path, {key: value, "account_settings": table})
    original = path.read_bytes()
    monkeypatch.setenv(config_settings.config_env_name(key), value)
    assert _main(tmp_path, "config", "get", key) == 2
    assert _main(tmp_path, "config", "set", key, value) == 2
    assert _main(tmp_path, "config", "set", "--account", "current", key, value) == 2
    assert _main(tmp_path, "config", "temporary", "set", key, value) == 2
    capsys.readouterr()
    assert _main(tmp_path, "config", "show") == 0
    assert not [line for line in capsys.readouterr().out.splitlines() if line.startswith(key)]
    assert path.read_bytes() == original
    assert key not in config_settings.MUTABLE_KEY_DEFAULTS
    assert all(key not in keys for keys in config_settings.ACCOUNT_SETTING_KEYS.values())
    assert config_module.limit_policy(engine) == config_resolution.INITIAL_LIMIT_POLICIES[engine]
    assert config_module.claude_reserve_threshold() == 90.0
    assert config_module.codex_reserve_margin() is None


def test_retired_claude_auto_reset_is_ignored_and_cannot_be_set(tmp_path, capsys):
    path = _write_config(tmp_path, {"claude_auto_reset": "true"})
    assert _main(tmp_path, "config", "get", "claude_auto_reset") == 2
    assert _main(tmp_path, "config", "set", "claude_auto_reset", "true") == 2
    capsys.readouterr()
    assert json.loads(path.read_text(encoding="utf-8")) == {"claude_auto_reset": "true"}
    assert _main(tmp_path, "config", "usage") == 0
    out = capsys.readouterr().out
    assert "手動リセット" not in out
    assert "Claude リセット権" not in out


class TestConfigGet:
    @pytest.mark.parametrize("key", ["config_dir", "state_dir"])
    def test_get_known_key(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], key: str) -> None:
        expected = tmp_path / "config" if key == "config_dir" else state_paths.state_dir()
        assert _main(tmp_path, "config", "get", key) == 0
        assert capsys.readouterr().out == f"{expected}\n"

    def test_get_state_dir_rejects_relative_xdg_state_home(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """相対XDG_STATE_HOMEはHOME配下へ退避し、状態読取側と同じ絶対パスを返す。"""
        monkeypatch.setenv("XDG_STATE_HOME", "relative-state")
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setattr(
            platformdirs,
            "user_state_dir",
            lambda _name, **_kwargs: "relative-state/agent-toolkit",
        )

        assert _main(tmp_path, "config", "get", "state_dir") == 0
        expected = tmp_path / "home" / ".local" / "state" / "agent-toolkit"
        assert capsys.readouterr().out == f"{expected}\n"

    def test_get_unknown_key_exits_2(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert _main(tmp_path, "config", "get", "no-such-key") == 2
        captured = capsys.readouterr()
        assert not captured.out
        assert "execute_model" in captured.err

    def test_get_known_and_unknown_keys_is_atomic(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert _main(tmp_path, "config", "get", "config_dir", "no-such-key", "data_dir") == 2
        captured = capsys.readouterr()
        assert not captured.out
        assert "review_model" in captured.err

    def test_immutable_environment_name_does_not_override_private_notes(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _main(tmp_path, "config", "get", "private_notes") == 0
        normal = capsys.readouterr()
        assert "AGENT_TOOLKIT_CONFIG_PRIVATE_NOTES" not in normal.err

        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_PRIVATE_NOTES", "/unexpected")

        assert _main(tmp_path, "config", "get", "private_notes") == 0
        wrong = capsys.readouterr()
        assert wrong.out == normal.out
        assert wrong.err.count("AGENT_TOOLKIT_CONFIG_PRIVATE_NOTES") == 1
        assert "AGENT_TOOLKIT_PRIVATE_NOTES" in wrong.err
        assert "/unexpected" not in wrong.err

        monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_PRIVATE_NOTES")
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "other-notes"))
        assert _main(tmp_path, "config", "get", "private_notes") == 0
        correct = capsys.readouterr()
        assert correct.out.strip() == str(tmp_path / "other-notes")
        assert "AGENT_TOOLKIT_CONFIG_PRIVATE_NOTES" not in correct.err


class TestConfigSet:
    def test_write_model_candidate_warnings_identify_only_unknown_candidate(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        known = "agy:gemini-4-neon/medium"
        unknown = "agy:unknown-model/medium"
        monkeypatch.setitem(config_stage_models.MODEL_CATALOGS, "agy", lambda: {"gemini-4-neon": ["medium"]})

        assert _main(tmp_path, "config", "set", "write_model", f"{known},{unknown}") == 0
        captured = capsys.readouterr()
        assert f"候補`{unknown}`" in captured.err
        assert f"候補`{known}`" not in captured.err

    @pytest.mark.parametrize("value", ["gpt-5.6-sol", "other:model", "codex:", "claude:model/", "codex:a/b, claude:b"])
    def test_set_invalid_write_model_exits_2(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], value: str
    ) -> None:
        assert _main(tmp_path, "config", "set", "write_model", value) == 2
        assert "<claude|codex|agy>:<model>[/<effort>]" in capsys.readouterr().err

    @pytest.mark.parametrize("key", ["merge_model", "codex_model", "config_dir"])
    def test_set_unknown_or_immutable_key_exits_2(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], key: str
    ) -> None:
        assert _main(tmp_path, "config", "set", key, "codex:gpt-5.6-sol/medium") == 2
        assert f"失敗: 変更できない設定キーを指定した: {key}" in capsys.readouterr().err


@pytest.mark.parametrize("stage", ["execute", "review", "review_fast", "chores", "chores_fast", "orchestrate", "write"])
def test_show_keeps_unknown_values_without_repeating_set_warnings(tmp_path, monkeypatch, capsys, stage):
    key = f"{stage}_model"
    unknown = "codex:unknown-model/hgih"
    monkeypatch.setitem(config_stage_models.MODEL_CATALOGS, "codex", lambda: {"other": ["high"]})
    monkeypatch.setitem(config_stage_models.MODEL_CATALOGS, "agy", lambda: {"gemini-4-argon": ["medium"]})
    assert _main(tmp_path, "config", "set", key, unknown) == 0
    diagnostic = capsys.readouterr().err
    assert "モデル名`unknown-model`" in diagnostic and "effort`hgih`" in diagnostic
    saved = _config_file(tmp_path).read_bytes()
    for arguments in [("show",), (), ("get", key)]:
        assert _main(tmp_path, "config", *arguments) == 0
        shown = capsys.readouterr()
        assert unknown in shown.out
        assert not shown.err
        assert _config_file(tmp_path).read_bytes() == saved
    known = "agy:gemini-4-argon/medium"
    assert _main(tmp_path, "config", "set", key, known) == 0
    assert not capsys.readouterr().err
    assert _main(tmp_path, "config", "show") == 0
    shown = capsys.readouterr()
    assert f"{key} {known}\n" in shown.out
    assert not shown.err
    monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{key.upper()}", "claude:unknown-model/low")
    assert _main(tmp_path, "config", "show") == 0
    shown = capsys.readouterr()
    assert f"{key} claude:unknown-model/low\n" in shown.out
    assert not shown.err
    assert _saved(tmp_path)[key] == known


@pytest.mark.parametrize("action", ["set", "array-add", "array-remove"])
@pytest.mark.parametrize("key", [[], {}])
def test_update_rejects_nonstrings_as_keys(tmp_path, capsys, monkeypatch, action, key):
    payload = json.dumps({"action": action, "key": key, "value": "true"}).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))
    assert _main(tmp_path, "config", "update") == 2
    assert "keyは文字列で指定してください" in capsys.readouterr().err
    assert not _config_file(tmp_path).exists()


@pytest.mark.parametrize(("action", "value"), [("set", "1.5x"), ("set", "2x"), ("clear", None)])
def test_screen_update_succeeds_when_saved_but_overridden(tmp_path, capsys, monkeypatch, action, value):
    _write_config(tmp_path, {"agents_concurrency": "2.5x"})
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY", "3x")
    payload = json.dumps({"action": action, "key": "agents_concurrency", "value": value}).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))
    assert _main(tmp_path, "config", "update") == 0
    captured = capsys.readouterr()
    assert "設定操作を適用した" in captured.out
    assert "実効値は別の設定を優先している: AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY" in captured.out
    assert _saved(tmp_path).get("agents_concurrency") == ("2x" if value == "2x" else None)


def test_shared_identity_uses_remote_and_upstream_branch_without_exposing_credentials(tmp_path, monkeypatch):
    commands = {
        "symbolic-ref": "refs/heads/current",
        "for-each-ref": "upstream\0refs/heads/first",
        "remote": "https://fixture-credential@example.org/owner/notes.git",
    }
    monkeypatch.setattr(config_screen.git_command, "optional_stdout", lambda args, _directory: commands[args[0]])
    path = tmp_path / "atk-config.json"
    monkeypatch.setattr(config_settings, "shared_settings_path", lambda **_kwargs: path)
    (tmp_path / ".git").mkdir()

    def snapshot_identity():
        return config_screen.settings_snapshot(tmp_path)["shared_identity"]

    identity = snapshot_identity()
    assert identity is not None and len(identity) == 64 and "fixture-credential" not in identity
    commands["remote"] = "git@example.org:owner/notes.git"
    assert snapshot_identity() == identity
    commands["for-each-ref"] = "upstream\0refs/heads/second"
    assert snapshot_identity() != identity


def test_default_value_follows_later_default_change_after_override_and_clear(tmp_path, monkeypatch, capsys):
    """euryaleの事例（上書き、既定値の選択、既定値の変更）を再現し、既定値の変更に従うことを確かめる。  pyfltr: allow-comment"""
    default = config_settings.MUTABLE_KEY_DEFAULTS["agents_concurrency"]
    assert _main(tmp_path, "config", "set", "agents_concurrency", "2.5x") == 0
    assert _saved(tmp_path)["agents_concurrency"] == "2.5x"
    assert _main(tmp_path, "config", "set", "agents_concurrency", default) == 0
    assert "既定値と同じため保存値を外した" in capsys.readouterr().out
    assert "agents_concurrency" not in _saved(tmp_path)
    assert _main(tmp_path, "config", "set", "agents_concurrency", "2.5x") == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "set", "agents_concurrency", "--clear") == 0
    assert f"保存値を外した: agents_concurrency（既定値: {default}）" in capsys.readouterr().out
    assert "agents_concurrency" not in _saved(tmp_path)
    assert _main(tmp_path, "config", "set", "agents_concurrency", "--clear") == 0
    assert "保存値は無い: agents_concurrency" in capsys.readouterr().out
    monkeypatch.setitem(config_settings.MUTABLE_KEY_DEFAULTS, "agents_concurrency", "1x")
    assert config_module.resolve_mutable_setting("agents_concurrency") == "1x"


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("agents_concurrency", "2x", "--clear"), "`--clear`では値を指定しない"),
        (("repositories", "--clear"), "表を持つ設定"),
        (("account_settings", "--clear"), "表を持つ設定"),
        (("claude_subscription_permitted", "--clear"), "アカウントごとの設定"),
        (("unknown_key", "--clear"), "変更できない設定キー"),
    ],
)
def test_clear_rejects_values_and_keys_without_a_default_to_follow(tmp_path, capsys, argv, message):
    _write_config(tmp_path, {"repositories": "{}"})
    assert _main(tmp_path, "config", "set", *argv) == 2
    assert message in capsys.readouterr().err
    assert _saved(tmp_path) == {"repositories": "{}"}


def test_screen_clear_and_default_save_remove_the_key_and_report_pinned(tmp_path):
    _write_config(tmp_path, {"serve_port": "45401", "other": "kept"})
    assert config_screen.settings_snapshot(tmp_path)["settings"]["serve_port"]["pinned"] is True
    config_screen.update_settings({"action": "clear", "key": "serve_port"})
    assert _saved(tmp_path) == {"other": "kept"}
    item = config_screen.settings_snapshot(tmp_path)["settings"]["serve_port"]
    assert (item["pinned"], item["source"]) == (False, "省略時の値")
    config_screen.update_settings({"action": "set", "key": "serve_host", "value": "0.0.0.0"})
    config_screen.update_settings({"action": "set", "key": "serve_host", "value": "127.0.0.1"})
    assert _saved(tmp_path) == {"other": "kept"}
    snapshot = config_screen.settings_snapshot(tmp_path)["settings"]
    assert "pinned" not in snapshot["claude_subscription_permitted"]
    assert "pinned" not in snapshot["repositories"]


def test_screen_clear_reports_an_override_that_keeps_the_effective_value(tmp_path, monkeypatch):
    _write_config(tmp_path, {"agents_concurrency": "2x"})
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY", "3x")
    with pytest.raises(ValueError, match="AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY"):
        config_screen.update_settings({"action": "clear", "key": "agents_concurrency"})
    assert "agents_concurrency" not in _saved(tmp_path)


@pytest.mark.parametrize(
    ("key", "variant"),
    [
        ("agents_concurrency", "1.50x"),
        ("serve_port", "0" + config_settings.MUTABLE_KEY_DEFAULTS["serve_port"]),
        ("remote_hosts", "[ ]"),
        ("progress_report_minutes", "00"),
        ("write_model", "agy:gemini-4-neon"),
    ],
)
def test_other_notation_of_the_default_is_not_pinned(tmp_path, key, variant):
    default = config_settings.MUTABLE_KEY_DEFAULTS[key]
    assert variant != default
    _write_config(tmp_path, {})
    assert _main(tmp_path, "config", "set", key, variant) == 0
    assert key not in _saved(tmp_path)
    config_screen.update_settings({"action": "set", "key": key, "value": variant})
    assert key not in _saved(tmp_path)


def test_absolute_concurrency_equal_to_the_default_factor_stays_pinned(tmp_path):
    assert _main(tmp_path, "config", "set", "agents_concurrency", "6") == 0
    assert _saved(tmp_path)["agents_concurrency"] == "6"


@pytest.mark.parametrize("operation", ["set", "clear"])
@pytest.mark.parametrize(
    ("key", "override", "pinned", "kind"),
    [
        ("agents_concurrency", "1.5x", "2x", "env"),
        ("agents_concurrency", "3x", "2x", "env"),
        ("claude_code_mode", "true", "false", "temporary"),
        ("claude_code_mode", "false", "false", "temporary"),
        ("agents_concurrency", None, "2x", None),
    ],
)
def test_restoring_the_default_reports_only_the_saved_value_and_an_active_override(
    tmp_path, monkeypatch, capsys, operation, key, override, pinned, kind
):
    _write_config(tmp_path, {key: pinned})
    if kind == "env":
        monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{key.upper()}", override)
    elif kind == "temporary":
        config_usage.update_temporary(key, override, None)
    default = config_settings.MUTABLE_KEY_DEFAULTS[key]
    argv = (key, "--clear") if operation == "clear" else (key, default)
    code = _main(tmp_path, "config", "set", *argv)
    captured = capsys.readouterr()
    assert key not in _saved(tmp_path)
    assert "既定値に従う" not in captured.out + captured.err
    source = f"AGENT_TOOLKIT_CONFIG_{key.upper()}" if kind == "env" else "一時指定"
    if override is None:
        assert code == 0 and source not in captured.out
    elif override == default:
        assert code == 0
        assert f"実効値は{source}が優先しており、解除するまで既定値の変更に従わない" in captured.out
    else:
        assert code == 2
        assert f"実効値は別の設定を優先している: {source}" in captured.err
