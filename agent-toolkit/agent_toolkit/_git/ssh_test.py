import contextlib
import os
import pathlib
import shlex
import subprocess
import tempfile
import time

import psutil
import pytest

from agent_toolkit._common import process_tree
from agent_toolkit._git import command, ssh
from agent_toolkit._testing import git_repository

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIXのSSH共用接続を検証する")


def _short_runtime(monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    root = pathlib.Path(tempfile.mkdtemp(prefix="atk-rt-", dir="/tmp"))
    os.chmod(root, 0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root))
    return root


def _cleanup_dir(root: pathlib.Path) -> None:
    for path in root.rglob("*"):
        if path.is_file():
            path.unlink(missing_ok=True)
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_dir():
            path.rmdir()
    root.rmdir()


def test_ssh_command_runs_from_root_and_preserves_multiplexing_config(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _short_runtime(monkeypatch)
    worktree = tmp_path / "lane-worktree"
    worktree.mkdir()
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
            check=True,
        )
        assert completed.returncode == 0
        lines = recorded.read_text(encoding="utf-8").splitlines()
        assert lines[0] == "/"
        assert "-F" in lines and str(configs[0]) in lines
        assert lines[-2:] == ["git@example.invalid", "git-upload-pack repo.git"]
        resident_pid = int(pid_file.read_text(encoding="utf-8").strip())
        if pathlib.Path("/proc").is_dir():
            assert pathlib.Path(f"/proc/{resident_pid}/cwd").resolve() == pathlib.Path("/")
    finally:
        if resident_pid is not None:
            with contextlib.suppress(psutil.NoSuchProcess):
                process_tree.reclaim_processes([psutil.Process(resident_pid)])
        _cleanup_dir(runtime)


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
        _cleanup_dir(runtime)


def test_isolated_runtime_dir_never_falls_back_to_user_runtime_dir(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert pathlib.Path(os.environ["XDG_RUNTIME_DIR"]).is_relative_to(tmp_path)
    missing = tmp_path / "missing-runtime"
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(missing))
    assert ssh._private_runtime(os.environ) is None
    assert ssh.command(os.environ) == ssh.PLAIN_COMMAND
    # env={}のようにXDG_RUNTIME_DIRを落とした呼び出しでも、試験隔離中は/run/user/<uid>へ書かない。
    # pyfltr: allow-comment(判断の理由)
    assert ssh._private_runtime({}) is None
    assert ssh.command({}) == ssh.PLAIN_COMMAND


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


_REJECTED = "ERROR: Unknown public SSH key."


@pytest.mark.parametrize("valid_key", [True, False])
def test_rejected_shared_connection_is_replaced_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, valid_key: bool
) -> None:
    runtime = _short_runtime(monkeypatch)
    remote = git_repository.init_repository(tmp_path / "remote", initial_branch="main", files={"seed": "1"}, commit_message="1")
    repo = tmp_path / "repo"
    git_repository.run_git(tmp_path, "clone", "--quiet", str(remote), str(repo))
    git_repository.run_git(repo, "remote", "set-url", "origin", f"git@example.invalid:{remote}")
    (remote / "seed").write_text("2", encoding="utf-8")
    advanced = git_repository.commit_all(remote, "2")
    shared = tmp_path / "shared"
    shared.touch()
    log = tmp_path / "log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_ssh = fake_bin / "ssh"
    fake_ssh.write_text(
        f"""#!/bin/sh
case " $* " in
*" -O stop "*) echo stop >> {shlex.quote(str(log))}; rm -f {shlex.quote(str(shared))}; exit 0;;
*" ControlPath=none "*) kind=fresh; stale=0;;
*) kind=shared; stale=0; [ -e {shlex.quote(str(shared))} ] && stale=1;;
esac
echo "$kind" >> {shlex.quote(str(log))}
if [ "$stale" = 1 ] || [ {int(valid_key)} = 0 ]; then echo {shlex.quote(_REJECTED)} >&2; exit 255; fi
for last; do :; done
exec sh -c "$last"
""",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    try:
        result = command.run(["fetch", "origin"], cwd=repo, capture_output=True, text=True)
        assert log.read_text(encoding="utf-8").split() == ["shared", "stop", "fresh"]
        if not valid_key:
            assert result.returncode != 0 and _REJECTED in result.stderr
            return
        assert result.returncode == 0, result.stderr
        assert git_repository.git_output(repo, "rev-parse", "origin/main") == advanced
        assert command.run(["push", "origin", "HEAD:refs/heads/topic"], cwd=repo, capture_output=True).returncode == 0
        assert log.read_text(encoding="utf-8").split() == ["shared", "stop", "fresh", "shared"]
        assert git_repository.git_output(remote, "rev-parse", "topic") == git_repository.git_output(repo, "rev-parse", "HEAD")
    finally:
        _cleanup_dir(runtime)
