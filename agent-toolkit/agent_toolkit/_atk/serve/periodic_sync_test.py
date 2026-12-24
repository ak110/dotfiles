import asyncio
import contextlib
import logging
import os
import pathlib
import shlex
import signal
import subprocess
import sys
import threading
import time
from typing import Any

import psutil
import pytest

from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import config, remote_reads, runtime, state, wi_operations
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._testing.git_repository import commit_all, git_output, init_bare_repository, init_repository, run_git
from agent_toolkit._testing.wi_sync_workers import _sync_workers as _sync_workers


def _repositories(root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    remote = init_bare_repository(root / "remote.git")
    peer = init_repository(root / "peer", initial_branch="main", origin=str(remote), commit_message="起点")
    run_git(peer, "push", "-u", "origin", "main")
    notes = root / "notes"
    run_git(root, "clone", str(remote), str(notes))
    for repo, name in ((notes, "local"), (peer, "other")):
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


def _gate(root: pathlib.Path, notes: pathlib.Path, stage: str) -> None:
    """`stage`のGitを、`release`ができるまで止める。止まったことは`entered`で示す。  pyfltr: allow-comment"""
    wait = f"""
touch {shlex.quote((root / "entered").as_posix())}
i=0
while test ! -f {shlex.quote((root / "release").as_posix())} && test "$i" -lt 300; do
    sleep 0.05
    i=$((i+1))
done
"""
    if stage == "rebase":
        # shは子を待つ間に合図の保留を外すため、保留を引き継ぐPythonで書く。  # pyfltr: allow-comment
        script = notes / ".git/hooks/reference-transaction"
        content = f"""#!{sys.executable}
import pathlib, time
root = pathlib.Path({root.as_posix()!r})
if (root / "notes/.git/rebase-merge").exists():
    (root / "entered").touch()
    while not (root / "release").exists():
        time.sleep(0.05)
"""
        script.parent.mkdir(exist_ok=True)
        script.write_text(content, encoding="utf-8")
    elif stage == "push":
        script = notes / ".git/hooks/pre-push"
        script.parent.mkdir(exist_ok=True)
        script.write_text("#!/bin/sh\n" + wait, encoding="utf-8")
    else:
        script = root / "upload"
        if stage == "query":
            command = wait + 'exec git upload-pack "$@"'
        else:
            pack = root / "pack"
            pack.write_text("#!/bin/sh\n" + wait + 'exec "$@"\n', encoding="utf-8")
            pack.chmod(0o755)
            command = f'exec git -c uploadpack.packObjectsHook={shlex.quote(shlex.quote(pack.as_posix()))} upload-pack "$@"'
        script.write_text("#!/bin/sh\n" + command + "\n", encoding="utf-8")
        run_git(notes, "config", "remote.origin.uploadpack", shlex.quote(script.as_posix()))
    script.chmod(0o755)


def _stop_service(workers: list[subprocess.Popen[bytes]]) -> None:
    """systemdがcgroupを止める時と同じく、裏の同期の子孫の全てへSIGTERMを送る。  pyfltr: allow-comment"""
    for worker in workers:
        with contextlib.suppress(psutil.NoSuchProcess):
            process = psutil.Process(worker.pid)
            for member in (process, *process.children(recursive=True)):
                with contextlib.suppress(psutil.NoSuchProcess):
                    member.send_signal(signal.SIGTERM)


@pytest.mark.real_host
@pytest.mark.skipif(os.name != "posix", reason="サービスの停止が裏の同期の子孫へSIGTERMを送るのはsystemdだけである")
@pytest.mark.parametrize("stage", ["query", "receive", "rebase", "push"])
def test_stop_and_restart_periodic_sync(
    tmp_path: pathlib.Path,
    stage: str,
    sync_workers: list[subprocess.Popen[bytes]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """同期の途中でサービスを止めても上限の内に終わり、次の起動が人の操作なしで送受信を終える。  pyfltr: allow-comment"""
    notes, remote = _repositories(tmp_path)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    _gate(tmp_path, notes, stage)
    entered, release = tmp_path / "entered", tmp_path / "release"
    monkeypatch.setattr(runtime, "_BACKGROUND_SYNC_INTERVAL_SECONDS", 0.05)

    async def cycle(*, restart: bool) -> float:
        current = state.ServeState(notes)
        app = serve_app.create_app(notes, config.ServeConfig("127.0.0.1", 28766), current, timing_log_path=tmp_path / "timing")
        await app.startup()
        try:
            async with asyncio.timeout(20):
                while not (background_sync.read_status(notes).get("state") == "synced" if restart else entered.exists()):
                    await asyncio.sleep(0.01)
        finally:
            start = time.monotonic()
            current.request_shutdown()
            if not restart:
                _stop_service(sync_workers)
            await app.shutdown()
        return start

    try:
        start = asyncio.run(cycle(restart=False))
        assert time.monotonic() - start < 5
        if stage == "rebase":
            assert sync_workers[0].poll() is None, "取り込みの途中で止まった"
            release.touch()
        for worker in sync_workers:
            assert worker.wait(timeout=5) == -signal.SIGTERM
        assert time.monotonic() - start < 10
        assert bool(sync_workers) == (stage != "query")
        assert not [
            record.message for record in caplog.records if record.name == runtime.__name__ and record.levelno >= logging.WARNING
        ]
        assert not list((notes / ".git").rglob("*.lock"))
        assert not any((notes / ".git" / path).exists() for path in ("rebase-merge", "rebase-apply", "MERGE_HEAD"))
        assert git_output(notes, "status", "--porcelain") == ""
        assert (notes / "other").exists() == (stage in {"rebase", "push"})
    finally:
        release.touch()
    asyncio.run(cycle(restart=True))
    assert git_output(notes, "status", "--porcelain") == ""
    assert git_output(notes, "rev-parse", "HEAD") == git_output(remote, "rev-parse", "main")
    assert git_output(notes, "rev-parse", "@{u}") == git_output(remote, "rev-parse", "main")
    run_git(notes, "fsck", "--full")
    for name in ("local", "other"):
        assert git_output(remote, "show", f"main:{name}") == name


def test_periodic_sync_starts_worker_only_for_changes(
    tmp_path: pathlib.Path, sync_workers: list[subprocess.Popen[bytes]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """送受信するものがない周期は、先端を1回照会するだけで、最終取得の時刻を進める。  pyfltr: allow-comment"""
    notes, remote = _repositories(tmp_path)
    stop = threading.Event()
    assert background_sync.follow_upstream(notes, stop) is True
    assert git_output(notes, "rev-parse", "HEAD") == git_output(remote, "rev-parse", "main")
    fetched = background_sync.read_status(notes)["last_fetch"]
    launched: list[str] = []
    original = background_sync.git.run

    def record(args: list[str], *positional: Any, **kwargs: Any) -> Any:
        launched.append(args[0])
        return original(args, *positional, **kwargs)

    monkeypatch.setattr(background_sync.git, "run", record)
    assert background_sync.follow_upstream(notes, stop) is False
    assert len(sync_workers) == 1
    assert [name for name in launched if name in {"fetch", "push", "ls-remote"}] == ["ls-remote"]
    assert background_sync.read_status(notes)["last_fetch"] > fetched

    launched.clear()
    stop.set()
    assert background_sync.follow_upstream(notes, stop) is None
    assert not launched


@pytest.mark.real_host
@pytest.mark.skipif(os.name != "posix", reason="サービスの停止が子孫へSIGTERMを送るのはsystemdだけである")
def test_explicit_sync_finishes_integration_when_children_are_stopped(
    tmp_path: pathlib.Path, sync_workers: list[subprocess.Popen[bytes]]
) -> None:
    """画面の更新ボタンの同期も、取り込みの途中の停止で、人が直すrebaseを残さない。  pyfltr: allow-comment"""
    notes, remote = _repositories(tmp_path)
    _gate(tmp_path, notes, "rebase")
    thread = threading.Thread(target=wi_operations.Operations(notes).sync)
    thread.start()
    while not (tmp_path / "entered").exists():
        assert thread.is_alive()
        time.sleep(0.01)
    for member in psutil.Process().children(recursive=True):
        with contextlib.suppress(psutil.NoSuchProcess):
            if member.name() == "git":
                member.send_signal(signal.SIGTERM)
    (tmp_path / "release").touch()
    thread.join()
    assert not (notes / ".git/rebase-merge").exists()
    assert not list((notes / ".git").rglob("*.lock"))
    background_sync.follow_upstream(notes, threading.Event())
    assert git_output(notes, "rev-parse", "HEAD") == git_output(remote, "rev-parse", "main")
    assert not sync_workers or sync_workers[-1].returncode == 0


@pytest.mark.parametrize(
    ("state_name", "code", "expected"),
    [
        ("pending", 0, True),
        ("synced", 0, True),
        ("failed", 3, None),
        ("failed", -signal.SIGTERM, None),
        ("failed", 0, ValueError),
    ],
)
def test_periodic_sync_reports_only_its_own_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, state_name: str, code: int, expected: Any
) -> None:
    """続く保存で残った分、ほかのworkerに任せた周期、停止の合図は、同期の失敗ではない。  pyfltr: allow-comment"""
    notes, _remote = _repositories(tmp_path)
    monkeypatch.delenv(background_sync.DISABLE_BACKGROUND_SYNC_ENV)
    _, status = background_sync._files(notes)

    class Worker:
        returncode = code

        def poll(self) -> int:
            background_sync._report(status, state_name, last_fetch=None, reason="以前の診断")
            return code

    monkeypatch.setattr(background_sync, "_start_worker", lambda *_args: Worker())
    if expected is ValueError:
        with pytest.raises(ValueError, match="以前の診断"):
            background_sync.follow_upstream(notes, threading.Event())
    else:
        assert background_sync.follow_upstream(notes, threading.Event()) is expected


def test_periodic_sync_reports_worker_failure(tmp_path: pathlib.Path, sync_workers: list[subprocess.Popen[bytes]]) -> None:
    notes, _remote = _repositories(tmp_path)
    (notes / "local").write_text("未保存", encoding="utf-8")
    with pytest.raises(ValueError, match="未保存の変更があるため"):
        background_sync.follow_upstream(notes, threading.Event())
    assert len(sync_workers) == 1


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
