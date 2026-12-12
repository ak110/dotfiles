from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping

import pytest

from agent_toolkit._atk import config, config_accounts, config_resolution, config_settings, usage_limit_policy
from agent_toolkit._common import usage_settings
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.config_support import _main


def _table(**rows: Mapping[str, object]) -> str:
    return json.dumps(rows)


@pytest.mark.parametrize(
    "value",
    [
        "[]",
        "not-json",
        _table(**{"claude:abc": {"codex_auto_reset": "true"}}),
        _table(**{"codex:abc": {"claude_worker_quota_guard": "false"}}),
        _table(**{"claude:abc": {"claude_code_mode": "false"}}),
        _table(**{"claude:abc": {"claude_worker_quota_guard": "maybe"}}),
        _table(**{"claude:abc": {"claude_worker_quota_margin_percent": "100"}}),
        _table(**{"claude:unknown": {"claude_worker_quota_guard": "false"}}),
        _table(**{"claude:unknown:1": {"claude_worker_quota_guard": "false"}}),
        _table(**{"claude:local-claude": {"claude_worker_quota_guard": "false"}}),
        _table(**{"claude:": {"claude_worker_quota_guard": "false"}}),
        _table(**{"agy:abc": {"claude_worker_quota_guard": "false"}}),
        _table(**{"claude:abc": {"claude_worker_quota_guard": False}}),
    ],
)
def test_account_settings_rejects_invalid_tables(value: str) -> None:
    with pytest.raises(ValueError):
        config_settings.validate_mutable_setting("account_settings", value)


def test_account_settings_accepts_rows_for_each_engine() -> None:
    value = _table(
        **{
            "claude:abc": {"claude_worker_quota_guard": "false", "claude_worker_quota_margin_percent": "20.5"},
            "codex:def": {"codex_usage_limit_wait": "always", "codex_auto_reset": "true"},
        }
    )
    config_settings.validate_mutable_setting("account_settings", value)
    assert config_settings.parse_account_settings(value)["codex:def"] == {
        "codex_usage_limit_wait": "always",
        "codex_auto_reset": "true",
    }


def _write_host_values(values: Mapping[str, str]) -> None:
    """廃止前の版が端末の保存値へ書いた値を、設定ファイルへ直接置く。  pyfltr: allow-comment"""
    path = config_settings.config_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config_settings.load_config_strict() | dict(values)), encoding="utf-8")


def test_row_is_the_only_saved_source_and_environment_still_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    key = "claude_worker_quota_guard"
    config.save_mutable_settings({"account_settings": _table(**{"claude:a": {key: "false"}})})
    _write_host_values({key: "false", "claude_worker_quota_margin_percent": "30"})
    assert config.resolve_mutable_setting(key, account="claude:a") == "false"
    assert config.resolve_mutable_setting(key, account="claude:b") == "true"
    assert config.resolve_mutable_setting(key, account=None) == "true"
    assert config.resolve_mutable_setting("claude_worker_quota_margin_percent", account="claude:a") == "10"
    monkeypatch.setenv(config_settings.config_env_name(key), "true")
    assert config.resolve_mutable_setting(key, account="claude:a") == "true"


@pytest.mark.parametrize("key", sorted(config_settings.ACCOUNT_SETTING_ENGINE))
def test_account_keys_cannot_be_saved_as_host_values(key: str, tmp_path: pathlib.Path, capsys) -> None:
    value = config_settings.mutable_setting_default(key)
    with pytest.raises(ValueError, match="アカウントごとの設定"):
        config.save_mutable_settings({key: value})
    assert _main(tmp_path, "config", "set", key, value) == 2
    assert "--account current" in capsys.readouterr().err
    assert key not in config_settings.load_config()


def test_host_values_move_to_the_observed_account_row_once() -> None:
    _write_host_values({"claude_worker_quota_guard": "false", "claude_worker_quota_margin_percent": "25"})
    _write_host_values({"codex_fast_mode": "true", "codex_auto_reset": "true"})
    config.save_mutable_settings({"account_settings": _table(**{"claude:key-a": {"claude_worker_quota_margin_percent": "5"}})})
    assert config_accounts.migrate_host_account_settings() == []
    usage_settings.record_metadata("claude", {"account": "host-a", "contract": "max", "account_key": "key-a"})
    assert config_accounts.migrate_host_account_settings() == ["claude_worker_quota_guard=false → claude:key-a"]
    assert config_settings.parse_account_settings(config.resolve_mutable_setting("account_settings")) == {
        "claude:key-a": {"claude_worker_quota_guard": "false", "claude_worker_quota_margin_percent": "5"}
    }
    assert config_resolution.legacy_account_settings() == {"codex_auto_reset": "true"}
    assert config.resolve_for_current_account("claude_worker_quota_guard") == "false"
    assert config_accounts.migrate_host_account_settings() == []
    config_accounts.update_account_setting("claude:key-a", "claude_worker_quota_guard", None)
    assert config_accounts.migrate_host_account_settings() == []
    assert config.resolve_for_current_account("claude_worker_quota_guard") == "true"


def test_temporary_setting_overrides_row(monkeypatch: pytest.MonkeyPatch) -> None:
    key = "codex_usage_limit_wait"
    config.save_mutable_settings({"account_settings": _table(**{"codex:a": {key: "always"}})})
    assert config.resolve_mutable_setting(key, account="codex:a") == "always"
    assert config.resolve_mutable_setting(key, account="codex:a", temporary={key: "never"}) == "never"


def test_unknown_account_does_not_read_the_table() -> None:
    key = "claude_worker_quota_guard"
    usage_settings.record_metadata("claude", {"account": "local-claude", "contract": "max"})
    assert config_resolution.current_account("claude") is None
    assert config.resolve_for_current_account(key) == "true"


def test_current_account_uses_the_observed_identifier_and_drives_readers() -> None:
    usage_settings.record_metadata("claude", {"account": "host-a", "contract": "max", "account_key": "key-a"})
    usage_settings.record_metadata("codex", {"account": "codex-a", "contract": "pro"})
    assert config_resolution.current_account("claude") == "claude:key-a"
    assert config_resolution.current_account("codex") == "codex:codex-a"
    config.save_mutable_settings(
        {
            "account_settings": _table(
                **{
                    "claude:key-a": {"claude_worker_quota_guard": "false"},
                    "codex:codex-a": {"codex_usage_limit_wait": "always", "codex_auto_reset": "true"},
                }
            )
        }
    )
    assert config.resolve_for_current_account("claude_worker_quota_guard") == "false"
    assert config.resolve_for_current_account("codex_auto_reset") == "true"
    assert usage_limit_policy.should_wait("codex", "weekly") is True
    assert usage_limit_policy.should_wait("claude", "weekly") is False


def test_cli_reads_and_writes_account_rows_and_clears_them(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    usage_settings.record_metadata("claude", {"account": "host-a", "contract": "max", "account_key": "key-a"})
    key = "claude_worker_quota_guard"
    assert _main(tmp_path, "config", "set", "--account", "current", key, "false") == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "get", "--account", "current", key) == 0
    assert capsys.readouterr().out == "false\n"
    assert _main(tmp_path, "config", "get", key) == 0
    assert capsys.readouterr().out == "false\n"
    assert _main(tmp_path, "config", "get", "account_settings") == 0
    assert json.loads(capsys.readouterr().out) == {"claude:key-a": {key: "false"}}
    assert _main(tmp_path, "config", "set", "--account", "current", key, "--clear") == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "get", "--account", "current", key) == 0
    assert capsys.readouterr().out == "true\n"
    assert _main(tmp_path, "config", "get", "account_settings") == 0
    assert json.loads(capsys.readouterr().out) == {}


def test_codex_reserve_settings_follow_cli_and_account_rows(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    usage_settings.record_metadata("codex", {"account": "codex-a", "contract": "pro"})
    assert config.codex_reserve_margin() == ""
    assert _main(tmp_path, "config", "set", "codex_worker_quota_margin_percent", "20") == 2
    assert config.codex_reserve_margin() == ""
    assert _main(tmp_path, "config", "set", "--account", "current", "codex_worker_quota_margin_percent", "20") == 0
    assert config.codex_reserve_margin() == "20"
    assert _main(tmp_path, "config", "set", "--account", "current", "codex_worker_quota_margin_percent", "100") == 2
    assert _main(tmp_path, "config", "set", "--account", "current", "codex_worker_quota_guard", "false") == 0
    assert config.codex_reserve_margin() is None
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {
        "codex:codex-a": {"codex_worker_quota_margin_percent": "20", "codex_worker_quota_guard": "false"}
    }
    assert _main(tmp_path, "config", "set", "--account", "current", "codex_worker_quota_guard", "--clear") == 0
    assert config.codex_reserve_margin() == "20"
    assert _main(tmp_path, "config", "set", "codex_auto_reset", "true") == 2
    assert "--account current" in capsys.readouterr().err
    assert _main(tmp_path, "config", "set", "--account", "current", "codex_auto_reset", "true") == 0
    assert config.codex_auto_reset_enabled() and config.codex_reserve_margin() is None
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {
        "codex:codex-a": {"codex_worker_quota_margin_percent": "20", "codex_auto_reset": "true"}
    }
    capsys.readouterr()


@pytest.mark.parametrize(
    "argv",
    [
        ("set", "--account", "current", "claude_code_mode", "false"),
        ("set", "--account", "codex:a", "claude_worker_quota_guard", "false"),
        ("set", "--account", "claude:a", "claude_worker_quota_guard"),
        ("set", "--account", "claude:a", "claude_worker_quota_guard", "false", "--clear"),
        ("set", "--account", "claude:a", "claude_worker_quota_guard", "maybe"),
        ("set", "--account", "claude:unknown", "claude_worker_quota_guard", "false"),
        ("set", "--account", "current", "codex_fast_mode", "true"),
        ("set", "claude_worker_quota_guard", "--clear"),
        ("get", "--account", "current", "claude_code_mode"),
    ],
)
def test_cli_rejects_invalid_account_requests(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], argv) -> None:
    assert _main(tmp_path, "config", *argv) == 2
    capsys.readouterr()
    assert config.resolve_mutable_setting("account_settings") == "{}"


def test_shared_values_move_to_every_known_row_and_leave_the_shared_file(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    table = _table(**{"codex:other": {"codex_usage_limit_wait": "never"}})
    notes = git_repository.init_repository(
        tmp_path / "notes",
        initial_branch="main",
        origin=str(remote),
        files={
            "atk-config.json": json.dumps(
                {"codex_auto_reset": "true", "codex_usage_limit_wait": "always", "account_settings": table}
            )
            + "\n"
        },
        commit_message="initialize",
    )
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    usage_settings.record_metadata("codex", {"account": "codex-a", "contract": "pro"})
    moved = config_accounts.migrate_host_account_settings()
    assert sorted(moved) == [
        "codex_auto_reset=true → codex:codex-a",
        "codex_auto_reset=true → codex:other",
        "codex_usage_limit_wait=always → codex:codex-a",
    ]
    shared = json.loads(git_repository.git_output(remote, "show", "main:atk-config.json"))
    assert set(shared) == {"account_settings"}
    assert json.loads(shared["account_settings"]) == {
        "codex:codex-a": {"codex_auto_reset": "true", "codex_usage_limit_wait": "always"},
        "codex:other": {"codex_auto_reset": "true", "codex_usage_limit_wait": "never"},
    }
    assert config.resolve_for_current_account("codex_auto_reset") == "true"


def test_shared_rows_written_by_a_newer_version_stay_readable_and_are_kept(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新しい版が共有設定の行へ足したキーとengineの行を、古い版は読み飛ばし、書き戻しても消さない。  pyfltr: allow-comment"""
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    table = _table(
        **{
            "codex:a": {"codex_usage_limit_wait": "always", "codex_future_guard": "true"},
            "future:x": {"future_setting": "1"},
        }
    )
    notes = git_repository.init_repository(
        tmp_path / "notes",
        initial_branch="main",
        origin=str(remote),
        files={"atk-config.json": json.dumps({"orchestrate_model": "claude:opus", "account_settings": table}) + "\n"},
        commit_message="initialize",
    )
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    assert config.resolve_mutable_setting("orchestrate_model") == "claude:opus"
    assert config.resolve_mutable_setting("codex_usage_limit_wait", account="codex:a") == "always"
    config_accounts.update_account_setting("codex:a", "codex_auto_reset", "true")
    shared = json.loads(git_repository.git_output(remote, "show", "main:atk-config.json"))
    assert json.loads(shared["account_settings"]) == {
        "codex:a": {"codex_usage_limit_wait": "always", "codex_future_guard": "true", "codex_auto_reset": "true"},
        "future:x": {"future_setting": "1"},
    }
    with pytest.raises(ValueError, match="置けないキー"):
        config_settings.validate_mutable_setting("account_settings", table)


def test_row_update_and_migration_without_shared_storage_keep_the_terminal_table(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git管理でないprivate-notesに表があっても、端末へ書く更新と移行は端末の表から作る。  pyfltr: allow-comment"""
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "atk-config.json").write_text(
        json.dumps({"account_settings": _table(**{"codex:b": {"codex_auto_reset": "false"}})}), encoding="utf-8"
    )
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    terminal = {"codex:codex-a": {"codex_future_guard": "true"}, "future:x": {"future_setting": "1"}}
    _write_host_values({"account_settings": _table(**terminal), "codex_usage_limit_wait": "always"})
    config_accounts.update_account_setting("codex:codex-a", "codex_auto_reset", "true")
    usage_settings.record_metadata("codex", {"account": "codex-a", "contract": "pro"})
    assert config_accounts.migrate_host_account_settings() == ["codex_usage_limit_wait=always → codex:codex-a"]
    saved = config_settings.load_config_strict()
    assert "codex_usage_limit_wait" not in saved
    assert json.loads(saved["account_settings"]) == {
        "codex:codex-a": {"codex_future_guard": "true", "codex_auto_reset": "true", "codex_usage_limit_wait": "always"},
        "future:x": {"future_setting": "1"},
    }
