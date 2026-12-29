import contextlib
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile

import psutil
import pytest

from agent_toolkit._atk import worktree_usage
from agent_toolkit._atk.ssh import ssh_transport
from agent_toolkit._common import process_tree
from agent_toolkit._git import ssh
from agent_toolkit._testing import git_repository

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIXのSSH共用接続を検証する")


def _cleanup_dir(root: pathlib.Path) -> None:
    for path in root.rglob("*"):
        if path.is_file():
            path.unlink(missing_ok=True)
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_dir():
            path.rmdir()
    root.rmdir()


@pytest.mark.real_host
def test_resident_git_ssh_does_not_block_worktree_collection(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = pathlib.Path(tempfile.mkdtemp(prefix="atk-rt-", dir="/tmp"))
    os.chmod(runtime, 0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    worktree = git_repository.init_repository(tmp_path / "lane-worktree", files={"seed": "base"}, commit_message="基点")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    pid_file = tmp_path / "resident.pid"
    fake_ssh = fake_bin / "ssh"
    fake_ssh.write_text(
        f"""#!/bin/sh
sleep 60 </dev/null >/dev/null 2>&1 &
printf '%s\\n' "$!" > {shlex.quote(str(pid_file))}
""",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}
    cmd = ssh.command(env)
    resident_pid: int | None = None
    try:
        process_tree.run_with_timeout(
            ["sh", "-c", f'{cmd} git@example.invalid "git-upload-pack repo.git"'],
            cwd=worktree,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        resident_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert worktree_usage.process_activity(worktree) is None
    finally:
        if resident_pid is not None:
            with contextlib.suppress(psutil.NoSuchProcess):
                process_tree.reclaim_processes([psutil.Process(resident_pid)])
        _cleanup_dir(runtime)


@pytest.mark.real_host
def test_live_process_inside_worktree_still_blocks_collection(tmp_path: pathlib.Path) -> None:
    worktree = git_repository.init_repository(tmp_path / "lane-worktree", files={"seed": "base"}, commit_message="基点")
    with process_tree.process_scope(
        [sys.executable, "-c", "import time; time.sleep(60)"], cwd=worktree, stdin=subprocess.DEVNULL
    ) as holder:
        reason = worktree_usage.process_activity(worktree)
        assert reason is not None and f"pid={holder.pid}" in reason


def test_ssh_transport_does_not_fall_back_when_xdg_runtime_dir_is_set(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "missing-runtime"
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(missing))
    assert ssh_transport._runtime_directory() is None
