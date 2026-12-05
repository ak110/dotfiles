import json
import pathlib

import pytest

from pytools._internal import common as _common
from pytools._internal import install_claude_plugins as _install_claude_plugins

from ._test_helpers import _FakeResult, command_matches


def test_external_and_unused_plugin_checks_share_one_listing(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_DOTFILES_MODE", "full")
    monkeypatch.setattr(_common, "resolve_executable", lambda name, **_kwargs: pathlib.Path(name))
    monkeypatch.setattr(_common, "find_dotfiles_root", lambda: None)
    markets = []
    plugins = []
    for marketplace, plugin in (("googlechrome", "modern-web-guidance"), ("pstack-claude", "pstack")):
        location = tmp_path / marketplace
        (location / ".claude-plugin").mkdir(parents=True)
        (location / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"plugins": [{"name": plugin, "version": "1.0.0"}]}), encoding="utf-8"
        )
        markets.append({"name": marketplace, "installLocation": str(location)})
        plugins.append({"id": f"{plugin}@{marketplace}", "scope": "user", "version": "1.0.0", "enabled": True})
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> _FakeResult:
        calls.append(cmd)
        if command_matches(cmd, ["claude", "plugin", "list"]):
            return _FakeResult(returncode=0, stdout=json.dumps(plugins))
        if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]):
            return _FakeResult(returncode=0, stdout=json.dumps(markets))
        return _FakeResult(returncode=0)

    monkeypatch.setattr(_common, "run_subprocess", fake_run)

    outcome = _install_claude_plugins.run()

    assert outcome.failure is None
    commands = [cmd[1:] for cmd in calls]
    assert commands == [
        ["plugin", "list", "--json"],
        ["plugin", "marketplace", "list", "--json"],
        ["plugin", "marketplace", "update", "googlechrome"],
        ["plugin", "marketplace", "update", "pstack-claude"],
    ]


def test_all_claude_commands_use_one_executable(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_DOTFILES_MODE", "full")
    monkeypatch.setattr(
        _common,
        "resolve_executable",
        lambda name, *, preferred_directories=(): pathlib.Path(f"/{'preferred' if preferred_directories else 'path'}/{name}"),
    )
    monkeypatch.setattr(_common, "find_dotfiles_root", lambda: None)
    location = tmp_path / "googlechrome"
    (location / ".claude-plugin").mkdir(parents=True)
    (location / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"plugins": [{"name": "modern-web-guidance", "version": "2.0.0"}]}), encoding="utf-8"
    )
    markets = [{"name": "googlechrome", "installLocation": str(location)}]
    plugins = [{"id": "modern-web-guidance@googlechrome", "scope": "user", "version": "1.0.0", "enabled": True}]
    executables: list[str] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> _FakeResult:
        if pathlib.Path(cmd[0]).name == "claude":
            executables.append(cmd[0])
        if cmd[1:3] == ["plugin", "list"]:
            return _FakeResult(returncode=0, stdout=json.dumps(plugins))
        if cmd[1:4] == ["plugin", "marketplace", "list"]:
            return _FakeResult(returncode=0, stdout=json.dumps(markets))
        return _FakeResult(returncode=0)

    monkeypatch.setattr(_common, "run_subprocess", fake_run)

    _install_claude_plugins.run()

    assert len(executables) > 2
    assert set(executables) == {str(pathlib.Path("/preferred/claude"))}
