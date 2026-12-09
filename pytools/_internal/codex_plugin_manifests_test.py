# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
"""codex_plugin_manifestsの基本動作の試験。"""

# pylint: disable=protected-access

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from agent_toolkit._atk import config as toolkit_config
from agent_toolkit._common import mcp_environment, plugin_environment

from pytools._internal import claude_plugin_references, local_plugin_release
from pytools._internal import codex_plugin_manifests as subject
from pytools._internal.codex_plugin_manifests_test_helpers import _CODEX_HOOK_PREFIX, _basics_plugin_data, _plugin_data
from pytools._internal.codex_plugin_manifests_test_helpers import _proxy_endpoint as _proxy_endpoint
from pytools._internal.codex_plugin_manifests_test_helpers import manifest_root_fixture as manifest_root_fixture

pytestmark = pytest.mark.usefixtures("own_process_tree")


def test_worktree_and_install_catalogs_have_distinct_names(manifest_root: Path) -> None:
    assert subject.sync(manifest_root, for_install=True)
    installed = subject.local_marketplace(manifest_root) / subject.MARKETPLACE_TARGET
    installed_before = installed.read_bytes()
    subject.sync(manifest_root)
    development = json.loads((manifest_root / subject.MARKETPLACE_TARGET).read_text(encoding="utf-8"))
    official = json.loads(installed_before)
    assert development["name"] == "ak110-dotfiles-development"
    assert official["name"] == "ak110-dotfiles"
    release = subject.local_release(manifest_root)
    assert release is not None
    prefix = "./" + release.relative_to(subject.local_marketplace(manifest_root)).as_posix() + "/"
    for item in official["plugins"]:
        item["source"]["path"] = "./" + item["source"]["path"].removeprefix(prefix)
    assert development["plugins"] == official["plugins"]
    assert installed.read_bytes() == installed_before
    assert not subject.check_diagnostics(manifest_root)


def test_local_marketplace_uses_native_launcher(manifest_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = manifest_root / "user bin" / "atk-launcher"
    monkeypatch.setattr(plugin_environment, "native_launcher", lambda: launcher)
    assert subject.sync(manifest_root, for_install=True)
    local = _release(manifest_root)
    claude = json.loads((local / subject.MCP_SOURCE).read_text(encoding="utf-8"))["mcpServers"]["agents_server"]
    assert claude["command"] == str(launcher)
    assert claude["args"] == ["${CLAUDE_PLUGIN_ROOT}", "agent_toolkit/agents_server_mcp.py"]
    codex_path = local / subject.CODEX_PLUGIN_ROOT_TARGET / ".mcp.codex.json"
    codex = json.loads(codex_path.read_text(encoding="utf-8"))["mcpServers"]["agents_server"]
    assert codex["command"] == str(launcher)
    assert codex["args"] == [".", "agent_toolkit/agents_server_mcp.py"]
    assert codex["cwd"] == "./"
    hooks_path = local / subject.CODEX_PLUGIN_ROOT_TARGET / subject.HOOKS_TARGET.relative_to("agent-toolkit")
    hooks = json.loads(hooks_path.read_text(encoding="utf-8"))["hooks"]
    assert "--codex-root --hook agent_toolkit/hook.py" in hooks["SessionStart"][0]["hooks"][0]["command"]


def test_local_develop_marketplace_uses_commit_count_without_modifying_release_manifest(manifest_root: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.com", *args],
            cwd=manifest_root,
            check=True,
            capture_output=True,
        )

    def version(path: Path) -> str:
        return json.loads(path.read_text(encoding="utf-8"))["version"]

    git("symbolic-ref", "HEAD", "refs/heads/develop")
    git("add", ".")
    git("commit", "-m", "初回")
    assert subject.sync(manifest_root, for_install=True)
    local = _release(manifest_root)
    for path in (subject.PLUGIN_SOURCE, subject.CODEX_PLUGIN_ROOT_TARGET / ".codex-plugin/plugin.json"):
        assert version(local / path) == "1.2.3.1"
    for path in (subject.BASICS_PLUGIN_SOURCE, subject.BASICS_PLUGIN_TARGET, subject.BASICS_AGENT_PLUGIN_TARGET):
        assert version(local / path) == "1.0.0.1"
    assert version(manifest_root / subject.PLUGIN_SOURCE) == "1.2.3"
    assert version(manifest_root / subject.BASICS_PLUGIN_TARGET) == "1.0.0"
    codex_mcp = json.loads((local / subject.CODEX_PLUGIN_ROOT_TARGET / ".mcp.codex.json").read_text(encoding="utf-8"))
    assert codex_mcp["mcpServers"]["agents_server"]["args"][:3] == [
        "run",
        "--cache-dir",
        str(plugin_environment.launch_uv_cache()),
    ]
    assert not subject.sync(manifest_root, for_install=True)

    changed = Path("agent-toolkit/marker.txt")
    (manifest_root / changed).write_text("新しい配布物", encoding="utf-8")
    git("add", str(changed))
    git("commit", "-m", "版数を変えずに更新")
    assert subject.sync(manifest_root, for_install=True)
    local = _release(manifest_root)
    assert version(local / subject.PLUGIN_SOURCE) == "1.2.3.2"
    assert version(local / subject.CODEX_PLUGIN_ROOT_TARGET / ".codex-plugin/plugin.json") == "1.2.3.2"
    assert (local / subject.CODEX_PLUGIN_ROOT_TARGET / "marker.txt").read_text(encoding="utf-8") == "新しい配布物"

    git("branch", "-m", "master")
    assert subject.sync(manifest_root, for_install=True)
    local = _release(manifest_root)
    assert version(local / subject.PLUGIN_SOURCE) == "1.2.3"
    assert version(local / subject.CODEX_PLUGIN_ROOT_TARGET / ".codex-plugin/plugin.json") == "1.2.3"


def test_failed_release_keeps_previous_release_published(manifest_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert subject.sync(manifest_root, for_install=True)
    published = _release(manifest_root)
    marker = manifest_root / "agent-toolkit/marker.txt"
    marker.write_text("新しい配布物", encoding="utf-8")
    write_bytes = Path.write_bytes

    def fail_marker(path: Path, data: bytes) -> int:
        if path.name == marker.name:
            raise OSError("書き込みに失敗")
        return write_bytes(path, data)

    with monkeypatch.context() as context:
        context.setattr(Path, "write_bytes", fail_marker)
        with pytest.raises(OSError, match="書き込みに失敗"):
            subject.sync(manifest_root, for_install=True)
    assert _release(manifest_root) == published
    assert not (published / subject.CODEX_PLUGIN_ROOT_TARGET / marker.name).exists()
    assert [path.name for path in published.parent.iterdir()] == [published.name]

    assert subject.sync(manifest_root, for_install=True)
    local = _release(manifest_root)
    assert (local / subject.CODEX_PLUGIN_ROOT_TARGET / marker.name).read_text(encoding="utf-8") == "新しい配布物"


@pytest.mark.windows
def test_published_release_is_never_rewritten(manifest_root: Path) -> None:
    assert subject.sync(manifest_root, for_install=True)
    first = _release(manifest_root)
    before = _tree(first)
    module = manifest_root / "agent-toolkit/agent_toolkit/new_module.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("VALUE = 1\n", encoding="utf-8")
    (manifest_root / "agent-toolkit/marker.txt").write_text("更新後\n", encoding="utf-8")

    assert subject.sync(manifest_root, for_install=True)
    second = _release(manifest_root)
    assert second != first
    assert _tree(first) == before
    assert (second / "agent-toolkit/agent_toolkit/new_module.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (second / subject.CODEX_PLUGIN_ROOT_TARGET / "agent_toolkit/new_module.py").is_file()
    assert not subject.sync(manifest_root, for_install=True)

    module.unlink()
    (manifest_root / "agent-toolkit/marker.txt").unlink()
    assert subject.sync(manifest_root, for_install=True)
    assert _release(manifest_root) == first
    assert _tree(first) == before


def test_replaced_release_is_kept_while_claude_or_referencing_process_runs(
    manifest_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    local = manifest_root / subject.LOCAL_MARKETPLACE
    legacy = local / "agent-toolkit"
    (legacy / "agent_toolkit").mkdir(parents=True)
    (legacy / "agent_toolkit/hook.py").write_text("# 旧形式の配布物\n", encoding="utf-8")
    retention = subject.LOCAL_RELEASE_RETENTION.total_seconds()
    switched = time.time()
    first = _publish_at(manifest_root, monkeypatch, switched)
    (manifest_root / "agent-toolkit/marker.txt").write_text("更新後\n", encoding="utf-8")
    second = _publish_at(manifest_root, monkeypatch, switched)
    staging = second.parent / ".staging-interrupted"
    staging.mkdir()

    assert _publish_at(manifest_root, monkeypatch, switched + retention - 60) == second
    assert first.is_dir() and legacy.is_dir()
    assert not staging.exists()

    expired = switched + retention + 60
    claude = tmp_path / "bin/claude"
    claude.parent.mkdir()
    claude.symlink_to(sys.executable)
    # 旧版で始まりMCPサーバーが止まった会話と、旧版のパスを起動引数に持つプロセスを置く。  pyfltr: allow-comment
    session = _waiting_process([str(claude)])
    user = _waiting_process([sys.executable, str(first / "agent-toolkit"), str(legacy)])
    _scan_only(monkeypatch, {session.pid, user.pid})
    try:
        _publish_at(manifest_root, monkeypatch, expired)
        assert first.is_dir() and legacy.is_dir()
        _stop(user)
        _publish_at(manifest_root, monkeypatch, expired)
        assert first.is_dir() and legacy.is_dir()
    finally:
        _stop(user)
        _stop(session)
    unknown = claude_plugin_references.ReferencingProcess(1, "不明 (pid 1)", claude=True, values=(), complete=False)
    with monkeypatch.context() as patch:
        patch.setattr(claude_plugin_references, "scan", lambda: (unknown,))
        _publish_at(manifest_root, monkeypatch, expired)
    assert first.is_dir() and legacy.is_dir()

    _publish_at(manifest_root, monkeypatch, expired)
    assert not first.exists() and not legacy.exists()
    assert [path.name for path in second.parent.iterdir() if not path.name.startswith(".")] == [second.name]
    assert _release(manifest_root) == second


def test_release_without_retirement_record_is_never_collected(manifest_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _scan_only(monkeypatch, set())
    retention = subject.LOCAL_RELEASE_RETENTION.total_seconds()
    started = time.time()
    first = _publish_at(manifest_root, monkeypatch, started)
    (manifest_root / "agent-toolkit/marker.txt").write_text("中断した更新\n", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(subject.common, "atomic_write_bytes", lambda *_args, **_kwargs: False)
        with pytest.raises(OSError, match="marketplace"):
            subject.sync(manifest_root, for_install=True)
    assert _release(manifest_root) == first
    (unpublished,) = (path for path in first.parent.iterdir() if path != first)

    (manifest_root / "agent-toolkit/marker.txt").write_text("再開した更新\n", encoding="utf-8")
    switched = started + retention + 120
    third = _publish_at(manifest_root, monkeypatch, switched)
    assert first.is_dir() and unpublished.is_dir()

    assert _publish_at(manifest_root, monkeypatch, switched + retention + 60) == third
    assert not first.exists() and unpublished.is_dir()


def test_rolled_back_release_is_kept_after_interrupted_switches(manifest_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _scan_only(monkeypatch, set())
    retention = subject.LOCAL_RELEASE_RETENTION.total_seconds()
    started = time.time()
    marker = manifest_root / "agent-toolkit/marker.txt"
    first = _publish_at(manifest_root, monkeypatch, started)
    marker.write_text("更新後\n", encoding="utf-8")
    _publish_at(manifest_root, monkeypatch, started)

    rolled_back = started + retention + 60
    for content in (None, "次の更新\n"):
        if content is None:
            marker.unlink()
        else:
            marker.write_text(content, encoding="utf-8")
        with monkeypatch.context() as patch:
            patch.setattr(local_plugin_release.time, "time", lambda: rolled_back)
            patch.setattr(local_plugin_release, "_record_retirement", _interrupt)
            with pytest.raises(OSError, match="中断"):
                subject.sync(manifest_root, for_install=True)
        assert (_release(manifest_root) == first) == (content is None)

    third = _publish_at(manifest_root, monkeypatch, rolled_back + 60)
    assert third != first
    assert first.is_dir()


def _interrupt(*_args: object) -> None:
    raise OSError("切り替えの直後に中断")


def _waiting_process(command: list[str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen([*command[:1], "-c", "import sys; sys.stdin.read()", *command[1:]], stdin=subprocess.PIPE)  # noqa: S603


def _stop(process: subprocess.Popen[bytes]) -> None:
    if process.stdin is not None and not process.stdin.closed:
        process.stdin.close()
    process.wait(timeout=30)


def _scan_only(monkeypatch: pytest.MonkeyPatch, pids: set[int]) -> None:
    # 試験を実行するホストの会話を除き、試験が起動したプロセスだけを走査結果に残す。  pyfltr: allow-comment
    scan = claude_plugin_references.scan
    monkeypatch.setattr(claude_plugin_references, "scan", lambda: tuple(item for item in scan() if item.pid in pids))


def _publish_at(root: Path, monkeypatch: pytest.MonkeyPatch, moment: float) -> Path:
    monkeypatch.setattr(local_plugin_release.time, "time", lambda: moment)
    subject.sync(root, for_install=True)
    return _release(root)


def _release(root: Path) -> Path:
    release = subject.local_release(root)
    assert release is not None
    return release


def _tree(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def test_basics_outputs_are_generated_without_claude_dependencies(manifest_root: Path) -> None:
    """basicsはskillsだけを持つAgent Plugins/Codex manifestへ投影する。"""
    basics = _basics_plugin_data()
    (manifest_root / subject.BASICS_PLUGIN_SOURCE).parent.mkdir(parents=True, exist_ok=True)
    (manifest_root / subject.BASICS_PLUGIN_SOURCE).write_text(json.dumps(basics), encoding="utf-8")
    marketplace_path = manifest_root / subject.MARKETPLACE_SOURCE
    marketplace = json.loads(marketplace_path.read_text(encoding="utf-8"))
    marketplace["plugins"][1] = {**basics, "source": "./agent-basics"}
    marketplace_path.write_text(json.dumps(marketplace), encoding="utf-8")
    skills = manifest_root / "agent-basics/skills/writing-standards"
    skills.mkdir(parents=True, exist_ok=True)
    (skills / "SKILL.md").write_text("# writing\n", encoding="utf-8")
    subject.sync(manifest_root)

    agent = json.loads((manifest_root / subject.BASICS_AGENT_PLUGIN_TARGET).read_text(encoding="utf-8"))
    codex = json.loads((manifest_root / subject.BASICS_PLUGIN_TARGET).read_text(encoding="utf-8"))
    assert agent == {"$schema": subject.AGENT_PLUGIN_SCHEMA, **basics}
    assert codex["skills"] == "./skills/"
    assert "dependencies" not in agent
    assert "hooks" not in codex
    assert "mcpServers" not in codex
    marketplace = json.loads((manifest_root / subject.MARKETPLACE_TARGET).read_text(encoding="utf-8"))
    assert marketplace["plugins"][0]["source"] == {"source": "local", "path": "./agent-basics"}


def test_sync_is_deterministic(manifest_root: Path) -> None:
    assert subject.sync(manifest_root) is True
    assert subject.sync(manifest_root) is False
    generated = json.loads((manifest_root / subject.PLUGIN_TARGET).read_text(encoding="utf-8"))
    for key, value in _plugin_data().items():
        assert generated[key] == value
    assert generated["hooks"] == "./hooks/hooks.codex.json"
    marketplace = json.loads((manifest_root / subject.MARKETPLACE_TARGET).read_text(encoding="utf-8"))
    assert marketplace["plugins"][1]["source"] == {"source": "local", "path": "./agent-toolkit-codex"}
    codex_root = manifest_root / subject.CODEX_PLUGIN_ROOT_TARGET
    assert (codex_root / "GENERATED.md").read_text(encoding="utf-8") == subject.CODEX_ROOT_NOTICE
    assert not (codex_root / ".ruff_cache").exists()
    assert not (codex_root / "plugin.json").exists()
    assert not (codex_root / "mcp.json").exists()
    for relative in (Path(".codex-plugin/plugin.json"), Path(".mcp.codex.json")):
        projected = codex_root / relative
        assert projected.is_file()
        assert not projected.is_symlink()
        assert projected.read_text(encoding="utf-8") == (manifest_root / "agent-toolkit" / relative).read_text(encoding="utf-8")
    portable_hooks = json.loads((manifest_root / subject.HOOKS_TARGET).read_text(encoding="utf-8"))["hooks"]
    local_hooks = json.loads((codex_root / "hooks/hooks.codex.json").read_text(encoding="utf-8"))["hooks"]
    portable_commands = [hook["command"] for groups in portable_hooks.values() for group in groups for hook in group["hooks"]]
    local_commands = [hook["command"] for groups in local_hooks.values() for group in groups for hook in group["hooks"]]
    assert all(command.startswith(_CODEX_HOOK_PREFIX) for command in portable_commands)
    assert {command.removeprefix("atk-hook ") for command in local_commands} == {
        command.removesuffix(subject.HOOK_FAILURE_SUFFIX).rsplit(" ", maxsplit=1)[-1] for command in portable_commands
    }
    for hooks in (portable_hooks, local_hooks):
        handlers = [hook for groups in hooks.values() for group in groups for hook in group["hooks"]]
        assert handlers
        assert all(hook.get("onFailure") == "continue" for hook in handlers)
    agent_plugin_text = (manifest_root / subject.AGENT_PLUGIN_TARGET).read_text(encoding="utf-8")
    agent_plugin = json.loads(agent_plugin_text)
    assert agent_plugin == {"$schema": subject.AGENT_PLUGIN_SCHEMA, **_plugin_data()}
    assert agent_plugin_text.endswith("\n")
    codex_mcp_text = (manifest_root / subject.MCP_CODEX_TARGET).read_text(encoding="utf-8")
    agent_mcp_text = (manifest_root / subject.AGENT_MCP_TARGET).read_text(encoding="utf-8")
    expected_mcp: dict[str, Any] = {
        "$schema": subject.AGENT_MCP_SCHEMA,
        "mcpServers": {
            "agents_server": {
                "type": "stdio",
                "command": "${PLUGIN_ROOT}/bin/agents-server",
                "args": ["--script", "${PLUGIN_ROOT}/scripts/agents_server_mcp.py"],
                "env": {"SCRIPT_ROOT": "${PLUGIN_ROOT}/data"},
                "cwd": "${PLUGIN_ROOT}/workspace",
            },
        },
    }
    expected_codex_mcp = {
        **expected_mcp,
        "mcpServers": {
            "agents_server": {
                "type": "stdio",
                "command": "uv",
                "args": [
                    "run",
                    "--no-cache",
                    "--no-config",
                    "--no-project",
                    "--python",
                    "3.15",
                    "python",
                    "scripts/launch.py",
                    "agent_toolkit/agents_server_mcp.py",
                ],
                "cwd": "./",
                "env_vars": list(
                    mcp_environment.environment_variable_names(toolkit_config.config_environment_variable_names())
                ),
            },
        },
    }
    assert json.loads(codex_mcp_text) == expected_codex_mcp
    assert json.loads(agent_mcp_text) == expected_mcp
    assert codex_mcp_text.endswith("\n")
    assert agent_mcp_text.endswith("\n")
    generated_hooks = json.loads((manifest_root / subject.HOOKS_TARGET).read_text(encoding="utf-8"))
    assert generated_hooks == {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": subject.CODEX_HOOK_ALLOWLIST["PreToolUse"].matcher,
                    "hooks": [
                        {
                            "type": "command",
                            "onFailure": "continue",
                            "command": _CODEX_HOOK_PREFIX + "pretooluse" + subject.HOOK_FAILURE_SUFFIX,
                        }
                    ],
                }
            ],
            "PostToolUse": [
                {
                    "matcher": subject.CODEX_HOOK_ALLOWLIST["PostToolUse"].matcher,
                    "hooks": [
                        {
                            "type": "command",
                            "onFailure": "continue",
                            "command": _CODEX_HOOK_PREFIX + "posttooluse" + subject.HOOK_FAILURE_SUFFIX,
                        }
                    ],
                }
            ],
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "onFailure": "continue",
                            "command": _CODEX_HOOK_PREFIX + "user_prompt_submit" + subject.HOOK_FAILURE_SUFFIX,
                        }
                    ],
                }
            ],
            "SubagentStop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "onFailure": "continue",
                            "command": _CODEX_HOOK_PREFIX + "subagent_stop_advisor" + subject.HOOK_FAILURE_SUFFIX,
                        }
                    ],
                }
            ],
            "Stop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "onFailure": "continue",
                            "command": _CODEX_HOOK_PREFIX + "stop" + subject.HOOK_FAILURE_SUFFIX,
                        }
                    ]
                }
            ],
            "SessionEnd": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "onFailure": "continue",
                            "command": _CODEX_HOOK_PREFIX + "session_end_cleanup" + subject.HOOK_FAILURE_SUFFIX,
                            "timeout": subject.CODEX_SESSION_END_TIMEOUT_SECONDS,
                        }
                    ],
                }
            ],
            "SessionStart": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "onFailure": "continue",
                            "command": _CODEX_HOOK_PREFIX + "rules_context_codex" + subject.HOOK_FAILURE_SUFFIX,
                            "additionalContextLimit": 0,
                        }
                    ],
                }
            ],
            "SubagentStart": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "onFailure": "continue",
                            "command": _CODEX_HOOK_PREFIX + "rules_context_codex" + subject.HOOK_FAILURE_SUFFIX,
                            "additionalContextLimit": 0,
                        }
                    ]
                }
            ],
            "Interrupt": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "onFailure": "continue",
                            "command": _CODEX_HOOK_PREFIX + "session_activity" + subject.HOOK_FAILURE_SUFFIX,
                        }
                    ]
                }
            ],
        }
    }
    assert len(generated_hooks["hooks"]) == 9
    assert (
        generated_hooks["hooks"]["SubagentStart"][0]["hooks"][0]["command"]
        == _CODEX_HOOK_PREFIX + "rules_context_codex" + subject.HOOK_FAILURE_SUFFIX
    )
    assert (manifest_root / subject.PLUGIN_TARGET).read_text(encoding="utf-8").endswith("\n")


def test_sync_ignores_tracked_file_deleted_from_worktree(manifest_root: Path) -> None:
    """commit前の追跡ファイル削除をCodex pluginの原本集合から除く。"""
    deleted = manifest_root / "agent-toolkit/deleted.md"
    deleted.write_text("deleted\n", encoding="utf-8")
    subprocess.run(["git", "add", "agent-toolkit/deleted.md"], cwd=manifest_root, check=True)
    deleted.unlink()

    assert subject.sync(manifest_root) is True
    assert not (manifest_root / subject.CODEX_PLUGIN_ROOT_TARGET / "deleted.md").exists()


def test_sync_includes_readme_and_license(manifest_root: Path) -> None:
    """既存の原本列挙で導入文書・ライセンスをCodex配布物へ同梱し、更新にも追随する。"""
    originals = {"README.md": "# toolkit\n\n[ライセンス](LICENSE)\n", "LICENSE": "MIT toolkit\n"}
    for name, body in originals.items():
        (manifest_root / "agent-toolkit" / name).write_text(body, encoding="utf-8")
    subject.sync(manifest_root)
    for name, body in originals.items():
        assert (manifest_root / subject.CODEX_PLUGIN_ROOT_TARGET / name).read_text(encoding="utf-8") == body
        (manifest_root / "agent-toolkit" / name).write_text(body + "更新\n", encoding="utf-8")
    assert subject.sync(manifest_root)
    for name, body in originals.items():
        assert (manifest_root / subject.CODEX_PLUGIN_ROOT_TARGET / name).read_text(encoding="utf-8") == body + "更新\n"


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.com", "-c", "commit.gpgsign=false", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _commit_marker(root: Path, content: str) -> None:
    marker = Path("agent-toolkit/marker.txt")
    (root / marker).write_text(content, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", content)


def _published_releases(root: Path) -> set[str]:
    return {path.name for path in (root / subject.LOCAL_MARKETPLACE / subject.LOCAL_RELEASES).iterdir()}


def test_install_holds_release_while_head_is_ahead_of_upstream(manifest_root: Path) -> None:
    _git(manifest_root, "symbolic-ref", "HEAD", "refs/heads/develop")
    _commit_marker(manifest_root, "公開済み")
    _git(manifest_root, "branch", "upstream")
    _git(manifest_root, "branch", "--set-upstream-to=upstream")
    assert subject.sync_install(manifest_root) == subject.InstallSync(changed=True, held_commits=0)
    published = subject.local_release(manifest_root)
    catalog = manifest_root / subject.LOCAL_MARKETPLACE / subject.MARKETPLACE_SOURCE
    catalog_bytes = catalog.read_bytes()
    releases = _published_releases(manifest_root)

    _commit_marker(manifest_root, "push前の統合1")
    _commit_marker(manifest_root, "push前の統合2")
    held = subject.sync_install(manifest_root)

    assert held.held_commits == 2
    assert subject.local_release(manifest_root) == published
    assert catalog.read_bytes() == catalog_bytes
    assert _published_releases(manifest_root) == releases
    assert published is not None
    assert (published / subject.CODEX_PLUGIN_ROOT_TARGET / "marker.txt").read_text(encoding="utf-8") == "公開済み"

    _git(manifest_root, "branch", "-f", "upstream", "HEAD")
    pushed = subject.sync_install(manifest_root)

    assert pushed == subject.InstallSync(changed=True, held_commits=0)
    release = subject.local_release(manifest_root)
    assert release is not None
    assert release != published
    assert (release / subject.CODEX_PLUGIN_ROOT_TARGET / "marker.txt").read_text(encoding="utf-8") == "push前の統合2"


def _rev(root: Path, revision: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", "--verify", revision], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_count(root: Path, revision: str) -> str:
    return subprocess.run(
        ["git", "rev-list", "--count", revision], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_install_publishes_published_head_while_head_is_ahead(manifest_root: Path) -> None:
    _git(manifest_root, "symbolic-ref", "HEAD", "refs/heads/develop")
    (manifest_root / ".gitattributes").write_text("*.cmd text eol=crlf\n", encoding="utf-8")
    (manifest_root / "agent-toolkit/scripts").mkdir(parents=True, exist_ok=True)
    (manifest_root / "agent-toolkit/scripts/tool.cmd").write_bytes(b"@echo off\r\nexit /b 0\r\n")
    executable = manifest_root / "agent-toolkit/scripts/tool"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o755)
    _commit_marker(manifest_root, "公開済み")
    _git(manifest_root, "branch", "upstream")
    _git(manifest_root, "branch", "--set-upstream-to=upstream")
    assert subject.sync_install(manifest_root) == subject.InstallSync(changed=True, held_commits=0)
    published = _rev(manifest_root, "HEAD")
    expected_release = subject.local_release(manifest_root)
    assert expected_release is not None

    module = manifest_root / "agent-toolkit/agent_toolkit/unpushed.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("VALUE = 1\n", encoding="utf-8")
    _commit_marker(manifest_root, "push前の統合1")
    _commit_marker(manifest_root, "push前の統合2")
    head = _rev(manifest_root, "HEAD")
    status = subprocess.run(
        ["git", "status", "--porcelain", "--", ".", f":!{subject.LOCAL_MARKETPLACE}"],
        cwd=manifest_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    assert subject.sync_install(manifest_root).held_commits == 2
    _git(manifest_root, "branch", "-f", "upstream", "HEAD")
    assert subject.sync_install(manifest_root).held_commits == 0
    assert subject.local_release(manifest_root) != expected_release
    _git(manifest_root, "branch", "-f", "upstream", published)
    # 元commitを読めない配布物は、追跡先が公開OIDと一致する時だけ公開OIDから作り直す。  pyfltr: allow-comment
    (manifest_root / subject.LOCAL_MARKETPLACE / "published-source.json").unlink()

    result = subject.sync_install(manifest_root, published_head=published)

    assert result.held_commits == 0
    assert result.changed
    release = subject.local_release(manifest_root)
    assert release == expected_release
    assert (release / subject.CODEX_PLUGIN_ROOT_TARGET / "marker.txt").read_text(encoding="utf-8") == "公開済み"
    assert not (release / "agent-toolkit/agent_toolkit/unpushed.py").exists()
    version = json.loads((release / "agent-toolkit/.claude-plugin/plugin.json").read_text(encoding="utf-8"))["version"]
    assert version == f"1.2.3.{_commit_count(manifest_root, published)}"
    catalog = json.loads((manifest_root / subject.LOCAL_MARKETPLACE / subject.MARKETPLACE_SOURCE).read_text(encoding="utf-8"))
    assert {item["version"] for item in catalog["plugins"]} == {version, f"1.0.0.{_commit_count(manifest_root, published)}"}
    assert _rev(manifest_root, "HEAD") == head
    assert (manifest_root / "agent-toolkit/marker.txt").read_text(encoding="utf-8") == "push前の統合2"
    assert module.is_file()
    assert (
        subprocess.run(
            ["git", "status", "--porcelain", "--", ".", f":!{subject.LOCAL_MARKETPLACE}"],
            cwd=manifest_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        == status
    )
    releases = manifest_root / subject.LOCAL_MARKETPLACE / subject.LOCAL_RELEASES
    assert not [path for path in releases.iterdir() if path.name.startswith(".staging-")]


def test_install_keeps_release_newer_than_published_head(manifest_root: Path) -> None:
    _git(manifest_root, "symbolic-ref", "HEAD", "refs/heads/develop")
    _commit_marker(manifest_root, "公開済み")
    stale = _rev(manifest_root, "HEAD")
    _commit_marker(manifest_root, "新しい公開")
    _git(manifest_root, "branch", "upstream")
    _git(manifest_root, "branch", "--set-upstream-to=upstream")
    assert subject.sync_install(manifest_root) == subject.InstallSync(changed=True, held_commits=0)
    release = subject.local_release(manifest_root)
    assert release is not None
    catalog = manifest_root / subject.LOCAL_MARKETPLACE / subject.MARKETPLACE_SOURCE
    catalog_bytes = catalog.read_bytes()

    kept = subject.sync_install(manifest_root, published_head=stale)

    assert not kept.changed
    assert kept.held_commits == 0
    assert kept.kept_reason is not None
    assert _rev(manifest_root, "HEAD") in kept.kept_reason
    assert subject.local_release(manifest_root) == release
    assert catalog.read_bytes() == catalog_bytes
    assert (release / subject.CODEX_PLUGIN_ROOT_TARGET / "marker.txt").read_text(encoding="utf-8") == "新しい公開"

    # 元commitの記録が無い配布物は新旧を比べられないため、追跡先が先へ進んでいれば作り直さない。  pyfltr: allow-comment
    (manifest_root / subject.LOCAL_MARKETPLACE / "published-source.json").unlink()
    unknown = subject.sync_install(manifest_root, published_head=stale)
    assert unknown.kept_reason is not None
    assert "読めず" in unknown.kept_reason
    assert subject.local_release(manifest_root) == release


def test_install_publishes_published_head_newer_than_release(manifest_root: Path) -> None:
    _git(manifest_root, "symbolic-ref", "HEAD", "refs/heads/develop")
    _commit_marker(manifest_root, "古い公開")
    _git(manifest_root, "branch", "upstream")
    _git(manifest_root, "branch", "--set-upstream-to=upstream")
    assert subject.sync_install(manifest_root) == subject.InstallSync(changed=True, held_commits=0)
    old_release = subject.local_release(manifest_root)
    _commit_marker(manifest_root, "公開済み")
    published = _rev(manifest_root, "HEAD")
    _commit_marker(manifest_root, "CI未完了の後続")
    _git(manifest_root, "branch", "-f", "upstream", "HEAD")
    _commit_marker(manifest_root, "push前の統合")
    head = _rev(manifest_root, "HEAD")

    result = subject.sync_install(manifest_root, published_head=published)

    assert result == subject.InstallSync(changed=True, held_commits=0)
    release = subject.local_release(manifest_root)
    assert release is not None
    assert release != old_release
    assert (release / subject.CODEX_PLUGIN_ROOT_TARGET / "marker.txt").read_text(encoding="utf-8") == "公開済み"
    version = json.loads((release / "agent-toolkit/.claude-plugin/plugin.json").read_text(encoding="utf-8"))["version"]
    assert version == f"1.2.3.{_commit_count(manifest_root, published)}"
    assert _rev(manifest_root, "HEAD") == head

    # 同じ公開OIDでの再実行は、記録した元commitと一致するので配布物を保つ。  pyfltr: allow-comment
    assert subject.sync_install(manifest_root, published_head=published).kept_reason is None
    assert subject.local_release(manifest_root) == release


def test_install_publishes_without_upstream(manifest_root: Path) -> None:
    _commit_marker(manifest_root, "追跡先なし")

    assert subject.sync_install(manifest_root) == subject.InstallSync(changed=True, held_commits=0)
    release = subject.local_release(manifest_root)
    assert release is not None
    assert (release / subject.CODEX_PLUGIN_ROOT_TARGET / "marker.txt").read_text(encoding="utf-8") == "追跡先なし"


__all__ = ["manifest_root_fixture"]
