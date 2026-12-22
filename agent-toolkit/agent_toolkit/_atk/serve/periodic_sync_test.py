import asyncio
import logging
import os
import pathlib
import shlex
import threading
import time
from typing import Any

import pytest

from agent_toolkit._atk import git_sync_lock
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import config, remote_reads, runtime, state, wi_operations
from agent_toolkit._atk.wi import background_sync, sync
from agent_toolkit._testing.git_repository import commit_all, git_output, init_bare_repository, init_repository, run_git


def _repositories(root: pathlib.Path, *, fast_forward: bool = False) -> tuple[pathlib.Path, pathlib.Path]:
    remote = init_bare_repository(root / "remote.git")
    peer = init_repository(root / "peer", initial_branch="main", origin=str(remote), commit_message="起点")
    run_git(peer, "push", "-u", "origin", "main")
    notes = root / "notes"
    run_git(root, "clone", str(remote), str(notes))
    for repo, name in ((peer if fast_forward else notes, "local"), (peer, "other")):
        (repo / name).write_text(name, encoding="utf-8")
        commit_all(repo, name)
    run_git(peer, "push")
    run_git(notes, "config", "--unset", "remote.origin.url")
    run_git(notes, "config", "extensions.worktreeConfig", "true")
    run_git(notes, "config", "--worktree", "includeIf.onbranch:main.path", "branch")
    directory = notes / ".git"
    run_git(notes, "config", "--file", ".git/branch", f"includeIf.gitdir:{directory.as_posix()}.path", "source")
    run_git(notes, "config", "--file", ".git/source", "remote.origin.url", str(remote))
    assert git_output(notes, "remote", "get-url", "origin") == str(remote)
    return notes, remote


def _snapshot(notes: pathlib.Path) -> dict[pathlib.Path, bytes]:
    return {path.relative_to(notes): path.read_bytes() for path in notes.rglob("*") if path.is_file()}


def _gate(root: pathlib.Path, notes: pathlib.Path, stage: str, monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release = root / "entered", root / "release"
    if stage == "lock":
        acquire = git_sync_lock._RepoLock.acquire

        def observe(lock: git_sync_lock._RepoLock, *args: Any, **kwargs: Any) -> Any:
            if background_sync.PERIODIC_STOP.get() is not None:
                entered.touch()
            return acquire(lock, *args, **kwargs)

        monkeypatch.setattr(git_sync_lock._RepoLock, "acquire", observe)
        return
    wait = f"""
touch {shlex.quote(entered.as_posix())}
i=0
while test ! -f {shlex.quote(release.as_posix())} && test "$i" -lt 300; do
    sleep 0.05
    i=$((i+1))
done
"""
    if stage in {"write", "write-ff", "prepared", "push"}:
        script = notes / ".git/hooks/reference-transaction"
        if stage == "push":
            script = script.with_name("pre-push")
        else:
            # git 2.56は、更新するrefがないfetchでもこのhookを空の入力で呼ぶ。  pyfltr: allow-comment
            wait = 'test "$1" = prepared && test -n "$(cat)" || exit 0\n' + wait
        script.parent.mkdir(exist_ok=True)
        script.write_text("#!/bin/sh\n" + wait, encoding="utf-8", newline="\n")
    else:
        script = root / "upload"
        pack = root / "pack"
        if stage == "query":
            command = wait + 'exec git upload-pack "$@"'
        else:
            received = shlex.quote((root / "received").as_posix())
            delay = wait if stage in {"receive", "shallow", "partial"} else f"touch {received}\n"
            pack.write_text("#!/bin/sh\n" + delay + 'exec "$@"\n', encoding="utf-8", newline="\n")
            pack.chmod(0o755)
            command = f'exec git -c uploadpack.packObjectsHook={shlex.quote(shlex.quote(pack.as_posix()))} upload-pack "$@"'
            if stage == "requery":
                command = f"if test -f {received}; then\n{wait}fi\n" + command
        script.write_text("#!/bin/sh\n" + command + "\n", encoding="utf-8", newline="\n")
        run_git(notes, "config", "remote.origin.uploadpack", shlex.quote(script.as_posix()))
    script.chmod(0o755)


@pytest.mark.real_host
@pytest.mark.parametrize(
    "stage", ["lock", "query", "receive", "requery", "write", "write-ff", "prepared", "push", "shallow", "partial"]
)
def test_stop_and_restart_periodic_sync(
    tmp_path: pathlib.Path, stage: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """別セッションで起動したGitとその子孫を停止し、同じcloneで送受信をやり直す。  pyfltr: allow-comment"""
    if os.name != "posix" and stage in {"prepared", "push", "shallow", "partial"}:
        pytest.skip("GitのSIGTERMによる中断はPOSIXだけが対象")
    notes, remote = _repositories(tmp_path, fast_forward=stage == "write-ff")
    if stage == "shallow":
        (notes / ".git/shallow").write_text(git_output(notes, "rev-parse", "HEAD^") + "\n", encoding="ascii")
    if stage == "partial":
        run_git(notes, "config", "remote.origin.promisor", "true")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    _gate(tmp_path, notes, stage, monkeypatch)
    entered, release = tmp_path / "entered", tmp_path / "release"
    before = _snapshot(notes)
    monkeypatch.setattr(runtime, "_BACKGROUND_SYNC_INTERVAL_SECONDS", 0.05)

    async def cycle(*, restart: bool) -> float:
        current = state.ServeState(notes)
        app = serve_app.create_app(notes, config.ServeConfig("127.0.0.1", 28766), current, timing_log_path=tmp_path / "timing")
        await app.startup()
        try:
            async with asyncio.timeout(12):
                while True:
                    status = background_sync.read_status(notes)
                    assert status.get("state") not in {"failed", "recovery-required"}, status
                    done = status.get("state") == "synced" if restart else entered.exists()
                    if done:
                        break
                    await asyncio.sleep(0.01)
        finally:
            start = time.monotonic()
            current.request_shutdown()
            shutdown = asyncio.create_task(app.shutdown())
            if stage in {"write", "write-ff"} and not restart:
                await asyncio.sleep(0.1)
                assert not shutdown.done()
                release.touch()
            await shutdown
            print(stage, restart, "app.shutdown", time.monotonic() - start)
            assert time.monotonic() - start < 10
        return start

    holder = sync.repo_lock(notes)
    if stage == "lock":
        holder.acquire()
    try:
        start = asyncio.run(cycle(restart=False))
        print(stage, "asyncio.run", time.monotonic() - start)
        assert time.monotonic() - start < 10
        assert not [
            record.message for record in caplog.records if record.name == runtime.__name__ and record.levelno >= logging.WARNING
        ]
        assert not list((notes / ".git").rglob("*.lock"))
        assert not any((notes / ".git" / path).exists() for path in ("rebase-merge", "rebase-apply", "MERGE_HEAD"))
        if stage in {"lock", "query", "receive", "requery"}:
            assert _snapshot(notes) == before
        elif stage == "push":
            assert (notes / "other").read_text(encoding="utf-8") == "other"
        else:
            assert git_output(notes, "status", "--porcelain") == ""
            assert not (notes / "other").exists()
            if stage in {"write", "write-ff"}:
                assert git_output(notes, "rev-parse", "@{u}") == git_output(remote, "rev-parse", "main")
    finally:
        release.touch()
        holder.release()
    asyncio.run(cycle(restart=True))
    assert git_output(notes, "status", "--porcelain") == ""
    assert git_output(notes, "rev-parse", "HEAD") == git_output(remote, "rev-parse", "main")
    assert git_output(notes, "rev-parse", "@{u}") == git_output(remote, "rev-parse", "main")
    run_git(notes, "fsck", "--full")
    for name in ("local", "other"):
        assert git_output(remote, "show", f"main:{name}") == name


@pytest.mark.parametrize("change", ["advance", "repeat", "delete", "return"])
def test_periodic_sync_rechecks_tip_after_receiving(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    notes, remote = _repositories(tmp_path)
    peer = tmp_path / "peer"
    before = _snapshot(notes)
    original = background_sync.git.run
    attempts = 0

    def race(args: list[str], *positional: Any, **kwargs: Any) -> Any:
        nonlocal attempts
        result = original(args, *positional, **kwargs)
        if args[0] == "fetch":
            attempts += 1
            if change == "delete":
                run_git(remote, "update-ref", "-d", "refs/heads/main")
            elif change == "return":
                run_git(remote, "update-ref", "refs/heads/main", "main^")
            elif attempts == 1 or change == "repeat":
                (peer / "extra").write_text(str(attempts), encoding="utf-8")
                commit_all(peer, "追加")
                run_git(peer, "push")
        return result

    monkeypatch.setattr(background_sync.git, "run", race)
    with background_sync.PERIODIC_STOP.set(threading.Event()):
        result = background_sync.run(notes)
    if change in {"delete", "repeat"}:
        assert result is False
        assert attempts == (1 if change == "delete" else 3)
        assert _snapshot(notes) == before
    else:
        assert result is True
        assert git_output(notes, "rev-parse", "HEAD") == git_output(remote, "rev-parse", "main")
        assert (notes / "other").exists() == (change == "advance")
        if change == "advance":
            assert (notes / "extra").read_text(encoding="utf-8") == "1"


@pytest.mark.parametrize("stage", ["warm_index", "preload_entry_texts", "remote"])
def test_shutdown_does_not_wait_for_blocked_read(tmp_path: pathlib.Path, stage: str, monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release, done = threading.Event(), threading.Event(), threading.Event()

    def block(*_args: object) -> None:
        entered.set()
        release.wait(15)
        done.set()

    if stage != "remote":
        monkeypatch.setattr(wi_operations.Operations, stage, block)

    async def cycle() -> float:
        current = state.ServeState(tmp_path)
        app = serve_app.create_app(
            tmp_path, config.ServeConfig("127.0.0.1", 28766), current, timing_log_path=tmp_path / "timing"
        )
        await app.startup()
        task = asyncio.create_task(remote_reads.run(app, block)) if stage == "remote" else None
        try:
            async with asyncio.timeout(5):
                while not entered.is_set():
                    await asyncio.sleep(0.01)
        finally:
            start = time.monotonic()
            current.request_shutdown()
            await app.shutdown()
        if task is not None:
            with pytest.raises(asyncio.CancelledError):
                await task
        return start

    try:
        start = asyncio.run(cycle())
        assert time.monotonic() - start < 10
        assert not done.is_set()
    finally:
        release.set()
        if entered.is_set():
            done.wait()
