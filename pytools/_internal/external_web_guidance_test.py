import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from pytools._internal import claude_common, post_apply_cache
from pytools._internal import external_web_guidance as guidance


@pytest.fixture(autouse=True)
def _isolate_homes(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setattr(guidance.codex_runtime, "find_runtime_launcher", lambda: Path("codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))


def test_minimal_does_not_resolve_cli(monkeypatch):
    monkeypatch.setattr(guidance.dotfiles_mode, "is_minimal", lambda: True)
    monkeypatch.setattr(guidance.common, "resolve_executable", pytest.fail)
    monkeypatch.setattr(guidance.shutil, "which", pytest.fail)
    assert not guidance.run("claude")


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_disabled_is_preserved(monkeypatch, host):
    monkeypatch.setattr(guidance.dotfiles_mode, "is_minimal", lambda: False)
    monkeypatch.setattr(guidance.common, "resolve_executable", lambda name, **_kwargs: Path(name))
    calls = []

    def execute(args, **_kwargs):
        calls.append(args)
        entry = '{"id":"modern-web-guidance@googlechrome","enabled":false}'
        output = "[" + entry + "]"
        if host == "codex":
            output = '{"installed":' + output + "}"
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(guidance.common, "run_subprocess", execute)
    if host == "claude":
        listing = claude_common.PluginListing([{"id": guidance.PLUGIN, "enabled": False}], [{"name": "googlechrome"}])
        assert not guidance.run(host, listing)
        assert not calls
    else:
        assert not guidance.run(host)
        assert len(calls) == 1


def test_claude_without_listing_keeps_existing_state(monkeypatch):
    monkeypatch.setattr(guidance.dotfiles_mode, "is_minimal", lambda: False)
    monkeypatch.setattr(guidance.common, "resolve_executable", lambda name, **_kwargs: Path(name))
    monkeypatch.setattr(guidance.common, "run_subprocess", pytest.fail)
    assert not guidance.run("claude", None)


def test_failed_codex_marketplace_upgrade_restores_verified_source(monkeypatch, tmp_path):
    monkeypatch.setattr(guidance.dotfiles_mode, "is_minimal", lambda: False)
    monkeypatch.setattr(guidance.common, "resolve_executable", lambda name, **_kwargs: Path(name))
    root = tmp_path / ".codex/.tmp/marketplaces/googlechrome"
    root.mkdir(parents=True)
    marker = root / "verified"
    marker.write_text("old", encoding="utf-8")

    def execute(args, **_kwargs):
        if args[1:3] == ["plugin", "list"]:
            return subprocess.CompletedProcess(
                args, 0, json.dumps({"installed": [{"pluginId": guidance.PLUGIN, "enabled": True}]}), ""
            )
        if args[1:4] == ["plugin", "marketplace", "list"]:
            return subprocess.CompletedProcess(args, 0, '{"marketplaces":[{"name":"googlechrome"}]}', "")
        assert args[1:] == ["plugin", "marketplace", "upgrade", "googlechrome"]
        marker.write_text("incomplete", encoding="utf-8")
        (root / "partial").touch()
        return subprocess.CompletedProcess(args, 7, "", "offline")

    monkeypatch.setattr(guidance.common, "run_subprocess", execute)
    assert not guidance.run("codex")
    assert marker.read_text(encoding="utf-8") == "old"
    assert not (root / "partial").exists()


@pytest.mark.parametrize(("readonly", "rollback"), [(True, False), (False, False), (True, True)])
def test_cleanup_retries_only_readonly_files(monkeypatch, tmp_path, caplog, readonly, rollback):
    root = tmp_path / ".codex/.tmp/marketplaces/googlechrome"
    root.mkdir(parents=True)
    original = root / "verified"
    original.write_text("old")
    for name in ("modern-web-guidance", "chrome-extensions"):
        skill = root / "skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("verified")
    monkeypatch.setattr(guidance.dotfiles_mode, "is_minimal", lambda: False)
    monkeypatch.setattr(guidance.common, "resolve_executable", lambda name, **_kwargs: Path(name))

    def execute(args, **_kwargs):
        if rollback and args[1:4] == ["plugin", "marketplace", "upgrade"]:
            original.write_text("partial")
            return subprocess.CompletedProcess(args, 1, "", "offline")
        output = json.dumps(
            {"installed": [{"pluginId": guidance.PLUGIN, "enabled": True, "version": "1.0.0", "path": str(root)}]}
        )
        if args[1:4] == ["plugin", "marketplace", "list"]:
            output = '{"marketplaces":[{"name":"googlechrome"}]}'
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(guidance.common, "run_subprocess", execute)
    lstat = Path.lstat
    denied = PermissionError("backup unlink denied")

    rmtree = guidance.shutil.rmtree

    def remove_backup(path, *, onexc):
        target = original if path == root else path / "0/verified"
        metadata = lstat(target)
        with monkeypatch.context() as changed:
            changed.setattr(
                Path,
                "lstat",
                lambda item: (
                    SimpleNamespace(
                        st_mode=metadata.st_mode,
                        st_file_attributes=stat.FILE_ATTRIBUTE_READONLY if readonly else 0,
                    )
                    if item == target
                    else lstat(item)
                ),
            )
            onexc(os.unlink, str(target), denied)
        assert not target.exists()
        rmtree(path)

    monkeypatch.setattr(guidance.shutil, "rmtree", remove_backup)
    assert guidance.run("codex") is (readonly and not rollback)
    if not readonly:
        assert str(denied) in caplog.text
    assert original.read_text() == "old"


@pytest.mark.parametrize("failure", ["command", "verification", "state-read"])
def test_partial_claude_update_restores_registered_old_version(monkeypatch, tmp_path, failure):
    monkeypatch.setattr(guidance.dotfiles_mode, "is_minimal", lambda: False)
    monkeypatch.setattr(guidance.common, "resolve_executable", lambda name, **_kwargs: Path(name))
    home = tmp_path / ".claude"
    old = home / "plugins/cache/googlechrome/modern-web-guidance/1.0.0"
    for name in ("modern-web-guidance", "chrome-extensions"):
        skill = old / "skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("verified", encoding="utf-8")
    registry = home / "plugins/installed_plugins.json"
    original = {"scope": "user", "version": "1.0.0", "installPath": str(old)}
    registry.write_text(
        json.dumps({"version": 2, "plugins": {guidance.PLUGIN: [original], "other@vendor": [{"version": "1"}]}})
    )
    updated = False

    def execute(args, **_kwargs):
        nonlocal updated
        if args[1:3] == ["plugin", "list"]:
            if updated and failure == "state-read":
                return subprocess.CompletedProcess(args, 7, "", "state unavailable")
            entry = json.loads(registry.read_text())["plugins"][guidance.PLUGIN][0]
            return subprocess.CompletedProcess(args, 0, json.dumps([{**entry, "id": guidance.PLUGIN, "enabled": True}]), "")
        if args[1:4] == ["plugin", "marketplace", "list"]:
            return subprocess.CompletedProcess(args, 0, '[{"name":"googlechrome"}]', "")
        if args[1:3] == ["plugin", "update"]:
            updated = True
            new = old.parent / "2.0.0"
            new.mkdir()
            registry.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "plugins": {
                            guidance.PLUGIN: [{**original, "version": "2.0.0", "installPath": str(new)}],
                            "other@vendor": [{"version": "2"}],
                        },
                    }
                )
            )
            return subprocess.CompletedProcess(args, 7 if failure == "command" else 0, "", "partial update")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(guidance.common, "run_subprocess", execute)
    listing = claude_common.PluginListing([{**original, "id": guidance.PLUGIN, "enabled": True}], [{"name": "googlechrome"}])
    assert not guidance.run("claude", listing)
    state = json.loads(registry.read_text())
    registered = state["plugins"][guidance.PLUGIN][0]
    assert registered == original
    assert (Path(registered["installPath"]) / "skills/modern-web-guidance/SKILL.md").read_text() == "verified"
    assert state["plugins"]["other@vendor"] == [{"version": "2"}]


def test_agy_stages_only_selected_skill(monkeypatch, tmp_path):
    monkeypatch.setattr(guidance.dotfiles_mode, "is_minimal", lambda: False)
    monkeypatch.setattr(guidance.shutil, "which", lambda name: "npx.cmd")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    destination = tmp_path / ".gemini/config/skills/modern-web-guidance/SKILL.md"
    destination.parent.mkdir(parents=True)
    destination.write_text("old", encoding="utf-8")

    def execute(args, **kwargs):
        assert args[1:4] == ["--yes", "skills@1.10.1", "add"]
        assert args[args.index("--skill") + 1] == "modern-web-guidance"
        assert args[args.index("--agent") + 1] == "antigravity"
        assert kwargs["env_overrides"]["NPM_CONFIG_USERCONFIG"] == str(tmp_path / ".npmrc")
        staging = Path(kwargs["env_overrides"]["HOME"]) / ".gemini/config/skills/modern-web-guidance/SKILL.md"
        staging.parent.mkdir(parents=True)
        staging.write_text("new", encoding="utf-8")
        return subprocess.CompletedProcess(args, 1, "", "partial acquisition")

    monkeypatch.setattr(guidance.common, "run_subprocess", execute)
    assert not guidance.run("antigravity")
    assert destination.read_text(encoding="utf-8") == "old"


@pytest.mark.parametrize(("advertised", "updated"), [("1.0.0", False), ("1.1.0", True)])
def test_claude_plugin_update_runs_only_for_new_version(monkeypatch, tmp_path, advertised, updated):
    monkeypatch.setattr(guidance.dotfiles_mode, "is_minimal", lambda: False)
    monkeypatch.setattr(guidance.common, "resolve_executable", lambda name, **_kwargs: Path(name))
    location = tmp_path / "marketplace"
    (location / ".claude-plugin").mkdir(parents=True)
    (location / ".claude-plugin/marketplace.json").write_text(
        json.dumps({"plugins": [{"name": "modern-web-guidance", "version": advertised}]}), encoding="utf-8"
    )
    cache = tmp_path / ".claude/plugins/cache/googlechrome/modern-web-guidance/1.0.0"
    for name in ("modern-web-guidance", "chrome-extensions"):
        (cache / "skills" / name).mkdir(parents=True)
        (cache / "skills" / name / "SKILL.md").write_text("verified", encoding="utf-8")
    calls = []

    def execute(args, **_kwargs):
        calls.append(args[1:])
        if args[1:3] == ["plugin", "list"]:
            entry = {"id": guidance.PLUGIN, "enabled": True, "version": "1.0.0", "scope": "user", "installPath": str(cache)}
            return subprocess.CompletedProcess(args, 0, json.dumps([entry]), "")
        if args[1:4] == ["plugin", "marketplace", "list"]:
            markets = [{"name": "googlechrome", "installLocation": str(location)}]
            return subprocess.CompletedProcess(args, 0, json.dumps(markets), "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(guidance.common, "run_subprocess", execute)
    entry = {"id": guidance.PLUGIN, "enabled": True, "version": "1.0.0", "scope": "user", "installPath": str(cache)}
    listing = claude_common.PluginListing([entry], [{"name": "googlechrome", "installLocation": str(location)}])
    assert guidance.run("claude", listing) is updated
    assert calls.count(["plugin", "marketplace", "update", "googlechrome"]) == 1
    assert (["plugin", "update", guidance.PLUGIN, "--scope=user"] in calls) is updated
    assert not list((tmp_path / ".claude").glob(".web-guidance-backup-*"))


@pytest.mark.parametrize(
    ("host", "skill"),
    [
        ("claude", ".claude/plugins/cache/googlechrome/modern-web-guidance/1.0.0/skills/modern-web-guidance"),
        ("codex", ".codex/plugins/cache/googlechrome/modern-web-guidance/1.0.0/skills/modern-web-guidance"),
        ("antigravity", ".gemini/config/skills/modern-web-guidance"),
    ],
)
def test_installed_guidance_is_refreshed_once_a_day(monkeypatch, tmp_path, host, skill):
    monkeypatch.setattr(guidance.dotfiles_mode, "is_minimal", lambda: False)
    now = 1_000_000.0
    monkeypatch.setattr(post_apply_cache.time, "time", lambda: now)
    post_apply_cache.mark_external_refreshed(f"modern-web-guidance-{host}")
    resolved = []

    def unresolved(name, **_kwargs):
        resolved.append(name)

    monkeypatch.setattr(guidance.common, "resolve_executable", unresolved)
    monkeypatch.setattr(guidance.codex_runtime, "find_runtime_launcher", lambda: unresolved("codex"))
    monkeypatch.setattr(guidance.shutil, "which", unresolved)
    guidance.run(host, claude_common.PluginListing([], []))
    assert len(resolved) == 1

    (tmp_path / skill).mkdir(parents=True)
    (tmp_path / skill / "SKILL.md").write_text("verified", encoding="utf-8")
    if host != "antigravity":
        guidance.run(host, claude_common.PluginListing([], []))
        assert len(resolved) == 2
    resolved.clear()
    listing = claude_common.PluginListing([{"id": guidance.PLUGIN}], [{"name": "googlechrome"}])
    if host == "codex":
        (tmp_path / ".codex/config.toml").write_text(
            f'[marketplaces.googlechrome]\nsource_type = "git"\n[plugins."{guidance.PLUGIN}"]\nenabled = true\n',
            encoding="utf-8",
        )
    assert not guidance.run(host, listing)
    assert not resolved

    now += 24 * 60 * 60
    guidance.run(host, listing)
    assert len(resolved) == 1


def test_empty_home_variables_use_default_directories(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", "")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    calls = []

    def run_subprocess(args, **_kwargs):
        calls.append(args)

    monkeypatch.setattr(guidance.dotfiles_mode, "is_minimal", lambda: False)
    monkeypatch.setattr(guidance.common, "resolve_executable", lambda name, **_kwargs: Path(name))
    monkeypatch.setattr(guidance.common, "run_subprocess", run_subprocess)
    monkeypatch.setattr(guidance.post_apply_cache, "external_is_fresh", lambda _record: True)
    for home in (".codex", ".claude"):
        skill = tmp_path / home / "plugins/cache/googlechrome/modern-web-guidance/1/skills/modern-web-guidance/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.touch()
    (tmp_path / ".codex/config.toml").write_text(
        '[plugins."modern-web-guidance@googlechrome"]\n[marketplaces.googlechrome]\n', encoding="utf-8"
    )

    assert not guidance.run("codex")
    assert not guidance.run("claude", claude_common.PluginListing([{"id": guidance.PLUGIN}], [{"name": "googlechrome"}]))
    assert not calls
