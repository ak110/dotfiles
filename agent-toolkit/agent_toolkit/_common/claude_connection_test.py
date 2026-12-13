"""接続選択とsettings合成が同じ環境隔離契約を使うことを確かめる。"""

import json
import pathlib

import pytest

from agent_toolkit._common import claude_connection


@pytest.mark.parametrize("kind", ["payg", "subscription", "inherit"])
def test_selected_connection_owns_every_injected_key(tmp_path: pathlib.Path, kind: str) -> None:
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
    from agent_toolkit._common import startup_features  # pylint: disable=import-outside-toplevel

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
