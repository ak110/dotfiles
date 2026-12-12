import json
import os
import subprocess
import sys

import pytest

from agent_toolkit._atk import claude_connection, config, config_screen, config_settings
from agent_toolkit._atk.config_sharing_test import _Hosts
from agent_toolkit._common import env_values, runtime_environment
from agent_toolkit._testing.config_support import _main


@pytest.mark.usefixtures("subscription_only_backend")
def test_unconfigured_credits_keeps_parent_api_authentication_isolated(monkeypatch):
    config.save_mutable_settings({"claude_payg_env": "ANTHROPIC_API_KEY=unused-payg\n"})
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fixture-oauth")
    parent = {"ANTHROPIC_API_KEY": "parent-api", "CLAUDE_CODE_OAUTH_TOKEN": "fixture-oauth"}
    selected = claude_connection.candidates("delegate", env=parent).require_first()
    assert selected.kind == "subscription"
    assert "ANTHROPIC_API_KEY" not in claude_connection.connection_environment(parent, selected)


@pytest.mark.cpu_limit(1.5, reason="2 cloneと実Git同期で接続値がホストに留まること・伏せ字・起動時の適用を検証する。")
def test_host_environment_cli_masking_and_launch_isolation(tmp_path, monkeypatch, capsys):
    hosts = _Hosts(tmp_path, monkeypatch)
    hosts.use("a")
    text = (
        "ANTHROPIC_API_KEY=fixture-api\nANTHROPIC_BASE_URL=https://example.invalid\n"
        "AWS_REGION=us-east-1\nCUSTOM_CONNECTION=payg"
    )
    assert _main(tmp_path, "config", "set", "claude_payg_env", text) == 0
    assert "fixture-api" not in capsys.readouterr().out
    assert "claude_payg_env" in hosts.local("a")
    shared_path = config_settings.shared_settings_path()
    assert shared_path is not None and "claude_payg_env" not in config_settings.load_shared_settings(shared_path)
    config.save_mutable_settings({"claude_payg_weekly_budget_usd": "unlimited"})
    assert _main(tmp_path, "config", "get", "claude_payg_env") == 0
    public = capsys.readouterr().out
    assert "[REDACTED]" in public and "fixture-api" not in public
    assert "https://example.invalid" in public
    snapshot = config_screen.settings_snapshot(tmp_path)
    assert "fixture-api" not in json.dumps(snapshot)
    for role in ("delegate", "orchestrator"):
        selected = claude_connection.candidates(role).require_first()
        assert selected.kind == "payg"
        child = claude_connection.connection_environment(
            {"CUSTOM_CONNECTION": "parent", "CLAUDE_CODE_OAUTH_TOKEN": "oauth"}, selected
        )
        assert child["ANTHROPIC_API_KEY"] == "fixture-api" and child["CUSTOM_CONNECTION"] == "payg"
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in child
    config_screen.update_settings(
        {"action": "set", "key": "claude_payg_env", "value": public.replace("us-east-1", "eu-west-1")}
    )
    assert env_values.parse(config.resolve_mutable_setting("claude_payg_env"))["AWS_REGION"] == "eu-west-1"
    assert env_values.parse(config.resolve_mutable_setting("claude_payg_env"))["ANTHROPIC_API_KEY"] == "fixture-api"
    hosts.use("b")
    assert config.resolve_mutable_setting("claude_payg_env") == ""
    assert config.resolve_mutable_setting("claude_payg_weekly_budget_usd") == "0"


@pytest.mark.windows
def test_caller_configuration_directory_uses_localappdata_or_xdg(tmp_path):
    home = tmp_path / "home"
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "LOCALAPPDATA": str(tmp_path / "local"),
        "APPDATA": str(tmp_path / "roaming"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
    }
    with runtime_environment.bind(runtime_environment.CallerContext(env, tmp_path)):
        assert config_settings.config_dir() == tmp_path / ("local" if os.name == "nt" else "xdg") / "agent-toolkit"
    env = {"HOME": str(home), "USERPROFILE": str(home)}
    with runtime_environment.bind(runtime_environment.CallerContext(env, tmp_path)):
        expected = home / "AppData" / "Local" if os.name == "nt" else home / ".config"
        assert config_settings.config_dir() == expected / "agent-toolkit"


def test_public_cli_process_saves_and_masks_host_environment():
    value = "ANTHROPIC_API_KEY=fixture-cli\nANTHROPIC_BASE_URL=https://example.invalid"
    set_result = subprocess.run(
        [sys.executable, "-m", "agent_toolkit.atk", "config", "set", "claude_payg_env", value],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert set_result.returncode == 0, set_result.stderr
    get_result = subprocess.run(
        [sys.executable, "-m", "agent_toolkit.atk", "config", "get", "claude_payg_env"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert get_result.returncode == 0, get_result.stderr
    assert "fixture-cli" not in set_result.stdout + set_result.stderr + get_result.stdout + get_result.stderr
    assert "ANTHROPIC_API_KEY=[REDACTED]" in get_result.stdout
    assert "ANTHROPIC_BASE_URL=https://example.invalid" in get_result.stdout
    assert env_values.parse(config_settings.load_config_strict()["claude_payg_env"])["ANTHROPIC_API_KEY"] == "fixture-cli"


@pytest.mark.parametrize("value", ["ANTHROPIC_API_KEY=fixture-saved", "ANTHROPIC_API_KEY=[REDACTED]"])
def test_masking_does_not_hide_environment_override_on_save(tmp_path, monkeypatch, capsys, value):
    config.save_mutable_settings({"claude_payg_env": "ANTHROPIC_API_KEY=fixture-saved"})
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_ENV", "ANTHROPIC_API_KEY=fixture-override")
    assert _main(tmp_path, "config", "set", "claude_payg_env", value) == 2
    result = capsys.readouterr()
    assert "AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_ENV" in result.err
    assert "fixture-saved" not in result.out + result.err and "fixture-override" not in result.out + result.err
