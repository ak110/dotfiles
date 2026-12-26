from __future__ import annotations

import datetime
import json
import pathlib
import socket
import subprocess

import platformdirs
import pytest

from agent_toolkit._atk import (
    claude_connection,
    codex_connection,
    config_resolution,
    config_screen,
    config_settings,
    config_usage,
)
from agent_toolkit._atk import config as config_module
from agent_toolkit._common import codex_fast_mode, env_values, state_paths, usage_settings
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.config_support import (
    _isolate_platformdirs,
    _isolate_serve_environment_fixture,
    _main,
    _saved,
    _write_config,
)
from agent_toolkit._testing.user_directories import replace_user_directories

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]


def test_load_config_skips_damaged_settings(tmp_path):
    path = _write_config(tmp_path, {next(iter(env_values.GEMINI_KEYS)): env_values.OBFUSCATED_PREFIX + "x"})
    assert config_settings.load_config() == {}
    path.write_bytes(b"\xff")
    assert config_settings.load_config() == {}


def test_connection_check_uses_only_host_settings(tmp_path, monkeypatch):
    path = tmp_path / "broken.json"
    path.write_bytes(b"\xff")
    monkeypatch.setattr(config_settings, "shared_settings_path", lambda **kwargs: path)
    key = "codex_payg_provider"
    assert not config_resolution.connections_configured("codex")
    monkeypatch.setenv(config_settings.config_env_name(key), "example")
    assert config_resolution.connections_configured("codex")
    monkeypatch.delenv(config_settings.config_env_name(key))
    _write_config(tmp_path, {key: "example"})
    assert config_resolution.connections_configured("codex")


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
    model = "false"
    assert _main(tmp_path, "config", "set", "claude_code_mode", model) == 0
    subprocess.run(["git", "pull", "--ff-only"], cwd=second, check=True)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(second))
    capsys.readouterr()
    assert _main(tmp_path, "config", "get", "claude_code_mode") == 0
    assert capsys.readouterr().out == model + "\n"
    override = "true"
    assert _main(tmp_path, "config", "temporary", "set", "claude_code_mode", override) == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "get", "claude_code_mode") == 0
    assert capsys.readouterr().out == override + "\n"
    with monkeypatch.context() as other_host:
        other_host.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(first))
        replace_user_directories(other_host, state=tmp_path / "first-state")
        assert _main(tmp_path, "config", "get", "claude_code_mode") == 0
        assert capsys.readouterr().out == model + "\n"
    assert _main(tmp_path, "config", "temporary", "clear") == 0
    capsys.readouterr()
    _write_config(tmp_path, {"claude_code_mode": "true"})
    assert config_module.resolve_mutable_setting("claude_code_mode") == model
    assert _main(tmp_path, "config", "get", "claude_code_mode") == 0
    captured = capsys.readouterr()
    assert captured.out == model + "\n"
    assert "claude_code_mode: この端末の値 true を使わず" in captured.err
    assert "claude_code_mode" not in config_settings.load_config_strict()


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
    value = '["host-a", "host-b"]'
    assert _main(tmp_path, "config", "set", "remote_hosts", value) == 0
    capsys.readouterr()
    for argv in (("config", "show"), ("config",)):
        assert _main(tmp_path, *argv) == 0
        lines = capsys.readouterr().out.splitlines()
        assert all(" " in line and not line.partition(" ")[0].endswith(":") for line in lines)
        key, copied = next(line for line in lines if line.startswith("remote_hosts ")).split(" ", 1)
        assert _main(tmp_path, "config", "set", key, copied) == 0
        capsys.readouterr()
        assert _main(tmp_path, "config", "get", key) == 0
        assert capsys.readouterr().out.rstrip("\n") == value


@pytest.mark.usefixtures("subscription_only_backend")
def test_shared_settings_without_local_copy(tmp_path, monkeypatch):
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
    assert _main(tmp_path, "config", "set", "claude_code_mode", "false") == 0
    config_screen.update_settings({"action": "set", "key": "serve_port", "value": "45401"})
    shared = json.loads((notes / "atk-config.json").read_text(encoding="utf-8"))
    assert shared["claude_code_mode"] == "false"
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
    assert config_module.claude_weekly_guard_enabled() is True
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
        assert "うっかり防止" in captured.err and "自分で進めて" in captured.err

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
    @pytest.mark.parametrize("key", ["merge_model", "codex_model", "config_dir"])
    def test_set_unknown_or_immutable_key_exits_2(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], key: str
    ) -> None:
        assert _main(tmp_path, "config", "set", key, "codex:gpt-5.6-sol/medium") == 2
        diagnostic = capsys.readouterr().err
        assert f"失敗: 変更できない設定キーを指定した: {key}" in diagnostic
        assert diagnostic.count("うっかり防止") == 1

    @pytest.mark.parametrize(
        "args",
        [
            ("get", "invalid_key", "--account", "foo"),
            ("set", "serve_port", "invalid"),
            ("set", "repositories", "invalid"),
            ("set", "codex_payg_weekly_budget_usd", "invalid"),
            ("set", "codex_payg_weekly_budget_usd", "-1"),
            ("set", "claude_payg_env", "invalid"),
            ("set", "claude_payg_env", 'FOO="open'),
            ("set", "codex_payg_account", "1" * 200),
            ("set", "ops_sources", "invalid"),
            ("set", "agents_concurrency", "badx"),
            ("set", "agents_concurrency", "9" * 400),
        ],
    )
    def test_setting_error_explains_once(
        self, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], args: tuple[str, ...]
    ) -> None:
        assert _main(tmp_path, "config", *args) == 2
        assert capsys.readouterr().err.count("うっかり防止") == 1


@pytest.mark.parametrize(
    ("key", "variant"),
    [
        ("agents_concurrency", "1.50x"),
        ("serve_port", "0" + config_settings.MUTABLE_KEY_DEFAULTS["serve_port"]),
        ("remote_hosts", "[ ]"),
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


def test_get_is_not_blocked_by_an_unrelated_invalid_setting(tmp_path, capsys):
    _write_config(tmp_path, {"serve_port": "99999", "agents_concurrency": "3"})
    assert _main(tmp_path, "config", "get", "private_notes", "agents_concurrency") == 0
    assert capsys.readouterr().out.splitlines()[1] == "3"
    assert _main(tmp_path, "config", "get", "serve_port") == 2
    assert "serve_port" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [("remove", "remote_hosts", "absent"), ("snapshot", "--observe-usage")])
def test_rejected_operation_does_not_guide_to_change_a_setting(tmp_path, capsys, argv):
    assert _main(tmp_path, "config", *argv) == 2
    error = capsys.readouterr().err
    assert "理由に示した所を直して、同じ操作を実行し直す" in error and "atk config set" not in error


def test_products_are_listed_in_one_order_and_saved_defaults_are_not_pinned(tmp_path, capsys):
    assert _main(tmp_path, "config", "show") == 0
    shown = [line.partition(" ")[0] for line in capsys.readouterr().out.splitlines()]
    products = [key for key in shown if key.startswith(("claude_", "codex_", "gemini_", "x_api"))]
    ranks = [("claude", "codex", "gemini", "x").index(key.partition("_")[0]) for key in products]
    assert ranks == sorted(ranks) and set(ranks) == {0, 1, 2, 3}
    for value, pinned in (("true", True), ("false", False)):
        assert _main(tmp_path, "config", "set", "weekly_research_auto_start", value) == 0
        assert config_screen.settings_snapshot(tmp_path)["settings"]["weekly_research_auto_start"].get("pinned") is pinned
