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
