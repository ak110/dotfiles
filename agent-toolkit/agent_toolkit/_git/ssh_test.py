import contextlib
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import time

import psutil
import pytest

from agent_toolkit._atk import worktree_usage
from agent_toolkit._atk.ssh import ssh_transport
from agent_toolkit._common import process_tree
from agent_toolkit._git import command, ssh
from agent_toolkit._testing import git_repository

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIXのSSH共用接続を検証する")


def _short_runtime(monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    root = pathlib.Path(tempfile.mkdtemp(prefix="atk-rt-", dir="/tmp"))
    os.chmod(root, 0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root))
    return root


@pytest.mark.real_host
def test_ssh_command_moves_resident_master_outside_worktree_and_allows_collection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _short_runtime(monkeypatch)
    worktree = git_repository.init_repository(tmp_path / "lane-worktree", files={"seed": "base"}, commit_message="基点")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    recorded = tmp_path / "recorded.txt"
    pid_file = tmp_path / "resident.pid"
    fake_ssh = fake_bin / "ssh"
    fake_ssh.write_text(
        f"""#!/bin/sh
pwd > {shlex.quote(str(recorded))}
printf '%s\\n' "$@" >> {shlex.quote(str(recorded))}
sleep 60 </dev/null >/dev/null 2>&1 &
printf '%s\\n' "$!" > {shlex.quote(str(pid_file))}
""",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}
    cmd = ssh.command(env)
    assert cmd != ssh.PLAIN_COMMAND
    # 2回目も同じ設定ファイルを使い、ControlMaster・ControlPersist・ControlPathを保つ。
    # pyfltr: allow-comment(判断の理由)
    assert ssh.command(env) == cmd
    configs = list((runtime / "atk-git").glob("config.*"))
    assert len(configs) == 1
    config_text = configs[0].read_text(encoding="utf-8")
    assert "ControlMaster auto" in config_text
    assert "ControlPersist 600" in config_text
    assert "ControlPath " in config_text

    resident_pid: int | None = None
    try:
        completed = process_tree.run_with_timeout(
            ["sh", "-c", f'{cmd} git@example.invalid "git-upload-pack repo.git"'],
            cwd=worktree,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        assert completed.returncode == 0
        lines = recorded.read_text(encoding="utf-8").splitlines()
        assert lines[0] == "/"
        assert "-F" in lines and str(configs[0]) in lines
        assert lines[-2:] == ["git@example.invalid", "git-upload-pack repo.git"]
        resident_pid = int(pid_file.read_text(encoding="utf-8").strip())
        # 常駐が生きたままでも、作業ツリーをcwdにしていないため外部プロセス使用中にならない。
        # pyfltr: allow-comment(判断の理由)
        if pathlib.Path("/proc").is_dir():
            assert pathlib.Path(f"/proc/{resident_pid}/cwd").resolve() == pathlib.Path("/")
        assert worktree_usage.process_activity(worktree) is None
    finally:
        if resident_pid is not None:
            with contextlib.suppress(psutil.NoSuchProcess):
                process_tree.reclaim_processes([psutil.Process(resident_pid)])
        for path in runtime.rglob("*"):
            if path.is_file():
                path.unlink(missing_ok=True)
        for path in sorted(runtime.rglob("*"), reverse=True):
            if path.is_dir():
                path.rmdir()
        runtime.rmdir()


@pytest.mark.real_host
def test_live_process_inside_worktree_still_blocks_collection(tmp_path: pathlib.Path) -> None:
    worktree = git_repository.init_repository(tmp_path / "lane-worktree", files={"seed": "base"}, commit_message="基点")
    with process_tree.process_scope(
        [sys.executable, "-c", "import time; time.sleep(60)"], cwd=worktree, stdin=subprocess.DEVNULL
    ) as holder:
        reason = worktree_usage.process_activity(worktree)
        assert reason is not None and f"pid={holder.pid}" in reason


def test_prune_removes_stale_configs_in_batches_and_keeps_active_ones(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _short_runtime(monkeypatch)
    try:
        directory = runtime / "atk-git"
        directory.mkdir(mode=0o700)
        now = time.time()
        old = now - 7200
        stale1 = directory / "config.aaaa1111"
        stale2 = directory / "config.bbbb2222"
        active = directory / "config.cccc3333"
        recent = directory / "config.dddd4444"
        active_socket = directory / "cccc3333.0123456789abcdef"
        for path in (stale1, stale2, active, recent, active_socket):
            path.write_text("x", encoding="utf-8")
        for path in (stale1, stale2, active):
            os.utime(path, (old, old))
        current = directory / "config.eeee5555"
        current.write_text("current", encoding="utf-8")

        removed1 = ssh._prune_stale_configs(directory, current, now=now, batch_limit=1)
        assert removed1 == 1
        assert not (directory / ".last-prune").exists()

        removed2 = ssh._prune_stale_configs(directory, current, now=now, batch_limit=10)
        assert removed2 == 1
        assert (directory / ".last-prune").exists()
        assert not stale1.exists() and not stale2.exists()
        assert active.exists() and recent.exists() and current.exists()
    finally:
        for path in runtime.rglob("*"):
            if path.is_file():
                path.unlink(missing_ok=True)
        for path in sorted(runtime.rglob("*"), reverse=True):
            if path.is_dir():
                path.rmdir()
        runtime.rmdir()


def test_isolated_runtime_dir_never_falls_back_to_user_runtime_dir(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert pathlib.Path(os.environ["XDG_RUNTIME_DIR"]).is_relative_to(tmp_path)
    missing = tmp_path / "missing-runtime"
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(missing))
    assert ssh._private_runtime(os.environ) is None
    assert ssh.command(os.environ) == ssh.PLAIN_COMMAND
    assert ssh_transport._runtime_directory() is None


def test_network_git_sets_ssh_variant_alongside_git_ssh_command(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", files={"seed": "base"}, commit_message="基点")
    launch = command._launch
    seen: list[dict[str, str]] = []

    def fake_launch(argv, **kwargs):
        if argv == ["git", "fetch"]:
            seen.append(dict(kwargs["env"]))
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        return launch(argv, **kwargs)

    monkeypatch.setattr(command, "_launch", fake_launch)
    command.run(["fetch"], cwd=repo, capture_output=True)
    assert len(seen) == 1
    assert seen[0].get("GIT_SSH_VARIANT") == "ssh"
    assert "ServerAliveCountMax=3" in seen[0].get("GIT_SSH_COMMAND", "")
