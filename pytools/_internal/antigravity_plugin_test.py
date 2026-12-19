"""Antigravity 1.4.4の組込customizationsガイドに基づく配布・登録の結合試験。"""

import hashlib
import json
import os
import shlex
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from agent_toolkit._common import plugin_environment, task_documents

from pytools._internal import antigravity_plugin as subject
from pytools._internal.common import find_dotfiles_root

_CHECK_SKILL = Path("skills/check/SKILL.md")
_GUIDE = Path("skills/sample/references/guide.md")
_REVIEW_ROLE = f"{task_documents.ROLE_DOCUMENT_DIRECTORY}/review.subagent.md"


@pytest.fixture(name="source")
def _source(tmp_path: Path) -> Path:
    root = tmp_path / "空白を含む source"
    files = {
        ".claude-plugin/plugin.json": json.dumps({"name": "agent-toolkit", "version": "1.2.3", "description": "共通指針"}),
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
        "scripts/atk-hook": "# hook入口。\n",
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


@pytest.mark.windows
def test_sync_delivers_native_plugin_and_repairs_drift(source: Path) -> None:
    """root配置、全6イベント、MCP、常時ロードの規則を生成しないこと、および再同期を同時に確認する。"""
    target = source / "agent-toolkit-agy"
    # 従来のプラグイン同期処理が生成した常時ロードの規則は、同期が配布物の集合から外れたファイルとして消す。
    legacy_rules = target / "rules"
    legacy_rules.mkdir(parents=True)
    (legacy_rules / "AGENTS.md").write_text("旧い常時規範\n", encoding="utf-8")
    (legacy_rules / "AGENTS-02.md").write_text("---\ntrigger: always_on\n---\n\n旧い常時規範\n", encoding="utf-8")
    assert subject.sync(source)
    assert not legacy_rules.exists()
    assert json.loads((target / "plugin.json").read_text())["version"] == "1.2.3"
    # scripts/launch.pyが環境選択で必ず読む配布版のmanifestも保持する。
    assert (target / ".claude-plugin/plugin.json").read_bytes() == (
        source / "agent-toolkit/.claude-plugin/plugin.json"
    ).read_bytes()
    # 本番bootstrapと同じ環境選択を、依存の導入や起動なしで通す。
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
    # pyfltr: allow-comment 役割の担当がコマンドを実行し記録を保存できるよう、agyへ道具と実行方針を渡す。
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


def test_post_apply_preserves_other_registrations_and_updates(source: Path, tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    registry = home / ".gemini/config/plugins.json"
    registry.parent.mkdir(parents=True)
    original = {"entries": [{"path": "/other/plugins"}], "inherits": [{"path": "/team/plugins.json"}]}
    registry.write_text(json.dumps(original))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(subject.common, "find_dotfiles_root", lambda: source)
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
    unchanged = subject.run()
    assert not unchanged.changed and not unchanged.notices
    (source / "agent-toolkit" / _GUIDE).write_text("更新後のメイン指針")
    updated = subject.run()
    assert updated.changed and [notice.message for notice in updated.notices] == [subject.UPDATED_NOTICE]
    assert not updated.notices[0].warning
    assert (source / "agent-toolkit-agy" / _GUIDE).read_text() == "更新後のメイン指針"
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
    """原本の導入文書とライセンスを同梱し、再同期で更新を反映する。"""
    subject.sync(source, plugin_name)
    target = source / subject.plugin_directory(plugin_name)
    for name in ("README.md", "LICENSE"):
        original = source / plugin_name / name
        assert (target / name).read_bytes() == original.read_bytes()
        original.write_text(f"更新した{plugin_name}の{name}\n", encoding="utf-8")
    assert subject.sync(source, plugin_name)
    for name in ("README.md", "LICENSE"):
        assert (target / name).read_bytes() == (source / plugin_name / name).read_bytes()


def test_registration_upgrades_managed_entry_and_preserves_preferences(source: Path, tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    registry = home / ".gemini/config/plugins.json"
    registry.parent.mkdir(parents=True)
    original: dict[str, Any] = {
        "entries": [
            {"path": str(source), "include_only": ["team-.*"]},
            {"path": str(source), "include_only": ["agent-toolkit-agy"]},
        ],
        "inherits": [{"path": "/team/plugins.json"}],
        "custom": {"keep": True},
    }
    registry.write_text(json.dumps(original))
    config = registry.with_name("config.json")
    config.write_text('{"plugins":{"agent-toolkit-agy":{"enabled":false}}}')
    before = config.read_bytes()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(subject.common, "find_dotfiles_root", lambda: source)
    monkeypatch.setattr(subject.common, "resolve_executable", lambda _name: Path("agy"))
    assert subject.run().changed
    value = json.loads(registry.read_text())
    assert len(value["entries"]) == 2
    assert value["entries"][0] == original["entries"][0]
    assert value["entries"][1]["include_only"] == ["agent-toolkit-agy", "agent-basics-agy"]
    assert value["inherits"] == original["inherits"] and value["custom"] == original["custom"]
    assert config.read_bytes() == before
    assert not subject.run().changed


def test_standalone_registration_does_not_require_toolkit(source: Path, tmp_path: Path, monkeypatch) -> None:
    shutil.rmtree(source / "agent-toolkit")
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(subject.common, "find_dotfiles_root", lambda: source)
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
