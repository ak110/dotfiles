import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest
from agent_toolkit._atk import config as toolkit_config
from agent_toolkit._common import mcp_environment, plugin_environment, published_distribution

from pytools._internal import (
    claude_plugin_references,
    local_plugin_release,
    release_binary,
    setup_atk_launcher,
)
from pytools._internal import codex_plugin_manifests as subject
from pytools._internal.codex_plugin_manifests_test_helpers import (
    _CODEX_HOOK_PREFIX,
    _basics_plugin_data,
    _install,
    _plugin_data,
)
from pytools._internal.codex_plugin_manifests_test_helpers import _proxy_endpoint as _proxy_endpoint
from pytools._internal.codex_plugin_manifests_test_helpers import manifest_root_fixture as manifest_root_fixture

pytestmark = pytest.mark.usefixtures("own_process_tree")


def test_worktree_and_install_catalogs_have_distinct_names(manifest_root: Path) -> None:
    assert _install(manifest_root)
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
    monkeypatch.setattr(release_binary, "verified_path", lambda *args, **kwargs: launcher)
    assert _install(manifest_root)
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


def test_local_marketplace_carries_the_placed_atk_executable(manifest_root: Path) -> None:
    assert _install(manifest_root)
    without = _release(manifest_root)
    assert not (without / "agent-toolkit/scripts/atk.exe").exists()
    placed = setup_atk_launcher.atk_executable(manifest_root)
    placed.parent.mkdir(exist_ok=True)
    placed.write_bytes(b"MZ launcher")
    assert subject.sync_install(manifest_root).changed
    local = _release(manifest_root)
    assert local != without
    for name in ("agent-toolkit", subject.CODEX_PLUGIN_ROOT_TARGET.name):
        assert (local / name / "scripts/atk.exe").read_bytes() == b"MZ launcher"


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
    assert subject.sync_install(manifest_root).changed
    local = _release(manifest_root)
    codex_manifest = subject.CODEX_PLUGIN_ROOT_TARGET / ".codex-plugin/plugin.json"
    assert version(local / subject.PLUGIN_SOURCE) == "1.2.3.1"
    assert version(local / codex_manifest) == "v00001.00002.00003.00001"
    assert version(local / subject.BASICS_PLUGIN_SOURCE) == "1.0.0.1"
    for path in (subject.BASICS_PLUGIN_TARGET, subject.BASICS_AGENT_PLUGIN_TARGET):
        assert version(local / path) == "v00001.00000.00000.00001"
    assert version(manifest_root / subject.PLUGIN_SOURCE) == "1.2.3"
    assert version(manifest_root / subject.BASICS_PLUGIN_TARGET) == "1.0.0"
    codex_mcp = json.loads((local / subject.CODEX_PLUGIN_ROOT_TARGET / ".mcp.codex.json").read_text(encoding="utf-8"))
    assert codex_mcp["mcpServers"]["agents_server"]["args"][:3] == [
        "run",
        "--cache-dir",
        str(plugin_environment.launch_uv_cache()),
    ]
    assert not subject.sync_install(manifest_root).changed

    changed = Path("agent-toolkit/marker.txt")
    (manifest_root / changed).write_text("新しい配布物", encoding="utf-8")
    git("add", str(changed))
    git("commit", "-m", "バージョンを変えずに更新")
    assert subject.sync_install(manifest_root).changed
    local = _release(manifest_root)
    assert version(local / subject.PLUGIN_SOURCE) == "1.2.3.2"
    assert version(local / codex_manifest) == "v00001.00002.00003.00002"
    assert (local / subject.CODEX_PLUGIN_ROOT_TARGET / "marker.txt").read_text(encoding="utf-8") == "新しい配布物"

    git("branch", "-m", "master")
    assert subject.sync_install(manifest_root).changed
    local = _release(manifest_root)
    assert version(local / subject.PLUGIN_SOURCE) == "1.2.3"
    assert version(local / codex_manifest) == "v00001.00002.00003"


def test_codex_versions_sort_by_name_in_release_order() -> None:
    padded = ["1.82.9.9999", "1.82.10.10035", "1.99.0.21866", "1.100.0.21890"]
    names = ["1.82.9.21277", "1.82.13.21890", *map(subject.codex_version, padded)]
    assert max(names[:3]) == names[2]
    assert names[2:] == sorted(names[2:])


def test_failed_release_keeps_previous_release_published(manifest_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _install(manifest_root)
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
            _install(manifest_root)
    assert _release(manifest_root) == published
    assert not (published / subject.CODEX_PLUGIN_ROOT_TARGET / marker.name).exists()
    assert [path.name for path in published.parent.iterdir()] == [published.name]

    assert _install(manifest_root)
    local = _release(manifest_root)
    assert (local / subject.CODEX_PLUGIN_ROOT_TARGET / marker.name).read_text(encoding="utf-8") == "新しい配布物"


def test_denied_release_rename_records_users_and_keeps_previous_release(
    manifest_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert _install(manifest_root)
    published = _release(manifest_root)
    (manifest_root / "agent-toolkit/marker.txt").write_text("新しい配布物", encoding="utf-8")
    rename = Path.rename
    diagnosed: list[Path] = []
    denied: list[Path] = []

    def deny_staging(path: Path, target: Path) -> Path:
        if path.parent == published.parent and path.name.startswith(".staging-"):
            denied.append(path)
            raise PermissionError(13, f"{len(denied)}回目の拒否")
        return rename(path, target)

    def describe(root: Path) -> str:
        diagnosed.append(root)
        return "使用者の診断"

    monkeypatch.setattr(local_plugin_release, "_WINDOWS", True)
    monkeypatch.setattr(local_plugin_release, "_RENAME_RETRY_SECONDS", 0)
    monkeypatch.setattr(local_plugin_release.winutils, "describe_tree_users", describe)
    with monkeypatch.context() as context:
        context.setattr(Path, "rename", deny_staging)
        with caplog.at_level("WARNING"), pytest.raises(PermissionError, match="1回目の拒否"):
            _install(manifest_root)
    assert "改名が拒否された" in caplog.text
    assert "使用者の診断" in caplog.text
    assert "拒否の時点の改名先: なし" in caplog.text
    assert "3回目の改名: 失敗: PermissionError(13, '3回目の拒否')" in caplog.text
    assert len(denied) == 3
    assert len(diagnosed) == 1
    assert not diagnosed[0].exists()
    assert _release(manifest_root) == published
    assert [path.name for path in published.parent.iterdir()] == [published.name]


@pytest.mark.parametrize("denials", [1, 2])
def test_release_rename_is_retried_before_the_diagnosis(
    manifest_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, denials: int
) -> None:
    assert _install(manifest_root)
    published = _release(manifest_root)
    (manifest_root / "agent-toolkit/marker.txt").write_text("新しい配布物", encoding="utf-8")
    rename = Path.rename
    clock = [100.0]
    denied: list[Path] = []

    def deny_first(path: Path, target: Path) -> Path:
        if path.parent == published.parent and path.name.startswith(".staging-") and len(denied) < denials:
            denied.append(target)
            raise PermissionError(13, "アクセスが拒否されました")
        return rename(path, target)

    def wait(seconds: float) -> None:
        clock[0] += seconds

    def describe(_root: Path) -> str:
        wait(8.25)
        return "使用者の診断"

    monkeypatch.setattr(local_plugin_release, "_WINDOWS", True)
    monkeypatch.setattr(local_plugin_release.winutils, "describe_tree_users", describe)
    fake_time = types.SimpleNamespace(monotonic=lambda: clock[0], monotonic_ns=time.monotonic_ns, time=time.time, sleep=wait)
    monkeypatch.setattr(local_plugin_release, "time", fake_time)
    monkeypatch.setattr(Path, "rename", deny_first)
    with caplog.at_level("INFO"):
        assert _install(manifest_root)
    release = _release(manifest_root)
    assert release == denied[0]
    assert (release / subject.CODEX_PLUGIN_ROOT_TARGET / "marker.txt").read_text(encoding="utf-8") == "新しい配布物"
    assert not list(release.parent.glob(".staging-*"))
    if denials == 1:
        assert "改名が拒否されたが、1.000秒後の改名で公開した" in caplog.text
        assert "使用者の診断" not in caplog.text
    else:
        assert "使用者の診断。拒否の時点の改名先: なし。" in caplog.text
        assert "診断の開始1.000秒、診断の終了9.250秒、3回目の改名9.250秒" in caplog.text
        assert "3回目の改名: 成功" in caplog.text


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windowsの実際の改名の拒否と使用者の診断を確かめる")
def test_release_rename_denied_by_open_file_logs_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    releases = tmp_path / "releases"
    holders: list[subprocess.Popen[str]] = []
    pids: list[int] = []
    make_temporary = local_plugin_release.private_directory.make_temporary

    def staging_with_open_file(parent: Path, prefix: str) -> Path:
        staging = make_temporary(parent, prefix)
        held = staging / "held.txt"
        held.write_bytes(b"x")
        holder = subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                "-c",
                f"h = open({str(held)!r}, 'rb')\nimport os, sys\nprint(os.getpid(), flush=True)\nsys.stdin.read()",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert holder.stdout is not None
        pids.append(int(holder.stdout.readline()))
        holders.append(holder)
        return staging

    monkeypatch.setattr(local_plugin_release.private_directory, "make_temporary", staging_with_open_file)
    try:
        with caplog.at_level("WARNING"), pytest.raises(PermissionError):
            local_plugin_release._stage_release(  # noqa: SLF001
                releases / "release", {Path("a.txt"): (b"a", 0o644)}, previous=None
            )
    finally:
        for holder in holders:
            holder.communicate("")
    assert f"PID {pids[0]}" in caplog.text
    assert "held.txt" in caplog.text
    assert not (releases / "release").exists()
    assert not list(releases.glob(".staging-*/a.txt"))


def test_failed_rename_diagnosis_keeps_original_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    releases = tmp_path / "releases"
    rename = Path.rename

    def deny(path: Path, target: Path) -> Path:
        if path.name.startswith(".staging-"):
            raise PermissionError(13, "アクセスが拒否されました")
        return rename(path, target)

    def broken(*_args: object) -> None:
        raise RuntimeError("呼び出しの誤り")

    monkeypatch.setattr(local_plugin_release, "_WINDOWS", True)
    monkeypatch.setattr(local_plugin_release.winutils, "_restart_manager_users", broken)
    monkeypatch.setattr(local_plugin_release.winutils, "_exclusive_open_error", broken)
    monkeypatch.setattr(Path, "rename", deny)
    with caplog.at_level("WARNING"), pytest.raises(PermissionError, match="アクセスが拒否されました"):
        local_plugin_release._stage_release(  # noqa: SLF001
            releases / "release", {Path("a.txt"): (b"a", 0o644)}, previous=None
        )
    assert "取得に失敗" in caplog.text
    assert "確認に失敗" in caplog.text
    assert list(releases.iterdir()) == []


@pytest.mark.windows
def test_published_release_is_never_rewritten(manifest_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unknown = claude_plugin_references.ReferencingProcess(1, "不明 (pid 1)", claude=True, values=(), complete=False)
    monkeypatch.setattr(claude_plugin_references, "scan", lambda: (unknown,))
    assert _install(manifest_root)
    first = _release(manifest_root)
    before = _tree(first)
    module = manifest_root / "agent-toolkit/agent_toolkit/new_module.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("VALUE = 1\n", encoding="utf-8")
    (manifest_root / "agent-toolkit/marker.txt").write_text("更新後\n", encoding="utf-8")

    assert _install(manifest_root)
    second = _release(manifest_root)
    assert second != first
    assert before.items() <= _tree(first).items()
    assert (second / "agent-toolkit/agent_toolkit/new_module.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (second / subject.CODEX_PLUGIN_ROOT_TARGET / "agent_toolkit/new_module.py").is_file()
    assert not _install(manifest_root)

    module.unlink()
    (manifest_root / "agent-toolkit/marker.txt").unlink()
    assert _install(manifest_root)
    assert _release(manifest_root) == first
    assert _tree(first) == before


def test_replaced_release_is_kept_only_while_claude_or_referencing_process_runs(
    manifest_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    local = manifest_root / subject.LOCAL_MARKETPLACE
    legacy = local / "agent-toolkit"
    (legacy / "agent_toolkit").mkdir(parents=True)
    (legacy / "agent_toolkit/hook.py").write_text("# 旧形式の配布物\n", encoding="utf-8")
    (local / "retired-releases.json").write_text("{}", encoding="utf-8")
    unknown = claude_plugin_references.ReferencingProcess(1, "不明 (pid 1)", claude=True, values=(), complete=False)
    with monkeypatch.context() as patch:
        patch.setattr(claude_plugin_references, "scan", lambda: (unknown,))
        first = _publish(manifest_root)
    assert legacy.is_dir()
    claude_plugin_references.mark_current(legacy)
    claude = tmp_path / "bin/claude"
    claude.parent.mkdir()
    claude.symlink_to(sys.executable)
    session = _waiting_process([str(claude)])
    user = _waiting_process([sys.executable, str(first / "agent-toolkit"), str(legacy)])
    _scan_only(monkeypatch, {session.pid, user.pid})
    try:
        (manifest_root / "agent-toolkit/marker.txt").write_text("更新後\n", encoding="utf-8")
        second = _publish(manifest_root)
        assert first.is_dir() and legacy.is_dir()
        _stop(user)
        _publish(manifest_root)
        assert first.is_dir() and legacy.is_dir()
    finally:
        _stop(user)
        _stop(session)

    _publish(manifest_root)
    assert not first.exists() and not legacy.exists()
    assert not (local / "retired-releases.json").exists()
    assert [path.name for path in second.parent.iterdir() if not path.name.startswith(".")] == [second.name]
    assert _release(manifest_root) == second


def test_unused_releases_are_removed_at_the_next_switch(manifest_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _scan_only(monkeypatch, set())
    first = _publish(manifest_root)
    staging = first.parent / ".staging-interrupted"
    staging.mkdir()
    (manifest_root / "agent-toolkit/marker.txt").write_text("中断した更新\n", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(subject.common, "atomic_write_bytes", lambda *_args, **_kwargs: False)
        with pytest.raises(OSError, match="marketplace"):
            _install(manifest_root)
    assert _release(manifest_root) == first
    (unpublished,) = (path for path in first.parent.iterdir() if path not in {first, staging})

    (manifest_root / "agent-toolkit/marker.txt").write_text("再開した更新\n", encoding="utf-8")
    third = _publish(manifest_root)
    assert third.is_dir()
    assert not first.exists() and not unpublished.exists()
    assert staging.is_dir()
    os.utime(staging, (0, 0))
    _publish(manifest_root)
    assert not staging.exists()


@pytest.mark.parametrize("host", ["claude", "agy", "opencode"])
def test_republished_release_is_kept_for_sessions_started_after_the_rollback(
    manifest_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: str
) -> None:
    launcher = tmp_path / "bin" / host
    launcher.parent.mkdir()
    launcher.symlink_to(sys.executable)
    marker = manifest_root / "agent-toolkit/marker.txt"
    pids: set[int] = set()
    _scan_only(monkeypatch, pids)
    first = _publish(manifest_root)
    before = _waiting_process([str(launcher)])
    after = None
    try:
        pids.add(before.pid)
        marker.write_text("更新後\n", encoding="utf-8")
        _publish(manifest_root)
        assert first.is_dir()
        marker.unlink()
        assert _publish(manifest_root) == first
        after = _waiting_process([str(launcher)])
        pids.add(after.pid)
        _stop(before)
        marker.write_text("次の更新\n", encoding="utf-8")
        assert _publish(manifest_root) != first
        assert first.is_dir()
    finally:
        _stop(before)
        if after is not None:
            _stop(after)


def _waiting_process(command: list[str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen([*command[:1], "-c", "import sys; sys.stdin.read()", *command[1:]], stdin=subprocess.PIPE)  # noqa: S603


def _stop(process: subprocess.Popen[bytes]) -> None:
    if process.stdin is not None and not process.stdin.closed:
        process.stdin.close()
    process.wait(timeout=30)


def _scan_only(monkeypatch: pytest.MonkeyPatch, pids: set[int]) -> None:
    scan = claude_plugin_references.scan
    monkeypatch.setattr(claude_plugin_references, "scan", lambda: tuple(item for item in scan() if item.pid in pids))


def _publish(root: Path) -> Path:
    _install(root)
    return _release(root)


def _release(root: Path) -> Path:
    release = subject.local_release(root)
    assert release is not None
    return release


def _tree(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def test_basics_outputs_are_generated_without_claude_dependencies(manifest_root: Path) -> None:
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
                            "timeout": subject.CODEX_INTERRUPT_TIMEOUT_SECONDS,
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
    deleted = manifest_root / "agent-toolkit/deleted.md"
    deleted.write_text("deleted\n", encoding="utf-8")
    subprocess.run(["git", "add", "agent-toolkit/deleted.md"], cwd=manifest_root, check=True)
    deleted.unlink()

    assert subject.sync(manifest_root) is True
    assert not (manifest_root / subject.CODEX_PLUGIN_ROOT_TARGET / "deleted.md").exists()


def test_sync_includes_readme_and_license(manifest_root: Path) -> None:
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

    _commit_marker(manifest_root, "プッシュ前の統合1")
    _commit_marker(manifest_root, "プッシュ前の統合2")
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
    assert (release / subject.CODEX_PLUGIN_ROOT_TARGET / "marker.txt").read_text(encoding="utf-8") == "プッシュ前の統合2"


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
    _commit_marker(manifest_root, "プッシュ前の統合1")
    _commit_marker(manifest_root, "プッシュ前の統合2")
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
    assert (manifest_root / "agent-toolkit/marker.txt").read_text(encoding="utf-8") == "プッシュ前の統合2"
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
    _commit_marker(manifest_root, "プッシュ前の統合")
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

    assert subject.sync_install(manifest_root, published_head=published).kept_reason is None
    assert subject.local_release(manifest_root) == release


@pytest.mark.windows
def test_install_publishes_one_commit_while_another_process_merges(
    manifest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sources = [manifest_root / "agent-toolkit" / name for name in ("a_first.txt", "z_last.txt")]
    for source in sources:
        source.write_text("旧", encoding="utf-8")
    _install(manifest_root)
    commit = _rev(manifest_root, "HEAD")
    (manifest_root / subject.LOCAL_MARKETPLACE / "published-source.json").unlink()
    read_bytes = Path.read_bytes

    def merge_starts_after_first_read(path: Path) -> bytes:
        content = read_bytes(path)
        if path == sources[0]:
            for source in sources:
                source.write_text("新", encoding="utf-8")
        return content

    monkeypatch.setattr(Path, "read_bytes", merge_starts_after_first_read)
    subject.sync_install(manifest_root)
    monkeypatch.undo()

    release = _release(manifest_root)
    for root in ("agent-toolkit", subject.CODEX_PLUGIN_ROOT_TARGET):
        assert {(release / root / source.name).read_text(encoding="utf-8") for source in sources} == {"旧"}
    assert published_distribution.published_source(manifest_root) == commit


@pytest.mark.windows
def test_install_leaves_out_uncommitted_changes_and_counts_them(manifest_root: Path) -> None:
    marker = manifest_root / "agent-toolkit/marker.txt"
    marker.write_text("コミット済み", encoding="utf-8")
    _install(manifest_root)
    marker.write_text("未コミット", encoding="utf-8")
    (manifest_root / "agent-basics/untracked.txt").write_text("未追跡", encoding="utf-8")
    (manifest_root / "outside.txt").write_text("範囲外", encoding="utf-8")

    result = subject.sync_install(manifest_root)

    assert result == subject.InstallSync(changed=False, held_commits=0, uncommitted_files=2)
    release = _release(manifest_root)
    assert (release / "agent-toolkit/marker.txt").read_text(encoding="utf-8") == "コミット済み"
    assert not (release / "agent-basics/untracked.txt").exists()
    assert marker.read_text(encoding="utf-8") == "未コミット"


def test_install_leaves_out_test_only_files(manifest_root: Path) -> None:
    excluded = ("agent_toolkit/module_test.py", "agent_toolkit/_testing/support.py", "hooks/panel.test.ts", "conftest.py")
    kept = ("agent_toolkit/module.py", "agent_toolkit/_testing/test_durations.json")
    for name in (*excluded, *kept):
        path = manifest_root / "agent-toolkit" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")

    _install(manifest_root)

    for root in (Path("agent-toolkit"), subject.CODEX_PLUGIN_ROOT_TARGET):
        published = _release(manifest_root) / root
        assert not [name for name in excluded if (published / name).exists()]
        assert all((published / name).is_file() for name in kept)


def test_install_publishes_without_upstream(manifest_root: Path) -> None:
    _commit_marker(manifest_root, "追跡先なし")

    assert subject.sync_install(manifest_root) == subject.InstallSync(changed=True, held_commits=0)
    release = subject.local_release(manifest_root)
    assert release is not None
    assert (release / subject.CODEX_PLUGIN_ROOT_TARGET / "marker.txt").read_text(encoding="utf-8") == "追跡先なし"


__all__ = ["manifest_root_fixture"]
