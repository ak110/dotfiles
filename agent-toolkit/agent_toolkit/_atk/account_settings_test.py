from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping

import pytest

from agent_toolkit._atk import config, config_resolution, config_settings, usage_limit_policy
from agent_toolkit._common import usage_settings
from agent_toolkit._testing.config_support import _main


def _table(**rows: Mapping[str, object]) -> str:
    return json.dumps(rows)


@pytest.mark.parametrize(
    "value",
    [
        "[]",
        "not-json",
        _table(**{"claude:abc": {"codex_fast_mode": "true"}}),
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
            "codex:def": {"codex_usage_limit_wait": "always", "codex_fast_mode": "auto"},
        }
    )
    config_settings.validate_mutable_setting("account_settings", value)
    assert config_settings.parse_account_settings(value)["codex:def"] == {
        "codex_usage_limit_wait": "always",
        "codex_fast_mode": "auto",
    }


def test_row_overrides_saved_value_but_not_environment_or_other_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    key = "claude_worker_quota_guard"
    config.save_mutable_settings({key: "false", "account_settings": _table(**{"claude:a": {key: "true"}})})
    assert config.resolve_mutable_setting(key) == "false"
    assert config.resolve_mutable_setting(key, account="claude:a") == "true"
    assert config.resolve_mutable_setting(key, account="claude:b") == "false"
    assert config.resolve_mutable_setting(key, account=None) == "false"
    monkeypatch.setenv(config_settings.config_env_name(key), "false")
    assert config.resolve_mutable_setting(key, account="claude:a") == "false"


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
                    "codex:codex-a": {"codex_usage_limit_wait": "always", "codex_fast_mode": "false"},
                }
            )
        }
    )
    assert config.resolve_for_current_account("claude_worker_quota_guard") == "false"
    assert config.resolve_for_current_account("codex_fast_mode") == "false"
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
    assert capsys.readouterr().out == "true\n"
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
    assert _main(tmp_path, "config", "set", "codex_worker_quota_margin_percent", "20") == 0
    assert config.codex_reserve_margin() == "20"
    assert _main(tmp_path, "config", "set", "codex_worker_quota_margin_percent", "100") == 2
    assert _main(tmp_path, "config", "set", "--account", "current", "codex_worker_quota_guard", "false") == 0
    assert config.codex_reserve_margin() is None
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {
        "codex:codex-a": {"codex_worker_quota_guard": "false"}
    }
    assert _main(tmp_path, "config", "set", "--account", "current", "codex_worker_quota_guard", "--clear") == 0
    assert config.codex_reserve_margin() == "20"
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
