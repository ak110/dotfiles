"""configの契約を検証する。"""

from __future__ import annotations

import datetime
import io
import json
import pathlib
import socket
import subprocess
import sys

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import claude_connection, codex_connection, config_settings, git_sync, usage_refresh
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


def test_shared_config_reaches_second_clone_and_local_value_wins(tmp_path, monkeypatch, capsys):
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
        other_host.setattr(config_module.platformdirs, "user_state_dir", lambda *_args, **_kw: str(tmp_path / "first-state"))
        assert _main(tmp_path, "config", "get", "review_model") == 0
        assert capsys.readouterr().out == model + "\n"
    assert _main(tmp_path, "config", "temporary", "clear") == 0
    capsys.readouterr()
    _write_config(tmp_path, {"review_model": "claude:sonnet/medium"})
    assert config_module.resolve_mutable_setting("review_model") == "claude:sonnet/medium"


@pytest.mark.parametrize(
    ("source", "automatic", "result"),
    [
        (None, None, None),
        ("current", True, "高速（今回確認）"),
        ("previous", True, "高速（直前の成功判定）"),
        ("unavailable", True, "確認不能"),
        ("current", False, "明示指定"),
        ("current", None, "出所の記録なし"),
    ],
)
def test_config_show_auto_fast_without_app_server(tmp_path, monkeypatch, capsys, source, automatic, result):
    def unexpected(*_args, **_kwargs):
        pytest.fail("設定参照でCodex app-serverを起動した")

    monkeypatch.setattr(config_module, "is_human_terminal", lambda _stream=None: True)
    monkeypatch.setattr(config_module.codex_models, "with_app_server", unexpected)
    monkeypatch.setattr(socket.socket, "connect", unexpected)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    if source is not None:
        decision = codex_fast_mode.FastTier("priority", "planType=business", source, automatic=automatic)
        metadata = codex_fast_mode.outgoing_metadata(None, decision, record_start=True)
        params = {}
        with codex_fast_mode.apply_outgoing_metadata(params, metadata):
            assert params["serviceTier"] == "priority"

    assert _main(tmp_path, "config", "show") == 0
    shown = capsys.readouterr()
    assert "codex_fast_mode auto\n" in shown.out
    expected = "起動時判定の記録なし"
    start = config_module.settings_snapshot(tmp_path)["codex_fast_start"]
    if result is not None:
        expected = f"最後の起動時判定 {result} — "
        assert isinstance(start, dict)
        value = f"{start['speed']}（{start['source']}）" if "speed" in start else start["source"]
        assert value == result
        assert datetime.datetime.fromisoformat(start["at"]).tzinfo is not None
    else:
        assert start is None
    assert f"Codex自動速度: {expected}" in shown.err
    assert _main(tmp_path, "config", "get", "codex_fast_mode") == 0
    assert capsys.readouterr().out == "auto\n"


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
    config_module.update_settings({"action": "set", "key": "codex_payg_provider", "value": "custom-payg"})
    assert codex_connection.managed()
    assert claude_connection.candidates("delegate", cli=True).require_first().kind == "inherit"
    assert codex_connection.provider_entries("delegate") == (("subscription", "openai"),)
    assert _saved(tmp_path) == {"codex_payg_provider": "custom-payg"}
    assert _main(tmp_path, "config", "engine-order", "claude-primary") == 0
    config_module.update_settings({"action": "set", "key": "serve_port", "value": "45401"})
    shared = json.loads((notes / "atk-config.json").read_text(encoding="utf-8"))
    assert shared["review_model"].startswith("claude:")
    assert "serve_port" not in shared and "codex_payg_provider" not in shared
    assert _saved(tmp_path) == {"codex_payg_provider": "custom-payg", "serve_port": "45401"}


class TestCodexFastMode:
    @pytest.mark.parametrize("value", ["auto", "true", "false"])
    def test_public_round_trip_and_engine_order_preservation(
        self, value: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit, match="0"):
            atk.main(["config", "get", "codex_fast_mode"], home=tmp_path)
        assert capsys.readouterr().out == "auto\n"
        with pytest.raises(SystemExit, match="0"):
            atk.main(["config", "set", "codex_fast_mode", value], home=tmp_path)
        assert not capsys.readouterr().err
        path = tmp_path / "config" / "config.json"
        assert json.loads(path.read_text(encoding="utf-8"))["codex_fast_mode"] == value
        with pytest.raises(SystemExit, match="0"):
            atk.main(["config", "engine-order", "codex-primary"], home=tmp_path)
        capsys.readouterr()
        with pytest.raises(SystemExit, match="0"):
            atk.main(["config", "get", "codex_fast_mode"], home=tmp_path)
        assert capsys.readouterr().out == f"{value}\n"
        with pytest.raises(SystemExit, match="0"):
            atk.main(["config", "show"], home=tmp_path)
        shown = capsys.readouterr()
        assert f"codex_fast_mode {value}\n" in shown.out
        assert not shown.err

    @pytest.mark.parametrize("value", ["TRUE", "False", "1", "0", "yes", "", "codex:gpt-6-sol/medium"])
    def test_rejects_other_values_without_writing(
        self, value: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = tmp_path / "config" / "config.json"
        path.parent.mkdir(parents=True)
        path.write_text('{"codex_fast_mode": "true"}\n', encoding="utf-8")
        original = path.read_bytes()
        with pytest.raises(SystemExit, match="2"):
            atk.main(["config", "set", "codex_fast_mode", value], home=tmp_path)
        assert "true, false" in capsys.readouterr().err
        assert path.read_bytes() == original

    def test_environment_overrides_saved_value_and_rejects_effective_mismatch(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_FAST_MODE", "true")
        with pytest.raises(SystemExit, match="2"):
            atk.main(["config", "set", "codex_fast_mode", "false"], home=tmp_path)
        output = capsys.readouterr()
        assert "AGENT_TOOLKIT_CONFIG_CODEX_FAST_MODE" in output.err
        assert "保存済み" in output.err
        assert "成功:" not in output.out
        with pytest.raises(SystemExit, match="0"):
            atk.main(["config", "get", "codex_fast_mode"], home=tmp_path)
        assert capsys.readouterr().out == "true\n"
        monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_CODEX_FAST_MODE")
        with pytest.raises(SystemExit, match="0"):
            atk.main(["config", "get", "codex_fast_mode"], home=tmp_path)
        assert capsys.readouterr().out == "false\n"


def test_cli_usage_recommends_only_manual_claude_reset_when_enabled(tmp_path, capsys, monkeypatch):
    now = 2000000000
    monkeypatch.setattr(usage_refresh.time, "time", lambda: now)
    usage_settings.record_metadata("claude", {"account": "cli-claude", "contract": "max"})
    usage_refresh.record_claude_report(
        {
            "rate_limits": {
                "limits": [{"kind": "weekly_scoped", "scope": {"model": "Opus"}, "percent": 95, "resets_at": now + 3600}]
            }
        },
        contract="max",
    )

    def save_right(*, account="cli-claude", scope="model:opus", ends=now + 1800):
        usage_settings.save_claude_reset_inventory(
            json.dumps(
                [
                    {
                        "id": "cli-right",
                        "engine": "claude",
                        "account": account,
                        "scope": scope,
                        "count": 1,
                        "from": datetime.datetime.fromtimestamp(now - 600, datetime.UTC).isoformat(),
                        "until": datetime.datetime.fromtimestamp(ends, datetime.UTC).isoformat(),
                    }
                ]
            )
        )

    def recommended() -> bool:
        assert _main(tmp_path, "config", "usage", "--json") == 0
        [right] = json.loads(capsys.readouterr().out)["claude_reset_advice"]
        return right["recommended"]

    save_right()
    for enabled in (False, True):
        assert _main(tmp_path, "config", "set", "claude_auto_reset", str(enabled).lower()) == 0
        capsys.readouterr()
        assert _main(tmp_path, "config", "usage") == 0
        report = capsys.readouterr().out
        assert "観測残量=5%" in report
        assert ("自動消費は未対応。https://claude.ai/settings/usage" in report) is enabled
        assert _main(tmp_path, "config", "usage", "--json") == 0
        [right] = json.loads(capsys.readouterr().out)["claude_reset_advice"]
        assert right["recommended"] is enabled
        assert "手動消費後" in right["action"]

    save_right(scope="model:sonnet")
    assert recommended() is False
    save_right(account="unrelated-claude")
    assert recommended() is False
    save_right(ends=now)
    assert recommended() is False


@pytest.mark.parametrize("key", ["claude_auto_reset"])
def test_reset_flag_reads_writes_without_reviving_old_authorization(tmp_path, capsys, monkeypatch, key):
    path = _write_config(tmp_path, {key: "true"})
    monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{key.upper()}", "true")
    assert _main(tmp_path, "config", "get", key) == 0
    assert capsys.readouterr().out == "false\n"
    assert _main(tmp_path, "config", "set", key, "true") == 0
    assert json.loads(path.read_text(encoding="utf-8"))[key] is True
    capsys.readouterr()
    assert _main(tmp_path, "config", "get", key) == 0
    assert capsys.readouterr().out == "true\n"
    assert _main(tmp_path, "config", "set", key, "false") == 0
    assert json.loads(path.read_text(encoding="utf-8"))[key] is False
    assert _main(tmp_path, "config", "set", key, "yes") == 2
    assert json.loads(path.read_text(encoding="utf-8"))[key] is False
    assert _main(tmp_path, "config", "get", "usage_reset_permissions") == 2
    assert _main(tmp_path, "config", "reissue-reset", "old") == 2


class TestConfigGet:
    def test_get_known_key(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert _main(tmp_path, "config", "get", "config_dir") == 0
        assert capsys.readouterr().out == f"{tmp_path / 'config'}\n"

    def test_get_state_dir_matches_public_helper(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert _main(tmp_path, "config", "get", "state_dir") == 0
        assert capsys.readouterr().out == f"{state_paths.state_dir()}\n"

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
            config_module.platformdirs,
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
        assert "execute_fix_model" not in captured.err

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
    def test_legacy_execute_fix_model_get_is_rejected(self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert _main(tmp_path, "config", "get", "execute_fix_model") == 2
        captured = capsys.readouterr()
        assert not captured.out
        assert "失敗: 未知の設定キーを指定した: execute_fix_model" in captured.err

    def test_write_model_candidate_warnings_identify_only_unknown_candidate(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        known = "agy:gemini-4-neon/medium"
        unknown = "agy:unknown-model/medium"
        monkeypatch.setitem(config_module._MODEL_CATALOGS, "agy", lambda: {"gemini-4-neon": ["medium"]})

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


@pytest.mark.parametrize("stage", ["execute", "review", "review_fast", "chores", "chores_fast", "orchestrate", "cli", "write"])
def test_show_keeps_unknown_values_without_repeating_set_warnings(tmp_path, monkeypatch, capsys, stage):
    key = f"{stage}_model"
    unknown = "codex:unknown-model/hgih"
    monkeypatch.setitem(config_module._MODEL_CATALOGS, "codex", lambda: {"other": ["high"]})
    monkeypatch.setitem(config_module._MODEL_CATALOGS, "agy", lambda: {"gemini-4-argon": ["medium"]})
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


def test_shared_identity_uses_remote_and_upstream_branch_without_exposing_credentials(tmp_path, monkeypatch):
    commands = {
        "symbolic-ref": "refs/heads/current",
        "for-each-ref": "upstream\0refs/heads/first",
        "remote": "https://fixture-credential@example.org/owner/notes.git",
    }
    monkeypatch.setattr(config_module.git_command, "optional_stdout", lambda args, _directory: commands[args[0]])
    path = tmp_path / "atk-config.json"
    monkeypatch.setattr(config_settings, "shared_settings_path", lambda **_kwargs: path)
    monkeypatch.setattr(git_sync, "has_remote", lambda _directory: True)

    def snapshot_identity():
        return config_module.settings_snapshot(tmp_path)["shared_identity"]

    identity = snapshot_identity()
    assert identity is not None and len(identity) == 64 and "fixture-credential" not in identity
    commands["remote"] = "git@example.org:owner/notes.git"
    assert snapshot_identity() == identity
    commands["for-each-ref"] = "upstream\0refs/heads/second"
    assert snapshot_identity() != identity
