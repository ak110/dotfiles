import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from agent_toolkit._common import plugin_environment, plugin_roots, task_documents
from agent_toolkit._testing import git_repository

from pytools._internal import antigravity_plugin as subject
from pytools._internal import (
    codex_plugin_manifests,
    install_opencode_toolkit,
    local_plugin_release,
    setup_agy_cli,
    setup_opencode_cli,
)
from pytools._internal.codex_plugin_manifests_test_helpers import manifest_root_fixture as manifest_root_fixture
from pytools._internal.common import find_dotfiles_root
from pytools._internal.warmup_agents_server_test_support import _publish_release

_CHECK_SKILL = Path("skills/check/SKILL.md")
_GUIDE = Path("skills/sample/references/guide.md")
_REVIEW_ROLE = f"{task_documents.ROLE_DOCUMENT_DIRECTORY}/review.subagent.md"


@pytest.mark.windows
@pytest.mark.usefixtures("own_process_tree")
def test_install_uses_one_published_revision(manifest_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = manifest_root
    monkeypatch.setattr(subject.common, "find_dotfiles_root", lambda: root)
    monkeypatch.setattr(setup_opencode_cli, "find_launcher", lambda: root / "opencode")
    monkeypatch.setattr(plugin_environment, "native_launcher", lambda: None)
    destination = root / "opencode"
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(destination))
    registry = Path.home() / ".gemini/config/plugins.json"
    for plugin in subject.PLUGIN_NAMES:
        skill = root / plugin / "skills/atk-mode/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: atk-mode\n---\nA\n")
    module = root / "agent-toolkit/agent_toolkit/version.py"
    module.parent.mkdir()
    (module.parent / "__init__.py").touch()
    module.write_text("VALUE = 'A'\n")
    entry = root / "agent-toolkit/scripts" / ("atk-hook.cmd" if os.name == "nt" else "atk-hook")
    entry.parent.mkdir()
    entry.write_text("import sys\nsys.path.insert(0, '..')\nfrom agent_toolkit.version import VALUE\nprint(VALUE)\n")
    published = git_repository.commit_all(root, "A")
    git_repository.run_git(root, "branch", "upstream")
    git_repository.run_git(root, "branch", "--set-upstream-to=upstream")
    skill = root / "agent-toolkit/skills/atk-mode/SKILL.md"
    skill.write_text("---\nname: atk-mode\n---\nB\n")
    module.write_text("VALUE = 'B'\n")
    git_repository.commit_all(root, "B")
    skill.write_text("編集中")
    module.write_text("編集中")

    assert codex_plugin_manifests.sync_install(root).held_commits == 1
    monkeypatch.setenv("LOCALAPPDATA", str(root / "local"))
    launcher = root / "local/agy/bin/agy.exe" if os.name == "nt" else Path.home() / ".local/bin/agy"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    with monkeypatch.context() as patch:
        patch.setenv("PATH", "")
        assert not subject.run().changed
        launcher.touch(mode=0o755)
        assert not setup_agy_cli.run().changed
        assert not subject.run().changed
    assert not install_opencode_toolkit.run().changed
    assert not registry.exists() and not destination.exists()

    def install(expected: str) -> Path:
        with monkeypatch.context() as patch:
            patch.setenv("PATH", "")
            assert subject.run().changed
        assert install_opencode_toolkit.run().changed
        (registration,) = json.loads(registry.read_text())["entries"]
        release = Path(registration["path"])
        assert release == codex_plugin_manifests.local_release(root)
        toolkit = release / "agent-toolkit-agy"
        assert plugin_roots.sibling_plugin_root("agent-basics", toolkit) == release / "agent-basics-agy"
        assert (toolkit / "skills/atk-mode/SKILL.md").read_text().splitlines()[-1] == expected
        assert (destination / "skills/agent-toolkit-atk-mode/SKILL.md").read_text().splitlines()[-1] == expected
        assert (release / "agent-toolkit").as_posix() in (destination / "agent-toolkit.md").read_text()
        command = json.loads((toolkit / "hooks.json").read_text())["agent-toolkit"]["SessionStart"][0]["command"]
        return Path(shlex.split(command, posix=os.name != "nt")[0].strip('"'))

    assert codex_plugin_manifests.sync_install(root, published_head=published).changed
    old = install("A")
    assert codex_plugin_manifests.sync_install(root).held_commits == 1
    assert not subject.run().changed and not install_opencode_toolkit.run().changed
    git_repository.run_git(root, "branch", "-f", "upstream", "HEAD")
    assert codex_plugin_manifests.sync_install(root).changed
    current = install("B")
    for script, value in ((old, "A"), (current, "B")):
        result = subprocess.run([sys.executable, "-I", str(script)], cwd=script.parent, check=True, capture_output=True)
        assert result.stdout.strip() == value.encode()


@pytest.mark.windows
@pytest.mark.usefixtures("own_process_tree")
def test_projection_change_publishes_before_registration(manifest_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subject.common, "find_dotfiles_root", lambda: manifest_root)
    monkeypatch.setattr(subject.common, "resolve_executable", lambda _name: Path("agy"))
    git_repository.commit_all(manifest_root, "initial")
    assert codex_plugin_manifests.sync_install(manifest_root).changed
    original = local_plugin_release.local_release(manifest_root)
    assert original is not None
    hooks = original / "agent-toolkit-agy/hooks.json"
    before = hooks.read_bytes()
    assert subject.run().changed
    monkeypatch.setattr(subject, "EVENTS", (*subject.EVENTS, "NewEvent"))
    assert not subject.run().changed
    assert hooks.read_bytes() == before
    assert codex_plugin_manifests.sync_install(manifest_root).changed
    updated = local_plugin_release.local_release(manifest_root)
    assert updated is not None and original != updated
    assert hooks.read_bytes() == before
    for name in subject.PLUGIN_NAMES:
        assert not subject.check_diagnostics(updated, name)
    assert "NewEvent" in json.loads((updated / "agent-toolkit-agy/hooks.json").read_bytes())["agent-toolkit"]
    outcome = subject.run()
    assert outcome.changed and [notice.message for notice in outcome.notices] == [subject.UPDATED_NOTICE]
    assert not outcome.notices[0].warning
    assert not codex_plugin_manifests.sync_install(manifest_root).changed


@pytest.fixture(name="source")
def _source(tmp_path: Path) -> Path:
    root = _publish_release(tmp_path / "空白を含む source").parent
    files = {
        ".claude-plugin/plugin.json": json.dumps(
            {"name": "agent-toolkit", "version": "1.2.3", "description": "共通指針", "types": "./hooks/state.d.ts"}
        ),
        ".mcp.json": json.dumps(
            {
                "mcpServers": {
                    "agents_server": {
                        "command": "uv",
                        "args": ["${CLAUDE_PLUGIN_ROOT}/scripts/launch.py", "agent_toolkit/agents_server_mcp.py"],
                    },
                    "claude_only": {"command": "private"},
                }
            }
        ),
        "share/rules/common/01-agent.md": "共通規範を守る。\n" * 1100,
        _CHECK_SKILL.as_posix(): "---\nname: check\ndescription: 検査する\n---\n${CLAUDE_PLUGIN_ROOT}/scripts/check.py\n",
        "agents/worker.md": "---\nname: worker\ndescription: 作業を行う\n---\n作業する。\n",
        _GUIDE.as_posix(): "メインの指針。\n",
        "share/execute.subagent.md": "---\nrequired_inputs: [対象]\n---\n担当の入力を受け取って実装する。\n",
        _REVIEW_ROLE: "---\nrequired_inputs: [対象]\n---\n担当の入力を受け取って確かめる。\n",
        "skills/long/SKILL.md": "---\r\nname: long\r\ndescription: 長い工程を実行する\r\n---\r\n" + "全文を読む。\r\n" * 2000,
        "agent_toolkit/hook.py": "print('{}')\n",
        "agent_toolkit/hook_test.py": "# 配布しない試験。\n",
        "hooks/hooks.codex.json": '{"hooks":{"PostToolUse":[]}}\n',
        "scripts/atk-hook": "# フック入口。\n",
        "scripts/atk-hook.cmd": "@exit /b 0\r\n",
        "scripts/launch.py": "# MCP入口。\n",
        "scripts/launch.py.lock": "version = 1\n",
        "pyproject.toml": "[project]\nname = 'stale'\n",
        "uv.lock": "version = 1\n",
        "README.md": "# toolkit\n\n[ライセンス](LICENSE)\n",
        "LICENSE": "MIT toolkit\n",
    }
    for relative, content in files.items():
        path = root / "agent-toolkit" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="")
    basics = root / "agent-basics"
    (basics / ".claude-plugin").mkdir(parents=True)
    (basics / ".claude-plugin/plugin.json").write_text(
        json.dumps(
            {
                "name": "agent-basics",
                "version": "4.5.6",
                "description": "品質基準",
            }
        )
    )
    (basics / "skills/bugfix/references").mkdir(parents=True)
    (basics / "skills/bugfix/SKILL.md").write_text(
        "---\nname: bugfix\ndescription: 品質の問題を直す\n---\n" + "品質基準の全文を保持する。\n" * 1000,
    )
    (basics / "skills/bugfix/references/reason.md").write_text("判断の根拠。\n")
    (basics / "README.md").write_text("# basics\n\n[ライセンス](LICENSE)\n", encoding="utf-8")
    (basics / "LICENSE").write_text("MIT basics\n", encoding="utf-8")
    return root


@pytest.fixture
def projected(source: Path) -> None:
    for name in subject.PLUGIN_NAMES:
        subject.sync(source, name)


@pytest.mark.windows
@pytest.mark.usefixtures("own_process_tree", "projected")
def test_failed_registrations_keep_only_the_registered_release(source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checkout = source.parents[2]
    monkeypatch.setattr(subject.common, "find_dotfiles_root", lambda: checkout)
    monkeypatch.setattr(subject.common, "resolve_executable", lambda _name: Path("agy"))
    assert subject.run().changed
    registry = Path.home() / ".gemini/config/plugins.json"
    original = registry.read_bytes()

    def publish(version: str) -> Path:
        root = _publish_release(checkout, version).parent
        for plugin in subject.PLUGIN_NAMES:
            shutil.copytree(source / plugin, root / plugin, dirs_exist_ok=True)
            subject.sync(root, plugin)
        local_plugin_release._remove_unused_releases(root.parent.parent, root)  # noqa: SLF001
        return root

    with monkeypatch.context() as patch:
        patch.setattr(subject.common, "write_settings_hybrid", lambda *_args, **_kwargs: False)
        for name in ("failed1", "failed2"):
            publish(name)
            with pytest.raises(OSError, match="登録"):
                subject.run()
            assert registry.read_bytes() == original
    interrupted = publish("interrupted")
    assert source.is_dir()
    assert not any(source.parent.glob("failed*"))
    write = subject.common.write_settings_hybrid

    def stop_after_write(*args: Any, **kwargs: Any) -> bool:
        assert write(*args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(subject.common, "write_settings_hybrid", stop_after_write)
        subject.run()
    recovered = publish("recovered")
    assert Path(json.loads(registry.read_text())["entries"][0]["path"]) == interrupted
    assert (interrupted / "agent-toolkit-agy/hooks.json").is_file()
    assert subject.run().changed
    local_plugin_release._remove_unused_releases(source.parent.parent, recovered)  # noqa: SLF001
    assert not interrupted.exists() and not source.exists()


@pytest.mark.windows
def test_sync_delivers_native_plugin_and_repairs_drift(source: Path) -> None:
    target = source / "agent-toolkit-agy"
    legacy_rules = target / "rules"
    legacy_rules.mkdir(parents=True)
    (legacy_rules / "AGENTS.md").write_text("旧い常時規範\n", encoding="utf-8")
    (legacy_rules / "AGENTS-02.md").write_text("---\ntrigger: always_on\n---\n\n旧い常時規範\n", encoding="utf-8")
    assert subject.sync(source)
    assert not legacy_rules.exists()
    assert json.loads((target / "plugin.json").read_text())["version"] == "1.2.3"
    assert json.loads((target / ".claude-plugin/plugin.json").read_text(encoding="utf-8")) == {
        "name": "agent-toolkit",
        "version": "1.2.3",
        "description": "共通指針",
    }
    runtime = source / "runtime-data"
    environment = plugin_environment.launch_environment(target, {plugin_environment.RUNTIME_DATA_ENV: str(runtime)})
    assert Path(environment["UV_PROJECT_ENVIRONMENT"]).is_relative_to(runtime)
    assert not (target / ".venv").exists()
    events = json.loads((target / "hooks.json").read_text())["agent-toolkit"]
    codex_hooks = Path("hooks/hooks.codex.json")
    assert (target / codex_hooks).read_bytes() == (source / "agent-toolkit" / codex_hooks).read_bytes()
    assert set(events) == {"SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "PostInvocation", "Stop"}
    for event, groups in events.items():
        handler = groups[0]["hooks"][0] if event in {"PreToolUse", "PostToolUse"} else groups[0]
        arguments = shlex.split(handler["command"], posix=os.name != "nt")
        if os.name == "nt":
            arguments[0] = arguments[0].removeprefix('"').removesuffix('"')
        entry = target / ("scripts/atk-hook.cmd" if os.name == "nt" else "scripts/atk-hook")
        assert arguments == [str(entry), "antigravity", event]
        assert entry.is_file()
        assert "${" not in handler["command"]
    mcp = json.loads((target / "mcp_config.json").read_text())["mcpServers"]
    assert set(mcp) == {"agents_server"}
    assert Path(mcp["agents_server"]["args"][0]) == target / "scripts/launch.py"
    assert (target / "agents/worker.md").is_file()
    assert not (target / "agents/execute.md").exists()
    review_definition = (target / "agents/review.md").read_text()
    assert str(target / _REVIEW_ROLE) in review_definition
    frontmatter = yaml.safe_load(review_definition.split("---\n")[1])
    assert frontmatter["tools"] == ["read_file", "write_file", "edit_file", "run_command", "send_message"]
    assert frontmatter["commandExecutionPolicy"] == "auto"
    assert subject.ROLE_DOCUMENT_DIRECTORY == task_documents.ROLE_DOCUMENT_DIRECTORY
    assert (target / "skills/long/SKILL.md").stat().st_size < 24_000
    assert (target / "skills/long/references/antigravity-full-instructions.md").read_text() == "全文を読む。\n" * 2000
    assert (target / _GUIDE).is_file()
    assert not (target / "share").exists()
    assert (target / "scripts/launch.py.lock").is_file()
    assert not (target / "pyproject.toml").exists()
    assert not (target / "uv.lock").exists()
    assert not (target / "agent_toolkit/hook_test.py").exists()
    fingerprints = json.loads((target / subject.PROJECTION_MANIFEST).read_text(encoding="utf-8"))
    assert fingerprints["root"] == target.name
    assert fingerprints["files"][_CHECK_SKILL.as_posix()] == hashlib.sha256((target / _CHECK_SKILL).read_bytes()).hexdigest()
    assert subject.PROJECTION_MANIFEST.as_posix() not in fingerprints["files"]
    assert not subject.check_diagnostics(source)
    assert not subject.sync(source)
    stale = target / "skills/obsolete/SKILL.md"
    stale.parent.mkdir(parents=True)
    stale.write_text("古い定義")
    (source / "agent-toolkit" / _CHECK_SKILL).write_text("新しい定義")
    assert subject.check_diagnostics(source)
    assert subject.sync(source)
    assert not stale.parent.exists()
    assert (target / _CHECK_SKILL).read_text() == "新しい定義"


@pytest.mark.usefixtures("projected")
def test_post_apply_preserves_other_registrations_and_updates(source: Path, tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    registry = home / ".gemini/config/plugins.json"
    registry.parent.mkdir(parents=True)
    original = {"entries": [{"path": "/other/plugins"}], "inherits": [{"path": "/team/plugins.json"}]}
    registry.write_text(json.dumps(original))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(subject.common, "find_dotfiles_root", lambda: source.parents[2])
    monkeypatch.setattr(subject.common, "resolve_executable", lambda _name: Path("agy"))
    assert subject.run().changed
    registered = json.loads(registry.read_text())
    assert registered["entries"][0] == original["entries"][0]
    assert registered["inherits"] == original["inherits"]
    assert registered["entries"][1] == {
        "path": str(source),
        "include_only": ["agent-toolkit-agy", "agent-basics-agy"],
    }
    cache = source / "agent-toolkit-agy/agent_toolkit/__pycache__"
    cache.mkdir()
    (cache / "hook.cpython-315.pyc").write_bytes(b"runtime cache")
    assert not subject.check_diagnostics(source)
    unchanged = subject.run()
    assert not unchanged.changed and not unchanged.notices
    assert (cache / "hook.cpython-315.pyc").read_bytes() == b"runtime cache"
    assert len(json.loads(registry.read_text())["entries"]) == 2


def test_basics_standalone_keeps_full_body_and_namespace(source: Path) -> None:
    shutil.rmtree(source / "agent-toolkit")
    original = (source / "agent-basics/skills/bugfix/SKILL.md").read_text()
    assert subject.sync(source, "agent-basics")
    target = source / "agent-basics-agy"
    manifest = json.loads((target / "plugin.json").read_text())
    assert manifest["name"] == "agent-basics" and manifest["version"] == "4.5.6"
    entry = (target / "skills/bugfix/SKILL.md").read_text()
    body = (target / "skills/bugfix/references/antigravity-full-instructions.md").read_text()
    assert len(entry.encode()) <= 24_000
    metadata, expected_body = original[4:].split("\n---\n", 1)
    assert entry.startswith(f"---\n{metadata}\n---\n")
    assert "Codex" not in entry and "セル" not in entry
    assert body == expected_body
    assert str(target / "skills/bugfix/references/antigravity-full-instructions.md") in entry
    assert str(target / "skills/bugfix") in entry
    assert (target / "skills/bugfix/references/reason.md").read_text() == "判断の根拠。\n"
    assert not (target / "hooks.json").exists()
    assert not (target / "mcp_config.json").exists()
    assert not subject.check_diagnostics(source, "agent-basics")
    assert not subject.sync(source, "agent-basics")


@pytest.mark.parametrize("plugin_name", ["agent-toolkit", "agent-basics"])
def test_sync_includes_readme_and_license(source: Path, plugin_name: str) -> None:
    subject.sync(source, plugin_name)
    target = source / subject.plugin_directory(plugin_name)
    for name in ("README.md", "LICENSE"):
        original = source / plugin_name / name
        assert (target / name).read_bytes() == original.read_bytes()
        original.write_text(f"更新した{plugin_name}の{name}\n", encoding="utf-8")
    assert subject.sync(source, plugin_name)
    for name in ("README.md", "LICENSE"):
        assert (target / name).read_bytes() == (source / plugin_name / name).read_bytes()


@pytest.mark.parametrize("platform", ["linux", "win32"])
@pytest.mark.usefixtures("projected")
def test_registration_upgrades_managed_entry_and_preserves_preferences(
    source: Path, tmp_path: Path, monkeypatch, platform: str
) -> None:
    home = tmp_path / "home"
    registry = home / ".gemini/config/plugins.json"
    registry.parent.mkdir(parents=True)
    original: dict[str, Any] = {
        "entries": [
            {"path": str(source), "include_only": ["team-.*"]},
            {"path": str(source.parents[2]), "include_only": ["agent-toolkit-agy"]},
        ],
        "inherits": [{"path": "/team/plugins.json"}],
        "custom": {"keep": True},
    }
    registry.write_text(json.dumps(original))
    config = registry.with_name("config.json")
    config.write_text('{"plugins":{"agent-toolkit-agy":{"enabled":false}}}')
    before = config.read_bytes()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(subject.common, "find_dotfiles_root", lambda: source.parents[2])
    monkeypatch.setattr(setup_agy_cli, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "local"))
    monkeypatch.setenv("PATH", "")
    assert not subject.run().changed
    assert json.loads(registry.read_text()) == original
    launcher = home / ("local/agy/bin/agy.exe" if platform == "win32" else ".local/bin/agy")
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.touch(mode=0o755)
    assert not setup_agy_cli.run().changed
    assert subject.run().changed
    value = json.loads(registry.read_text())
    assert len(value["entries"]) == 2
    assert value["entries"][0] == original["entries"][0]
    assert value["entries"][1]["path"] == str(source)
    assert value["entries"][1]["include_only"] == ["agent-toolkit-agy", "agent-basics-agy"]
    assert value["inherits"] == original["inherits"] and value["custom"] == original["custom"]
    assert config.read_bytes() == before
    assert not subject.run().changed


def test_standalone_registration_does_not_require_toolkit(source: Path, tmp_path: Path, monkeypatch) -> None:
    shutil.rmtree(source / "agent-toolkit")
    subject.sync(source, "agent-basics")
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(subject.common, "find_dotfiles_root", lambda: source.parents[2])
    monkeypatch.setattr(subject.common, "resolve_executable", lambda _name: Path("agy"))
    assert subject.run(("agent-basics",)).changed
    value = json.loads((home / ".gemini/config/plugins.json").read_text())
    assert value["entries"] == [{"path": str(source), "include_only": ["agent-basics-agy"]}]


def test_agent_toolkit_projection_keeps_the_runtime_output_policy() -> None:
    root = find_dotfiles_root()
    assert root is not None
    relative = Path("agent_toolkit/_common/output-policy.ts")
    projected = subject.outputs(root)
    assert projected[relative][0] == (root / "agent-toolkit" / relative).read_bytes()


@pytest.mark.parametrize("plugin", subject.PLUGIN_NAMES)
def test_reading_ranges_cover_projected_skills(plugin: str) -> None:
    root = find_dotfiles_root()
    assert root is not None
    projected = subject.outputs(root, plugin)
    checked = 0
    for path, (body, _) in projected.items():
        if path.name != "antigravity-full-instructions.md":
            continue
        entry = projected[path.parent.parent / "SKILL.md"][0]
        assert len(entry) <= subject.RULE_FILE_BYTES
        lines = body.splitlines(keepends=True)
        ranges = entry.decode().split("行範囲（両端を含む）: ")[1].splitlines()[0]
        cursor = 1
        parts = []
        for bounds in ranges.split("、"):
            start, end = map(int, bounds.split("-"))
            assert cursor == start <= end <= len(lines)
            part = b"".join(lines[start - 1 : end])
            assert len(part) <= subject.RULE_FILE_BYTES
            parts.append(part)
            cursor = end + 1
        assert b"".join(parts) == body
        checked += 1
    skills = (root / plugin / "skills").glob("*/SKILL.md")
    assert checked or all(len(path.read_bytes()) <= subject.RULE_FILE_BYTES for path in skills)


def test_reading_ranges_count_utf8_and_final_line(source: Path) -> None:
    assert subject._reading_ranges("あ" * 7999 + "ab\n末尾") == "1-1、2-2"
    assert subject._reading_ranges("あ" * 7998 + "ab\n末") == "1-2"
    assert "行範囲" not in subject.outputs(source)[_CHECK_SKILL][0].decode()
