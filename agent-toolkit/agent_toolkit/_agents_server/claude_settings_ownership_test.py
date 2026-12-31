from __future__ import annotations

import contextlib
import json
import os
import pathlib
import secrets
import stat
import sys
from types import SimpleNamespace
from typing import Any

import claude_agent_sdk
import pytest
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from agent_toolkit._agents_server import claude, claude_options
from agent_toolkit._common import claude_connection as claude_settings
from agent_toolkit._testing.agents_server_support import (
    FakeClaudeClient,
    ResultMessage,
    SystemMessage,
)


@pytest.mark.parametrize(
    ("cmdline", "expected"),
    [
        (b"claude\0--settings=/tmp/settings.json\0", "/tmp/settings.json"),
        (b"claude\0--settings\0/tmp/settings.json\0", "/tmp/settings.json"),
        (b"claude\0--verbose\0", None),
        (b"claude\0--settings=\0", None),
        (b"claude\0--settings", None),
    ],
)
def test_settings_from_cmdline(cmdline: bytes, expected: str | None) -> None:
    assert claude._settings_from_cmdline(cmdline) == expected


def test_settings_files_have_independent_ownership(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    parent = tmp_path / "parent.json"
    parent.write_text('{"env":{"OTHER":"parent"}}', encoding="utf-8")
    first = claude_settings.merge_settings(str(parent), {"KEY": "first"}, "root")
    second = claude_settings.merge_settings(str(parent), {"KEY": "second"}, "root")
    assert first != second
    claude_settings.cleanup_settings(SimpleNamespace(settings=first))
    assert not pathlib.Path(first).exists()
    assert pathlib.Path(second).exists()
    claude_settings.cleanup_settings(SimpleNamespace(settings=second))
    assert parent.exists()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("root", [None, "root"])
def test_settings_directory_is_removed_only_when_made_for_one_file(root: str | None) -> None:
    owned = claude_settings.merge_settings(None, {"KEY": "value"}, root, force_file=True)
    directory = pathlib.Path(owned).parents[1]
    assert directory.is_dir()
    claude_settings.cleanup_settings(SimpleNamespace(settings=owned))
    assert not pathlib.Path(owned).exists()
    assert directory.exists() is (root is not None)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("parent_mode", ["absent", "inline", "file"])
def test_sdk_launch_uses_owned_settings_path(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, parent_mode: str) -> None:
    marker = secrets.token_hex()
    parent = tmp_path / "parent.json"
    parent_content = json.dumps({"env": {"CUSTOM_CONNECTION": marker}})
    if parent_mode == "file":
        parent.write_text(parent_content, encoding="utf-8")
    settings = {"absent": None, "inline": parent_content, "file": str(parent)}[parent_mode]
    monkeypatch.setattr(claude_options, "_parent_settings", lambda: settings)
    options = claude_options._build_options(str(tmp_path), None, None)
    assert isinstance(options.settings, claude_settings.SettingsFile)
    with options.settings as owned:
        path = pathlib.Path(owned)
        options.cli_path = sys.executable
        argv = SubprocessCLITransport(prompt="", options=options)._build_command()
        if any(marker in argument for argument in argv):
            pytest.fail("SDKの起動引数に合成値がある", pytrace=False)
        assert argv[argv.index("--settings") + 1] == owned
        received = json.loads(path.read_text(encoding="utf-8"))["env"].get("CUSTOM_CONNECTION")
        if received != (None if parent_mode == "absent" else marker):
            pytest.fail("設定の継承結果が異なる", pytrace=False)
        if os.name != "nt":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not path.exists()
    if parent_mode == "file" and parent.read_text(encoding="utf-8") != parent_content:
        pytest.fail("親設定が変わった", pytrace=False)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "factory", "connect"])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_settings_file_lives_until_backend_disconnect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, failure: str | None
) -> None:
    parent = tmp_path / "parent.json"
    parent.write_text('{"env":{"OTHER":"parent"}}', encoding="utf-8")
    monkeypatch.setattr(claude_options, "_parent_settings", lambda: str(parent))
    paths: list[pathlib.Path] = []

    class Client(FakeClaudeClient):
        async def connect(self) -> None:
            assert paths[0].exists()
            if failure == "connect":
                raise RuntimeError("connect failed")
            await super().connect()

        async def disconnect(self) -> None:
            assert paths[0].exists()
            await super().disconnect()

    client = Client([[SystemMessage("settings-lifetime"), ResultMessage("状態: completed\n結果: 完了")]])

    def factory(options: Any) -> Client:
        paths.append(pathlib.Path(options.settings))
        assert paths[0].exists()
        if failure == "factory":
            raise RuntimeError("factory failed")
        return client

    async with claude.ClaudeServerManager(client_factory=factory) as manager:
        if failure is None:
            await manager.start("調査", str(tmp_path))
            assert paths[0].exists()
        else:
            with pytest.raises(RuntimeError, match=f"{failure} failed"):
                await manager.start("調査", str(tmp_path))
    assert not paths[0].exists()
    assert parent.exists()


def test_dependency_check_reclaims_its_settings_file(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    parent = tmp_path / "parent.json"
    parent.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(claude_options, "_parent_settings", lambda: str(parent))
    claude.check_dependencies()
    assert not list((tmp_path / "state").rglob("settings-*.json"))
    assert parent.exists()


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_explore_options_construction_owns_settings_until_handoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, failed: bool
) -> None:
    parent = tmp_path / "parent.json"
    parent.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(claude_options, "_parent_settings", lambda: str(parent))
    paths: list[pathlib.Path] = []
    original_options = claude_agent_sdk.ClaudeAgentOptions

    def options(**kwargs: Any) -> Any:
        assert "mcp_servers" not in kwargs
        assert isinstance(kwargs["settings"], claude_settings.SettingsFile)
        paths.append(pathlib.Path(kwargs["settings"]))
        assert paths[-1].exists()
        if failed:
            raise RuntimeError("options生成失敗")
        return original_options(**kwargs)

    monkeypatch.setattr(claude_agent_sdk, "ClaudeAgentOptions", options)
    client = FakeClaudeClient([[SystemMessage("settings-handoff"), ResultMessage("完了\n状態: completed")]])
    expected = pytest.raises(RuntimeError, match="options生成失敗") if failed else contextlib.nullcontext()
    with expected:
        async with claude.ClaudeServerManager(client_factory=lambda _options: client) as backend:
            await backend.start("探索の寿命確認", str(tmp_path), launch_kind="explore")
    assert len(paths) == 1 and not paths[0].exists()
    assert parent.exists()
    if not failed:
        assert client.disconnected
