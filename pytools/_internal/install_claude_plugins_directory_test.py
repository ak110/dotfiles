import json
import os
import pathlib
import shutil
import subprocess

import pytest

from pytools._internal import (
    claude_common,
    claude_marketplace,
    claude_plugin_references,
    common,
    install_claude_plugins,
    local_plugin_release,
    prune_claude_plugin_cache,
    setup_claude_cli,
    setup_cli_common,
    warmup_agents_server,
)

from ._test_helpers import _isolate_plugin_cleanup as _isolate_plugin_cleanup

_NAMES = ("agent-toolkit", "agent-basics")


class _FakeClaude:
    """Claude Code 2.1.358で観測した応答だけを再現する。

    `install`は写しを作って登録し、`list`は登録時の`version`と、配布元の一覧から読んだ`folderVersion`を返す。
    pyfltr: allow-comment(外部制約)
    """

    def __init__(self, home: pathlib.Path, root: pathlib.Path) -> None:
        self.plugins = home / "plugins"
        self.plugins.mkdir(parents=True)
        self.settings = home / "settings.json"
        self.settings.write_text("{}", encoding="utf-8")
        self.registry = self.plugins / "installed_plugins.json"
        self.market = root / local_plugin_release.LOCAL_MARKETPLACE
        self.calls: list[str] = []
        self.answers_folder_version = True
        self.failing: set[str] = set()

    def source(self, name: str) -> pathlib.Path:
        return local_plugin_release.marketplace_plugin_root(self.market, name)

    def _installed(self) -> dict[str, list[dict[str, str]]]:
        return json.loads(self.registry.read_text(encoding="utf-8"))["plugins"] if self.registry.exists() else {}

    def run(self, args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(" ".join(args[:3]))
        stdout, code = "", 0
        if args[:3] == ["plugin", "marketplace", "list"]:
            stdout = "[]"
        elif args[:3] == ["plugin", "marketplace", "add"]:
            entry = {"source": {"source": "directory", "path": args[3]}}
            (self.plugins / "known_marketplaces.json").write_text(json.dumps({"ak110-dotfiles": entry}), encoding="utf-8")
        elif args[:2] == ["plugin", "list"]:
            stdout = json.dumps([self._listed(plugin_id, entries[0]) for plugin_id, entries in self._installed().items()])
        elif args[:2] == ["plugin", "install"] and args[2] not in self.failing:
            self._install(args[2])
        else:
            code = 1
        return subprocess.CompletedProcess(args, code, stdout, "")

    def _listed(self, plugin_id: str, entry: dict[str, str]) -> dict[str, object]:
        folder = self.source(plugin_id.partition("@")[0])
        listed: dict[str, object] = {"id": plugin_id, "enabled": True, **entry}
        if self.answers_folder_version:
            manifest = json.loads((folder / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
            listed |= {"readFromFolder": str(folder), "folderVersion": manifest["version"]}
        return listed

    def _install(self, plugin_id: str) -> None:
        name = plugin_id.partition("@")[0]
        version = json.loads((self.source(name) / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))["version"]
        copy = self.plugins / "cache/ak110-dotfiles" / name / version
        shutil.copytree(self.source(name), copy)
        installed = self._installed() | {plugin_id: [{"scope": "user", "version": version, "installPath": str(copy)}]}
        self.registry.write_text(json.dumps({"version": 2, "plugins": installed}), encoding="utf-8")
        enabled = json.loads(self.settings.read_text(encoding="utf-8")).get("enabledPlugins", {})
        self.settings.write_text(json.dumps({"enabledPlugins": enabled | {plugin_id: True}}), encoding="utf-8")


def _publish(root: pathlib.Path, version: str) -> None:
    catalogue = {"name": "ak110-dotfiles", "plugins": [{"name": n, "version": version, "source": f"./{n}"} for n in _NAMES]}
    codex = {"plugins": [{"name": n, "source": {"path": f"./{n}"}} for n in _NAMES]}
    files = {
        local_plugin_release.MARKETPLACE_SOURCE: json.dumps(catalogue),
        local_plugin_release.MARKETPLACE_TARGET: json.dumps(codex),
    }
    for name in _NAMES:
        files[pathlib.Path(name, ".claude-plugin/plugin.json")] = json.dumps({"name": name, "version": version})
    for script in ("scripts/launch.py", "scripts/atk.cmd", "agent_toolkit/atk.py", "agent_toolkit/agents_server_mcp.py"):
        files[pathlib.Path("agent-toolkit", script)] = version
    local_plugin_release.publish(
        root, {path: (content.encode(), 0o644) for path, content in files.items()}, source_commit=version
    )


@pytest.fixture(name="claude")
def _claude(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> _FakeClaude:
    root = tmp_path / "dotfiles"
    (root / local_plugin_release.LOCAL_MARKETPLACE).mkdir(parents=True)
    monkeypatch.setattr(claude_plugin_references, "scan", lambda: ())
    _publish(root, "1.0.0.1")
    fake = _FakeClaude(tmp_path / "claude", root)
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: root)
    monkeypatch.setattr(common, "resolve_executable", lambda name, **_kwargs: pathlib.Path(name) if name != "codex" else None)
    monkeypatch.setattr(claude_common, "INSTALLED_PLUGINS_PATH", fake.registry)
    monkeypatch.setattr(claude_common, "SETTINGS_JSON_PATH", fake.settings)
    monkeypatch.setattr(claude_common, "run_claude", fake.run)
    monkeypatch.setattr(claude_marketplace, "_SETTINGS_JSON_PATH", fake.settings)
    monkeypatch.setattr(claude_marketplace, "_KNOWN_MARKETPLACES_PATH", fake.plugins / "known_marketplaces.json")
    monkeypatch.setattr(prune_claude_plugin_cache, "_INSTALLED_PLUGINS_PATH", fake.registry)
    return fake


def _copies(claude: _FakeClaude) -> list[pathlib.Path]:
    return [path for path in (claude.plugins / "cache").rglob("*") if path.name == "plugin.json"]


def test_switching_the_source_updates_without_copies(claude: _FakeClaude) -> None:
    assert install_claude_plugins.run().failure is None
    assert _copies(claude)
    assert not prune_claude_plugin_cache.run().changed
    for record in (claude.plugins / "cache").rglob(".dotfiles-retired-holders.json"):
        os.utime(record, (0, 0))
    assert prune_claude_plugin_cache.run().changed
    assert not _copies(claude)
    root = common.find_dotfiles_root()
    assert root is not None

    for version in ("1.0.0.2", "1.0.0.3"):
        _publish(root, version)
        claude.calls.clear()

        outcome = install_claude_plugins.run()

        assert (outcome.failure, outcome.changed) == (None, False)
        assert not [call for call in claude.calls if call.startswith(("plugin install", "plugin update"))]
        assert not prune_claude_plugin_cache.run().changed
        assert not _copies(claude)
        checked = [path.read_text(encoding="utf-8") for path in warmup_agents_server._targets()]
        assert checked == [version]


def test_failed_install_is_reported_and_completed_by_the_next_run(claude: _FakeClaude) -> None:
    claude.failing = {"agent-basics@ak110-dotfiles"}
    failure = install_claude_plugins.run().failure
    assert failure is not None
    assert "agent-basics (install)" in failure
    assert "agent-toolkit" not in failure
    prune_claude_plugin_cache.run()

    claude.failing = set()
    claude.calls.clear()
    assert install_claude_plugins.run().failure is None
    assert [call for call in claude.calls if call.startswith("plugin install")] == [
        "plugin install agent-basics@ak110-dotfiles"
    ]


_REINSTALL = "`claude install latest`を実行してから`update-dotfiles`を再実行する"


@pytest.mark.parametrize(
    ("result", "reason", "next_action"),
    [
        ("updated", None, None),
        ("still-old", "`claude update`の後も古いまま", _REINSTALL),
        ("failed", "導入または更新に失敗: stderr: ENOSPC", "原因を解消して`update-dotfiles`を再実行する"),
        ("running", "導入を次回へ延期: 起動中", "Claude Codeを終了して`update-dotfiles`を再実行する"),
    ],
)
def test_old_cli_is_updated_before_the_version_is_checked(
    claude: _FakeClaude,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    result: str,
    reason: str | None,
    next_action: str | None,
) -> None:
    assert install_claude_plugins.run().failure is None
    claude.answers_folder_version = False
    root = common.find_dotfiles_root()
    assert root is not None
    _publish(root, "1.0.0.2")
    launcher = tmp_path / "bin/claude"
    launcher.parent.mkdir()
    launcher.touch()
    monkeypatch.setattr(setup_claude_cli, "_launcher_path", lambda: launcher)
    monkeypatch.setattr(setup_cli_common, "find_windows_cli_processes", lambda *_args, **_kwargs: result == "running")
    monkeypatch.setattr(setup_cli_common, "describe_processes", lambda *_args: "起動中")
    monkeypatch.setattr(setup_cli_common, "prepend_path", lambda _path: None)
    monkeypatch.setattr(setup_cli_common, "warn_about_npm_launchers", lambda *_args: None)
    commands: list[str] = []

    def update(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command[1])
        claude.answers_folder_version = result == "updated"
        return subprocess.CompletedProcess(command, int(result == "failed"), "", "ENOSPC" if result == "failed" else "")

    monkeypatch.setattr(common, "run_subprocess", update)

    outcome = install_claude_plugins.run()

    assert commands.count("update") == (result != "running")
    expected = None if reason is None else f"Claude Codeが古いため、プラグインの更新を確かめられない（{reason}）"
    assert (outcome.failure, outcome.next_action) == (expected, next_action)


def test_version_mismatch_shows_both_versions_and_one_command(claude: _FakeClaude, monkeypatch: pytest.MonkeyPatch) -> None:
    assert install_claude_plugins.run().failure is None
    names = {f"{name}@ak110-dotfiles" for name in _NAMES}
    listed = [{"id": name, "scope": "user", "version": "1", "folderVersion": "1.0.0.0"} for name in sorted(names)]
    monkeypatch.setattr(install_claude_plugins, "_list_installed", lambda: listed)
    monkeypatch.setattr(claude_common, "list_plugins", lambda: None)

    outcome = install_claude_plugins.run()

    versions = "今: 1.0.0.0、期待: 1.0.0.1"
    assert outcome.failure == f"プラグインのバージョンが違う: agent-basics ({versions}), agent-toolkit ({versions})"
    assert outcome.next_action == (
        "`claude plugin marketplace update ak110-dotfiles`を実行してから`update-dotfiles`を再実行する"
    )
