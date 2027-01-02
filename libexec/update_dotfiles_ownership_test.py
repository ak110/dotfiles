import contextlib
import os
import pathlib
import shlex
import signal
import subprocess
import sys
from typing import Any

import psutil
import pytest
from agent_toolkit._git import stale_lock
from agent_toolkit._testing import late_descendant
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_dotfiles  # noqa: E402
    import update_dotfiles_git  # noqa: E402
    import update_dotfiles_process  # noqa: E402
    import update_dotfiles_runtime  # noqa: E402
    import update_dotfiles_stashing  # noqa: E402
    from update_dotfiles_test_helpers import (  # noqa: E402
        _REAL_UPDATE_GIT_WITH_RECOVERY,
        _REPOSITORY_ATK_BIN,
        UPDATE_FIXTURES,
        _create_git_pair,
        _dirty_snapshot,
        _git,
        _PacedTime,
        _prepare_dirty,
        _push_upstream_change,
        _UnreadableGitProcess,
        _wait_process_ready,
    )

globals().update(UPDATE_FIXTURES)


def test_update_skips_when_git_process_scan_is_denied(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    local, seed, _remote = _create_git_pair(tmp_path)
    (local / "tracked.txt").write_text("dirty\n", encoding="utf-8")
    (seed / "tracked.txt").write_text("upstream\n", encoding="utf-8")
    _git(seed, "add", "tracked.txt")
    _git(seed, "commit", "-m", "upstream")
    _git(seed, "push")
    head = _git(local, "rev-parse", "HEAD")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    monkeypatch.setattr(update_dotfiles_process, "run_git_pull", lambda *_args, **_kwargs: pytest.fail("プル開始"))
    monkeypatch.setattr(
        stale_lock.psutil, "process_iter", lambda *_args, **_kwargs: iter([_UnreadableGitProcess(pid=os.getpid())])
    )

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 5, timeout=30) == 1
    assert _git(local, "rev-parse", "HEAD") == head
    assert (local / "tracked.txt").read_text(encoding="utf-8") == "dirty\n"
    assert not _git(local, "for-each-ref", "--format=%(refname)", "refs/worktree")


def test_update_completes_while_git_of_another_user_runs(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    local, seed, _remote = _create_git_pair(tmp_path)
    latest = _push_upstream_change(local, seed)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    monkeypatch.setattr(
        stale_lock.psutil,
        "process_iter",
        lambda *_args, **_kwargs: iter([_UnreadableGitProcess(pid=os.getpid(), owner="another-user")]),
    )

    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 5, timeout=30) == 0
    assert _git(local, "rev-parse", "HEAD") == latest


@pytest.mark.skipif(sys.platform == "win32", reason="使用中cwdの削除はPOSIX上で検証する")
def test_update_ignores_unrelated_git_with_removed_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    local, _seed, _remote = _create_git_pair(tmp_path)
    directory = tmp_path / "unrelated-git-cwd"
    directory.mkdir()
    ready, release = tmp_path / "ready", tmp_path / "release"
    gate = tmp_path / "gate.py"
    gate.write_text(
        "import pathlib, sys, time\n"
        "ready, release = map(pathlib.Path, sys.argv[1:])\n"
        "ready.touch()\n"
        "deadline = time.monotonic() + 30\n"
        "while not release.exists() and time.monotonic() < deadline: time.sleep(0.02)\n",
        encoding="utf-8",
    )
    alias = "!" + " ".join(shlex.quote(str(value)) for value in (sys.executable, gate, ready, release))
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    monkeypatch.setattr(update_dotfiles_git, "_update_owned_git", lambda *_args, **_kwargs: 0)
    with subprocess.Popen(
        ["git", "-C", str(directory), "-c", f"alias.wait={alias}", "wait"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as process:
        try:
            _wait_process_ready(process, ready)
            snapshot = next(candidate for candidate in psutil.process_iter(["name", "cmdline"]) if candidate.pid == process.pid)
            directory.rmdir()
            assert snapshot.cwd() == str(directory)

            scans = iter([[], [snapshot]])
            monkeypatch.setattr(stale_lock.psutil, "process_iter", lambda *_args, **_kwargs: iter(next(scans)))

            assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=5) == 0
        finally:
            release.touch()
            stdout, stderr = process.communicate()
    assert process.returncode == 0, (stdout, stderr)
    assert not list((local / ".git").glob("update-dotfiles-index-*"))


def _lockless_release(tmp_path: pathlib.Path) -> pathlib.Path:
    return tmp_path / "lockless-release"


def _finish_lockless_git(tmp_path: pathlib.Path, process: subprocess.Popen[str]) -> None:
    _lockless_release(tmp_path).touch()
    process.communicate()


def _start_lockless_git(tmp_path: pathlib.Path, local: pathlib.Path, *, linger: float) -> subprocess.Popen[str]:
    ready = tmp_path / "lockless-ready"
    gate = tmp_path / "lockless_gate.py"
    gate.write_text(
        "import pathlib, sys, time\n"
        "ready, release = map(pathlib.Path, sys.argv[1:3])\n"
        "ready.touch()\n"
        "deadline = time.monotonic() + float(sys.argv[3])\n"
        "while not release.exists() and time.monotonic() < deadline: time.sleep(0.02)\n",
        encoding="utf-8",
    )
    release = _lockless_release(tmp_path)
    values = (sys.executable, gate, ready, release, linger)
    alias = "!" + " ".join(shlex.quote(str(value).replace("\\", "/")) for value in values)
    process = subprocess.Popen(
        ["git", "-C", str(local), "-c", f"alias.linger={alias}", "linger"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    _wait_process_ready(process, ready)
    return process


def _git_pids(process: subprocess.Popen[str]) -> set[int]:
    root = psutil.Process(process.pid)
    return {p.pid for p in [root, *root.children(recursive=True)] if p.name().lower() in {"git", "git.exe"}}


@pytest.mark.windows
def test_update_waits_for_lockless_git_to_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local, seed, _remote = _create_git_pair(tmp_path)
    upstream = _push_upstream_change(local, seed)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    process = _start_lockless_git(tmp_path, local, linger=30)
    monkeypatch.setattr(update_dotfiles_git, "time", _PacedTime(_lockless_release(tmp_path).touch))
    try:
        git_pids = _git_pids(process)
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 0
        assert process.poll() is not None
    finally:
        _finish_lockless_git(tmp_path, process)
    stderr = capsys.readouterr().err
    assert "ロックを持たない実行中のgitの終了を待っています" in stderr
    assert any(f"PID {pid}）" in stderr for pid in git_pids)
    assert "未完了" not in stderr
    assert _git(local, "rev-parse", "HEAD") == upstream


def test_update_waits_again_for_git_started_before_lock(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    local, seed, _remote = _create_git_pair(tmp_path)
    upstream = _push_upstream_change(local, seed)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    locked = update_dotfiles_git._locked_git_index
    processes: list[subprocess.Popen[str]] = []
    wait = update_dotfiles_git._wait_for_git_processes

    def start_git_before_lock(index: pathlib.Path, *, wait_seconds: float) -> contextlib.AbstractContextManager[None]:
        if not processes:
            processes.append(_start_lockless_git(tmp_path, local, linger=30))
        return locked(index, wait_seconds=wait_seconds)

    def wait_without_lock(deadline: float) -> str | bool:
        assert not (local / ".git/index.lock").exists()
        _lockless_release(tmp_path).touch()
        return wait(deadline)

    monkeypatch.setattr(update_dotfiles_git, "_locked_git_index", start_git_before_lock)
    monkeypatch.setattr(update_dotfiles_git, "_wait_for_git_processes", wait_without_lock)
    try:
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 0
    finally:
        for process in processes:
            _finish_lockless_git(tmp_path, process)
    assert _git(local, "rev-parse", "HEAD") == upstream


@pytest.mark.parametrize("published", [False, True])
def test_saved_log_separates_git_wait_from_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, published: bool
) -> None:
    local, _seed, _remote = _create_git_pair(tmp_path)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    clock = _PacedTime()
    monkeypatch.setattr(update_dotfiles_git, "time", clock)
    fetch = stale_lock.ProcessInfo(41, "git", ("git", "-c", "http.extraHeader=Authorization: Bearer fake-token", "fetch"))
    commit = stale_lock.ProcessInfo(42, "git", ("git", "commit"))
    scans = iter([(fetch,), (fetch,), (), (commit,), ()])
    monkeypatch.setattr(update_dotfiles_git, "_scan_git_processes", lambda: stale_lock.ProcessScan(next(scans)))

    def update(*_args: object, **_kwargs: object) -> int:
        clock.offset += 3
        return 0

    monkeypatch.setattr(update_dotfiles_git, "_update_to_published_head" if published else "_update_owned_git", update)
    with update_dotfiles_runtime.configure_persistent_log("test"):
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30, published_head="a" * 40 if published else None) == 0
    log = update_dotfiles_runtime.LOG_PATH.read_text(encoding="utf-8")
    (waited,) = [line for line in log.splitlines() if "終了待ちの合計" in line]
    assert "（0.3秒）" in waited
    assert "fetch" in waited and "（PID 41）" in waited and "git commit（PID 42）" in waited
    assert "fake-token" not in log
    assert "待ちを除くGit更新（3.0秒）" in log


@pytest.mark.windows
def test_update_skips_when_lockless_git_outlives_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local, seed, _remote = _create_git_pair(tmp_path)
    head = _git(local, "rev-parse", "HEAD")
    _push_upstream_change(local, seed)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    monkeypatch.setattr(update_dotfiles_process, "run_git_pull", lambda *_args, **_kwargs: pytest.fail("プル開始"))
    process = _start_lockless_git(tmp_path, local, linger=60)
    paced = _PacedTime()
    monkeypatch.setattr(update_dotfiles_git, "time", paced)
    try:
        git_pids = _git_pids(process)
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=1) == 1
        assert process.poll() is None
    finally:
        _finish_lockless_git(tmp_path, process)
    assert paced.offset >= 1
    stderr = capsys.readouterr().err
    assert "ロックを持たない実行中のgitの終了を待っています" in stderr
    assert any(f"PID {pid}）" in stderr for pid in git_pids)
    assert update_dotfiles_git.skip_message("既存のGit操作が進行中", True, None) in stderr
    assert _git(local, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("state", ["MERGE_HEAD", "rebase-merge"])
def test_update_skips_without_waiting_during_git_state_operation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    local, _seed, _remote = _create_git_pair(tmp_path)
    marker = local / ".git" / state
    if state == "rebase-merge":
        marker.mkdir()
    else:
        marker.write_text(_git(local, "rev-parse", "HEAD") + "\n", encoding="utf-8")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    monkeypatch.setattr(update_dotfiles_git, "_update_owned_git", lambda *_args, **_kwargs: pytest.fail("変更開始"))
    process = _start_lockless_git(tmp_path, local, linger=30)
    try:
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=30) == 1
    finally:
        _finish_lockless_git(tmp_path, process)
    stderr = capsys.readouterr().err
    assert "終了を待っています" not in stderr
    assert update_dotfiles_git.skip_message("既存のGit操作が進行中", state, None) in stderr


@pytest.mark.parametrize("phase", ["pre-commit", "editor", "commit-a"])
@pytest.mark.parametrize("scope", ["same", "other-worktree", "unrelated"])
def test_update_skips_while_git_commit_in_progress(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    phase: str,
    scope: str,
) -> None:
    local, seed, _remote = _create_git_pair(tmp_path)
    target = local
    if scope == "other-worktree":
        target = tmp_path / "other"
        _git(local, "worktree", "add", "-b", "other", str(target))
    elif scope == "unrelated":
        target = seed
    _prepare_dirty(local)
    original = _dirty_snapshot(local)
    ready, release = tmp_path / "ready", tmp_path / "release"
    gate = tmp_path / "gate.py"
    gate.write_text(
        "import pathlib, sys, time\n"
        "ready, release, tracked = map(pathlib.Path, sys.argv[1:4])\n"
        "original = tracked.read_bytes()\n"
        "if sys.argv[4] == 'pre-commit': tracked.write_bytes(b'base\\n')\n"
        "ready.touch()\n"
        "deadline = time.monotonic() + 30\n"
        "while not release.exists() and time.monotonic() < deadline: time.sleep(0.02)\n"
        "tracked.write_bytes(original)\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    command = " ".join(
        shlex.quote(str(value).replace("\\", "/"))
        for value in (
            sys.executable,
            gate,
            ready,
            release,
            local / "tracked.txt",
            phase,
        )
    )
    env = dict(os.environ)
    if phase == "editor":
        env["GIT_EDITOR"] = command
        arguments = ["commit"]
    else:
        hook = local / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\n" + command + "\n", encoding="utf-8", newline="\n")
        hook.chmod(0o755)
        arguments = ["commit", *(["-a"] if phase == "commit-a" else []), "-m", "同期点"]
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", target)
    monkeypatch.setattr(update_dotfiles_stashing, "sweep_backups", lambda: pytest.fail("変更開始"))
    monkeypatch.setattr(stale_lock, "DEFAULT_WAIT_SECONDS", 0.0)
    if scope != "same":
        monkeypatch.setattr(update_dotfiles_git, "_update_owned_git", lambda *_args, **_kwargs: 0)
    with subprocess.Popen(
        ["git", "-C", str(local), *arguments],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as process:
        try:
            _wait_process_ready(process, ready)
            before = _dirty_snapshot(local)
            assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=5) == int(scope == "same")
            assert _dirty_snapshot(local) == before
        finally:
            release.touch()
            stdout, stderr = process.communicate()
    assert process.returncode != 0, (stdout, stderr)
    assert _dirty_snapshot(local) == original
    assert not list((local / ".git").glob("update-dotfiles-index-*"))


@pytest.mark.usefixtures("real_stash_runtime")
@pytest.mark.parametrize("commit_all", [False, True])
def test_update_holds_index_lock_against_later_git_operation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    commit_all: bool,
) -> None:

    template = tmp_path / "empty-template"
    template.mkdir()
    monkeypatch.setenv("GIT_TEMPLATE_DIR", str(template))
    local, _seed, _remote = _create_git_pair(tmp_path)
    _prepare_dirty(local)
    before = _dirty_snapshot(local)
    other = tmp_path / "other"
    _git(local, "worktree", "add", "-b", "other", str(other))
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)

    def later_commit(*_args: object, **_kwargs: object) -> int:
        result = subprocess.run(
            ["git", "-C", str(local), "commit", *(["-a"] if commit_all else []), "-m", "後発"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert result.returncode != 0
        assert "index.lock" in result.stderr
        (other / "other.txt").write_text("other\n", encoding="utf-8")
        _git(other, "add", "other.txt")
        _git(other, "commit", "-m", "別worktree")
        return 0

    monkeypatch.setattr(update_dotfiles_process, "run_git_pull", later_commit)
    assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=5) == 0
    assert _dirty_snapshot(local) == before
    assert (other / "other.txt").read_text(encoding="utf-8") == "other\n"
    assert not (local / ".git" / "index.lock").exists()
    assert "GIT_INDEX_FILE" not in update_dotfiles_runtime.child_env()


@pytest.mark.parametrize("outcome", ["success", "failure", "interrupt", "publish-failure", "stat-failure"])
def test_update_recovers_index_after_interrupted_git_change(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    outcome: str,
) -> None:
    local, _seed, _remote = _create_git_pair(tmp_path)
    _prepare_dirty(local)
    other = tmp_path / "other"
    _git(local, "worktree", "add", "-b", "other", str(other))
    other_index = pathlib.Path(_git(other, "rev-parse", "--git-path", "index"))
    other_lock = other_index.with_name("index.lock")
    other_lock.write_bytes(b"other owner")
    before_other = _dirty_snapshot(other)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)

    def change(*_args: object, **_kwargs: object) -> int:
        assert update_dotfiles_process.run_git_change("add", "tracked.txt")
        if outcome == "interrupt":
            raise KeyboardInterrupt
        if outcome == "publish-failure":

            def fail_publish(*_args: object, **_kwargs: object) -> None:
                raise OSError("インデックス公開失敗")

            monkeypatch.setattr(update_dotfiles.os, "replace", fail_publish)
        if outcome == "stat-failure":
            original_stat = pathlib.Path.stat
            failed = False

            def fail_stat(path: pathlib.Path, **kwargs: Any) -> os.stat_result:
                nonlocal failed
                if path == local / ".git" / "index.lock" and not failed:
                    failed = True
                    raise OSError("ロック確認失敗")
                return original_stat(path, **kwargs)

            monkeypatch.setattr(pathlib.Path, "stat", fail_stat)
        if outcome == "failure":
            assert not update_dotfiles_process.run_git_change("restore", "--", "missing-file")
            return 1
        return 0

    monkeypatch.setattr(update_dotfiles_git, "_update_owned_git", change)
    with update_dotfiles_runtime.configure_persistent_log("test"):
        if outcome == "interrupt":
            with pytest.raises(KeyboardInterrupt):
                _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=5)
        else:
            assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=5) == int(outcome != "success")
        assert ("tracked.txt" in _git(local, "diff", "--cached", "--name-only")) == (
            outcome not in {"publish-failure", "stat-failure"}
        )
        assert (local / "tracked.txt").read_text(encoding="utf-8") == "unstaged\n"
        assert other_lock.read_bytes() == b"other owner"
        assert _dirty_snapshot(other) == before_other
        assert not (local / ".git" / "index.lock").exists()
        assert not list((local / ".git").glob("update-dotfiles-index-*"))
        if outcome == "failure":
            log = update_dotfiles_runtime.LOG_PATH.read_text(encoding="utf-8")
            assert "git restore -- missing-file: exit=1" in log
            assert "pathspec" in log


@pytest.mark.parametrize("race", ["started-before-lock", "foreign-lock", "copy-interrupt"])
def test_update_preserves_index_when_ownership_is_not_ready(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    race: str,
) -> None:
    local, _seed, _remote = _create_git_pair(tmp_path)
    _prepare_dirty(local)
    before = _dirty_snapshot(local)
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", local)
    monkeypatch.setattr(update_dotfiles_git, "_update_owned_git", lambda *_args, **_kwargs: pytest.fail("変更開始"))
    lock = local / ".git" / "index.lock"
    if race == "started-before-lock":
        calls: list[int] = []

        def started_after_first_check() -> bool:
            calls.append(1)
            return len(calls) > 1

        monkeypatch.setattr(update_dotfiles_git, "_git_operation_in_progress", started_after_first_check)
    elif race == "foreign-lock":
        monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.01)
        lock.write_bytes(b"foreign")
        stale_lock.write_record(lock.parent, lock.with_name("index"), lock.stat())
    else:

        def interrupt_copy(source: pathlib.Path, destination: pathlib.Path, **_kwargs: object) -> None:
            del source
            destination.write_bytes(b"partial index")
            raise KeyboardInterrupt

        monkeypatch.setattr(update_dotfiles_git.shutil, "copyfile", interrupt_copy)
    if race == "copy-interrupt":
        with pytest.raises(KeyboardInterrupt):
            _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=5)
    else:
        assert _REAL_UPDATE_GIT_WITH_RECOVERY(1, 4, timeout=1) == 1
    assert _dirty_snapshot(local) == before
    assert not [path for path in (local / ".git").glob("update-dotfiles-index-*") if path.name != stale_lock.RECORD_NAME]
    if race == "foreign-lock":
        assert lock.read_bytes() == b"foreign"
    else:
        assert not lock.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIXの実SIGTERMによるプロセス中断を検証する")
def test_update_recovers_index_after_sigterm(tmp_path: pathlib.Path) -> None:
    local, _seed, _remote = _create_git_pair(tmp_path)
    _prepare_dirty(local)
    ready = tmp_path / "ready"
    runner = tmp_path / "interrupt_update.py"
    runner.write_text(
        "import importlib.util, pathlib, sys, time\n"
        f"sys.path.insert(0, {str(_REPOSITORY_ATK_BIN.parents[1])!r})\n"
        f"sys.path.insert(0, {str(pathlib.Path(update_dotfiles.__file__).parent)!r})\n"
        f"spec = importlib.util.spec_from_file_location('update_dotfiles', {update_dotfiles.__file__!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules[spec.name] = module\n"
        "spec.loader.exec_module(module)\n"
        f"module.update_dotfiles_runtime.DOTFILES_ROOT = pathlib.Path({str(local)!r})\n"
        "def change(*args, **kwargs):\n"
        "    assert module.update_dotfiles_process.run_git_change('add', 'tracked.txt')\n"
        f"    pathlib.Path({str(ready)!r}).touch()\n"
        f"    exec({late_descendant.held_source(tmp_path / 'interrupt.release')!r})\n"
        "module.update_dotfiles_git._update_owned_git = change\n"
        "module.update_dotfiles_git.update_git_with_recovery(1, 4, timeout=5)\n",
        encoding="utf-8",
    )
    with subprocess.Popen(
        [sys.executable, str(runner)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as process:
        try:
            _wait_process_ready(process, ready)
            process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate()
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
    assert process.returncode != 0, (stdout, stderr)
    assert not (local / ".git" / "index.lock").exists()
    assert not list((local / ".git").glob("update-dotfiles-index-*"))
    assert "tracked.txt" in _git(local, "diff", "--cached", "--name-only")
    _git(local, "add", "untracked.txt")


def _distribution(tmp_path: pathlib.Path, folder: str = "plugin-input") -> pathlib.Path:
    root = tmp_path / folder / "agent-toolkit"
    (root / "agent_toolkit").mkdir(parents=True)
    (root / "agent_toolkit/__init__.py").write_text("raise ImportError('配布物のagent_toolkitを読んだ')\n", encoding="utf-8")
    return root


def test_child_env_drops_a_distribution_pythonpath(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = tmp_path / "user-lib"
    inside = update_dotfiles_runtime.DOTFILES_ROOT / "agent-toolkit"
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(_distribution(tmp_path)), str(other), str(inside)]))
    assert update_dotfiles_runtime.child_env()["PYTHONPATH"] == os.pathsep.join([str(other), str(inside)])


def test_child_env_drops_a_published_release_inside_the_checkout(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(_distribution(tmp_path, ".local-plugin-marketplace/releases/0123")))
    assert "PYTHONPATH" not in update_dotfiles_runtime.child_env()


def test_codex_snapshot_through_child_env_ignores_a_distribution_pythonpath(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = update_dotfiles_runtime.DOTFILES_ROOT
    source = (
        "import pathlib,sys\n"
        "from pytools._internal import codex_plugin_manifests as m\n"
        "sys.stdout.write(m._outputs(pathlib.Path(sys.argv[1]))[m.MCP_CODEX_TARGET])\n"
    )
    monkeypatch.delenv("PYTHONPATH", raising=False)
    expected = subprocess.run(
        [sys.executable, "-c", source, str(root)],
        env=update_dotfiles_runtime.child_env(),
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert expected.returncode == 0, expected.stderr
    monkeypatch.setenv("PYTHONPATH", str(_distribution(tmp_path)))
    actual = subprocess.run(
        [sys.executable, "-c", source, str(root)],
        env=update_dotfiles_runtime.child_env(),
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert actual.returncode == 0, actual.stderr
    assert actual.stdout == expected.stdout
