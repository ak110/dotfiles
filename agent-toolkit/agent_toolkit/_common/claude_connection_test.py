"""接続選択とsettings合成が同じ環境隔離契約を使うことを確かめる。"""

import json
import pathlib

import pytest

from agent_toolkit._common import claude_connection


@pytest.mark.parametrize("kind", ["payg", "subscription", "inherit"])
def test_selected_connection_owns_every_injected_key(tmp_path: pathlib.Path, kind: claude_connection.ConnectionKind) -> None:
    api = tmp_path / "api.env"
    api.write_text(
        "ANTHROPIC_API_KEY=selected-key\nAWS_PROFILE=selected-profile\n"
        "ANTHROPIC_DEFAULT_SONNET_MODEL=api-model\nEXTRA_CONNECTION_OPTION=selected-option\n",
        encoding="utf-8",
    )
    connection = claude_connection.Connection(kind, str(api) if kind == "payg" else None, (str(api),))
    parent = {
        "ANTHROPIC_API_KEY": "parent-key",
        "AWS_PROFILE": "parent-profile",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "parent-model",
        "EXTRA_CONNECTION_OPTION": "parent-option",
        "CLAUDE_CODE_OAUTH_TOKEN": "oauth",
        "UNRELATED": "kept",
    }
    environment = claude_connection.connection_environment(parent, connection)
    overrides = claude_connection.connection_overrides(connection)
    merged = json.loads(
        claude_connection.merge_settings(
            json.dumps({"env": {**parent, "EXTRA_CONNECTION_OPTION": "settings-option"}}),
            overrides,
            None,
            isolate_auth=kind != "inherit",
            isolation_keys=claude_connection.isolation_keys(connection),
            cwd=tmp_path,
        )
    )["env"]
    assert environment["UNRELATED"] == merged["UNRELATED"] == "kept"
    if kind == "inherit":
        assert environment == parent
        assert merged["EXTRA_CONNECTION_OPTION"] == "settings-option"
        return
    expected = claude_connection.read_api_env_file(str(api)) if kind == "payg" else {}
    for key in ("ANTHROPIC_API_KEY", "AWS_PROFILE", "ANTHROPIC_DEFAULT_SONNET_MODEL", "EXTRA_CONNECTION_OPTION"):
        assert environment.get(key) == expected.get(key)
        assert merged.get(key) == expected.get(key)
    if kind == "payg":
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in environment
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in merged
    else:
        assert environment["CLAUDE_CODE_OAUTH_TOKEN"] == merged["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth"


def test_restarted_api_reads_changed_file(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "api.env"
    path.write_text("CUSTOM_CONNECTION=first\n", encoding="utf-8")
    connection = claude_connection.Connection("payg", str(path))
    assert claude_connection.connection_environment({}, connection)["CUSTOM_CONNECTION"] == "first"
    path.write_text("CUSTOM_CONNECTION=second\n", encoding="utf-8")
    assert claude_connection.connection_environment({}, connection)["CUSTOM_CONNECTION"] == "second"


def test_startup_overrides_disable_playwright_without_dropping_parent_plugins() -> None:
    """委譲先の起動設定はPlaywrightのプラグインだけを無効にし、親が有効にした他のプラグインを保つ。  pyfltr: allow-comment"""
    from agent_toolkit._common import startup_features

    parent = {"enabledPlugins": {"other@market": True, startup_features.PLAYWRIGHT_PLUGIN: True}, "model": "opus"}
    merged = json.loads(
        claude_connection.merge_settings(
            json.dumps(parent), {}, None, isolate_auth=False, startup_overrides=startup_features.CLAUDE_SETTINGS
        )
    )
    assert merged["enabledPlugins"] == {"other@market": True, startup_features.PLAYWRIGHT_PLUGIN: False}
    assert merged["model"] == "opus"
    without_parent = json.loads(
        claude_connection.merge_settings(None, {}, None, isolate_auth=False, startup_overrides=startup_features.CLAUDE_SETTINGS)
    )
    assert without_parent["enabledPlugins"] == {startup_features.PLAYWRIGHT_PLUGIN: False}


def test_merge_settings_closes_fd_and_unlinks_temp_on_fdopen_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setattr(claude_connection.state_paths, "state_dir", lambda: state_root)
    closed: list[int] = []
    real_close = claude_connection.os.close

    def _track_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    def _fail_fdopen(_fd: int, *_args: object, **_kwargs: object) -> object:
        raise OSError("fdopen failed")

    monkeypatch.setattr(claude_connection.os, "close", _track_close)
    monkeypatch.setattr(claude_connection.os, "fdopen", _fail_fdopen)

    with pytest.raises(OSError, match="fdopen failed"):
        claude_connection.merge_settings(None, {"FOO": "bar"}, "r1", force_file=True, cwd=tmp_path)

    assert len(closed) == 1
    settings_dir = state_root / "agents-server" / "r1" / "claude-settings"
    assert list(settings_dir.iterdir()) == []


@pytest.mark.parametrize("kind", ["subscription", "credits", "payg", "inherit"])
def test_provider_routing_and_auth_skip_vars_are_isolated(
    tmp_path: pathlib.Path, kind: claude_connection.ConnectionKind
) -> None:
    api = tmp_path / "api.env"
    api.write_text("ANTHROPIC_API_KEY=selected-key\n", encoding="utf-8")
    provider_vars = {
        "CLAUDE_CODE_USE_ANTHROPIC_AWS": "1",
        "ANTHROPIC_AWS_BASE_URL": "https://aws.example",
        "ANTHROPIC_AWS_WORKSPACE_ID": "ws-1",
        "ANTHROPIC_AWS_API_KEY": "aws-key",
        "CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH": "1",
        "CLAUDE_CODE_USE_MANTLE": "1",
        "CLAUDE_CODE_SKIP_MANTLE_AUTH": "1",
        "ANTHROPIC_BEDROCK_BASE_URL": "https://bedrock.example",
        "ANTHROPIC_BEDROCK_MANTLE_BASE_URL": "https://mantle.example",
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
        "CLAUDE_CODE_USE_VERTEX": "1",
        "CLAUDE_CODE_SKIP_VERTEX_AUTH": "1",
        "ANTHROPIC_VERTEX_BASE_URL": "https://vertex.example",
        "ANTHROPIC_VERTEX_PROJECT_ID": "proj-1",
        "CLAUDE_CODE_USE_FOUNDRY": "1",
        "CLAUDE_CODE_SKIP_FOUNDRY_AUTH": "1",
        "ANTHROPIC_FOUNDRY_API_KEY": "foundry-key",
        "ANTHROPIC_FOUNDRY_AUTH_TOKEN": "foundry-token",
        "ANTHROPIC_FOUNDRY_BASE_URL": "https://foundry.example",
        "ANTHROPIC_FOUNDRY_RESOURCE": "res-1",
    }
    parent = {**provider_vars, "UNRELATED": "kept"}
    connection = claude_connection.Connection(kind, str(api) if kind in claude_connection.API_KINDS else None, (str(api),))
    environment = claude_connection.connection_environment(parent, connection)
    assert environment["UNRELATED"] == "kept"
    if kind == "inherit":
        for key, value in provider_vars.items():
            assert environment.get(key) == value
        return
    for key in provider_vars:
        assert key not in environment
    if kind in claude_connection.API_KINDS:
        assert environment["ANTHROPIC_API_KEY"] == "selected-key"


def test_auth_env_covers_wait_schedule_and_mcp_provider_vars() -> None:
    from agent_toolkit._common import mcp_environment, wait_schedule

    assert set(wait_schedule._CREDENTIAL_ENV) <= claude_connection.AUTH_ENV
    assert set(wait_schedule._PROVIDER_ENV) <= claude_connection.AUTH_ENV

    provider_suffixes = ("_BASE_URL", "_API_KEY", "_AUTH_TOKEN", "_WORKSPACE_ID", "_PROJECT_ID", "_RESOURCE")
    mcp_provider_vars = {
        name
        for name in mcp_environment._PUBLIC_ENVIRONMENT_VARIABLES
        if (
            (
                name.startswith("CLAUDE_CODE_USE_")
                and name not in {"CLAUDE_CODE_USE_NATIVE_FILE_SEARCH", "CLAUDE_CODE_USE_POWERSHELL_TOOL"}
            )
            or (name.startswith("CLAUDE_CODE_SKIP_") and name.endswith("_AUTH"))
            or (name.startswith("ANTHROPIC_") and name.endswith(provider_suffixes))
        )
    }
    assert mcp_provider_vars <= claude_connection.AUTH_ENV
