import contextlib
import datetime
import hashlib
import multiprocessing
import os
import subprocess
import threading
import time
from pathlib import Path
from unittest import mock

import psutil
import pytest

from agent_toolkit._atk import git_sync, git_sync_lock, wi_save
from agent_toolkit._atk.wi import attachments, background_sync, mutations, sync
from agent_toolkit._common import atomic_file, process_tree
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import stale_lock
from agent_toolkit._testing import git_repository as git

_NAMES = ["20260101-120000-001.md", "20260101-120000-002.md"]
_FIRST, _SECOND = (f"2026/01/{name}" for name in _NAMES)
_OTHER = "2026/01/20260101-120000-003.md"
_NOW = datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC)


def _repository(root: Path, state: str) -> Path:
    remote = git.init_bare_repository(root / "remote.git")
    body = f"---\ntarget_repo: github.com/example/repo\ntype: awi\nstate: {state}\n---\n本文\n"
    notes = git.init_repository(
        root / "notes",
        initial_branch="main",
        origin=str(remote),
        files=dict.fromkeys([_FIRST, _SECOND, _OTHER], body),
        commit_message="base",
    )
    git.run_git(notes, "push", "-u", "origin", "main")
    return notes


def _change(notes: Path, action: str, count: int) -> None:
    mutations.transition_entries(notes, action=action, filenames=_NAMES[:count], now=_NOW, force=action == "remove")


def _interrupt(notes: Path, action: str, count: int, at: str) -> None:
    replace = atomic_file.replace_file
    run = sync.run_git
    indexes = 0

    def after_write(source: str | Path, destination: Path) -> None:
        nonlocal indexes
        if at == "commit-index" and destination == notes / ".git/index":
            indexes += 1
            if indexes == 2:
                os._exit(9)
        replace(source, destination)
        if at == "first" and destination == notes / _FIRST:
            os._exit(9)

    def after_git(args: list[str], cwd: Path, *, forward_error_output: bool = True) -> None:
        run(args, cwd, forward_error_output=forward_error_output)
        if args[0] == at:
            os._exit(9)

    with mock.patch.object(atomic_file, "replace_file", after_write), mock.patch.object(sync, "run_git", after_git):
        if at == "written":
            with mock.patch.object(git_sync, "commit_and_push", side_effect=lambda *_args, **_kwargs: os._exit(9)):
                _change(notes, action, count)
        else:
            _change(notes, action, count)


def _kill(notes: Path, at: str, action: str = "adopt", count: int = 2) -> None:
    process = multiprocessing.get_context("spawn").Process(target=_interrupt, args=(notes, action, count, at))
    process.start()
    process.join()
    assert process.exitcode == 9


@pytest.mark.windows
@pytest.mark.parametrize(
    ("action", "state", "result", "count", "at"),
    [
        ("adopt", "inbox", "adopted", 2, "first"),
        ("adopt", "inbox", "adopted", 1, "written"),
        ("start-processing", "inbox", "processing", 2, "add"),
        ("start-processing", "inbox", "processing", 1, "first"),
        ("return-to-inbox", "processing", "inbox", 2, "written"),
        ("return-to-inbox", "processing", "inbox", 1, "add"),
        ("adopt", "inbox", "adopted", 2, "commit"),
        ("adopt", "inbox", "adopted", 2, "commit-index"),
    ],
)
def test_recover_and_retry(tmp_path: Path, action: str, state: str, result: str, count: int, at: str) -> None:
    notes = _repository(tmp_path, state)
    _kill(notes, at, action, count)
    assert background_sync.run(notes)
    assert not git.git_output(notes, "diff", "--cached")
    if at not in {"commit", "commit-index"}:
        assert not git.git_output(notes, "status", "--porcelain")
        assert git.git_output(notes, "rev-parse", "HEAD") == git.git_output(tmp_path / "remote.git", "rev-parse", "main")
        _change(notes, action, count)
    assert not git.git_output(notes, "status", "--porcelain")
    for path in [_FIRST, _SECOND][:count]:
        remote = git.git_output(tmp_path / "remote.git", "show", f"main:{path}")
        assert f"state: {result}" in remote
        assert (notes / path).read_text(encoding="utf-8").strip() == remote


@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
def test_partial_write_exception(tmp_path: Path, error: type[BaseException]) -> None:
    notes = _repository(tmp_path, "inbox")
    replace = atomic_file.replace_file

    def fail_second(source: str | Path, destination: Path) -> None:
        if destination == notes / _SECOND:
            raise error("second")
        replace(source, destination)

    with mock.patch.object(atomic_file, "replace_file", fail_second), pytest.raises(error, match="second"):
        _change(notes, "adopt", 2)
    assert b"state: adopted" in (notes / _FIRST).read_bytes()
    assert background_sync.run(notes)
    assert not git.git_output(notes, "status", "--porcelain")
    _change(notes, "adopt", 2)
    assert all("state: adopted" in git.git_output(tmp_path / "remote.git", "show", f"main:{p}") for p in [_FIRST, _SECOND])


def test_manual_commit_before_add(tmp_path: Path) -> None:
    notes = _repository(tmp_path, "inbox")
    _kill(notes, "written")
    git.run_git(notes, "commit", "-m", "manual", "--", _FIRST)
    assert background_sync.run(notes)
    assert not git.git_output(notes, "status", "--porcelain")
    assert "state: adopted" in git.git_output(tmp_path / "remote.git", "show", f"main:{_FIRST}")
    assert b"state: inbox" in (notes / _SECOND).read_bytes()


def test_keep_replaced_index_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stale_lock, "DEFAULT_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.01)
    monkeypatch.setattr(stale_lock.psutil, "process_iter", lambda *_args, **_kwargs: iter([]))
    notes = _repository(tmp_path, "inbox")
    _kill(notes, "commit-index")
    lock = notes / ".git/index.lock"
    lock.unlink()
    lock.write_bytes(b"another git")
    assert background_sync.run(notes) is False
    assert lock.read_bytes() == b"another git"
    lock.unlink()
    assert background_sync.run(notes)
    assert not git.git_output(notes, "status", "--porcelain")


def test_save_succeeds_when_its_index_lock_disappears_during_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _repository(tmp_path, "inbox")
    lock = notes / ".git/index.lock"
    same = os.path.samestat
    removed: list[bool] = []

    def disappear(first: os.stat_result, second: os.stat_result) -> bool:
        result = same(first, second)
        if lock.exists() and same(second, lock.stat()):
            lock.unlink()
            removed.append(True)
        return result

    monkeypatch.setattr(os.path, "samestat", disappear)
    _change(notes, "adopt", 1)
    assert removed
    assert "state: adopted" in git.git_output(tmp_path / "remote.git", "show", f"main:{_FIRST}")


def test_release_keeps_an_index_lock_taken_over_by_another_git(tmp_path: Path) -> None:
    notes = _repository(tmp_path, "inbox")
    lock = notes / ".git/index.lock"
    journal = wi_save.Journal(notes)
    journal.directory.mkdir()
    with pytest.raises(FileExistsError), journal.update_index():
        lock.unlink()
        lock.write_bytes(b"another git")
    assert lock.read_bytes() == b"another git"


@pytest.mark.skipif(os.name != "posix", reason="SIGSTOP")
@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.parametrize("operation", ["add", "commit"])
@pytest.mark.parametrize("parent_first", [True, False])
def test_interrupted_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, parent_first: bool) -> None:
    monkeypatch.setattr(stale_lock, "DEFAULT_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.01)
    monkeypatch.setattr(stale_lock.psutil, "process_iter", lambda *_args, **_kwargs: iter([]))
    notes = _repository(tmp_path, "inbox")
    script = notes / (".git/filter" if operation == "add" else ".git/hooks/pre-commit")
    script.write_text(
        '#!/bin/sh\nif test -f .git/index.lock; then kill -STOP "$PPID"; touch .git/paused; fi\ncat\n', encoding="utf-8"
    )
    script.chmod(0o755)
    if operation == "add":
        (notes / ".git/info/attributes").write_text("*.md filter=pause\n", encoding="utf-8")
        git.run_git(notes, "config", "filter.pause.clean", ".git/filter")
    process = multiprocessing.get_context("spawn").Process(target=_change, args=(notes, "adopt", 2))
    process.start()
    assert process.pid
    parent = psutil.Process(process.pid)
    children: list[psutil.Process] = []
    try:
        while True:
            if (notes / ".git/paused").exists():
                children = parent.children()
                if any(child.status() == psutil.STATUS_STOPPED for child in children):
                    break
            assert process.is_alive()
            time.sleep(0.02)
        assert any(child.cmdline()[1] == operation for child in children)
        if not parent_first:
            for child in children:
                child.kill()
            process.join()
            assert process.exitcode == 1
        else:
            process.kill()
            process.join()
            assert not process.is_alive()
            lock = notes / ".git/index.lock"
            identity = lock.stat()
            assert background_sync.run(notes) is False
            assert os.path.samestat(identity, lock.stat())
            assert b"state: adopted" in (notes / _FIRST).read_bytes()
    finally:
        if process.is_alive():
            with contextlib.suppress(psutil.NoSuchProcess):
                children = parent.children(recursive=True)
            process.kill()
            process.join()
        for child in children:
            if child.is_running():
                child.kill()
        assert not process_tree.wait_until_released(children, timeout=float("inf"))
        script.unlink()
        if operation == "add":
            (notes / ".git/info/attributes").unlink()
    other = notes / _OTHER
    other.write_bytes(other.read_bytes() + b"draft")
    assert background_sync.run(notes)
    assert not git.git_output(notes, "diff", "--cached")
    assert git.git_output(notes, "status", "--porcelain") == f"M {_OTHER}"
    assert git.git_output(notes, "rev-parse", "HEAD") == git.git_output(tmp_path / "remote.git", "rev-parse", "main")
    _change(notes, "adopt", 2)
    assert other.read_bytes().endswith(b"draft")
    assert git.git_output(notes, "status", "--porcelain") == f"M {_OTHER}"
    for name in [_FIRST, _SECOND]:
        assert "state: adopted" in git.git_output(tmp_path / "remote.git", "show", f"main:{name}")


def _stop_attachment(notes: Path, path: Path, replace: bool) -> None:
    rename = Path.rename

    def swap(source: Path, destination: Path) -> Path:
        if source == path:
            path.write_bytes(b"newer")
            rename(source, destination)
            os._exit(9)
        return rename(source, destination)

    change = attachments.Changes(
        removed={path.name: hashlib.sha256(b"base").hexdigest()}, added=[(path.name, b"replacement")] if replace else []
    )
    with (
        sync.repo_lock(notes),
        contextlib.nullcontext() if replace else mock.patch.object(Path, "rename", swap),
        change.applied(notes, _NAMES[0]),
    ):
        os._exit(9)


@pytest.mark.parametrize(("replace", "recreate"), [(False, False), (False, True), (True, False)])
def test_recover_removed_attachment(tmp_path: Path, replace: bool, recreate: bool) -> None:
    notes = _repository(tmp_path, "inbox")
    path = notes / "attachments" / _NAMES[0][:-3] / "memo.txt"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"base")
    process = multiprocessing.get_context("spawn").Process(target=_stop_attachment, args=(notes, path, replace))
    process.start()
    process.join()
    assert process.exitcode == 9
    if recreate:
        path.write_bytes(b"manual")
        with pytest.raises(ActionableError, match=path.name):
            sync.synchronize(notes)
        assert path.read_bytes() == b"manual"
        path.rename(tmp_path / path.name)
    assert background_sync.run(notes)
    assert path.read_bytes() == (b"base" if replace else b"newer")


@pytest.mark.parametrize("restage", [False, True])
def test_preserve_manual_edits_and_index_separately(tmp_path: Path, restage: bool) -> None:
    notes = _repository(tmp_path, "inbox")
    for path in [_FIRST, _OTHER]:
        (notes / path).write_bytes((notes / path).read_bytes() + b"staged\r\n")
        git.run_git(notes, "add", path)
    git.run_git(notes, "rm", "--cached", _SECOND)
    before = git.git_output(notes, "ls-files", "-s")
    for path in [_FIRST, _SECOND, _OTHER]:
        (notes / path).write_bytes((notes / path).read_bytes() + b"draft\r\n")
    second = (notes / _SECOND).read_bytes()
    other = (notes / _OTHER).read_bytes()
    _kill(notes, "add")
    (notes / _FIRST).write_bytes(b"manual")
    if restage:
        git.run_git(notes, "add", _FIRST)
    (notes / "unrelated").write_bytes(b"unrelated")
    git.run_git(notes, "add", "unrelated")
    git.run_git(notes, "commit", "-m", "elsewhere", "--", "unrelated")
    with pytest.raises(ActionableError, match=_NAMES[0]):
        sync.synchronize(notes)
    assert (notes / _FIRST).read_bytes() == b"manual"
    assert (notes / _SECOND).read_bytes() == second
    assert (notes / _OTHER).read_bytes() == other
    if restage:
        assert git.git_output(notes, "show", f":{_FIRST}") == "manual"
        assert not git.git_output(notes, "ls-files", _SECOND)
    else:
        assert git.git_output(notes, "ls-files", "-s", "--", "2026") == before
    assert not git.git_output(notes, "diff", "HEAD^", "HEAD", "--", "2026")


def test_retry_without_background_sync(tmp_path: Path) -> None:
    notes = _repository(tmp_path, "inbox")
    other = notes / _OTHER
    other.write_bytes(other.read_bytes() + b"manual")
    _kill(notes, "written")
    _change(notes, "adopt", 2)
    for path in [_FIRST, _SECOND]:
        assert "state: adopted" in git.git_output(tmp_path / "remote.git", "show", f"main:{path}")
    assert other.read_bytes().endswith(b"manual")
    assert git.git_output(notes, "status", "--porcelain") == f"M {_OTHER}"


def test_restore_entry_and_attachment_after_remove(tmp_path: Path) -> None:
    notes = _repository(tmp_path, "inbox")
    attachment = notes / "attachments" / _NAMES[0][:-3] / "memo.txt"
    attachment.parent.mkdir(parents=True)
    attachment.write_bytes(b"memo")
    git.commit_all(notes, "attachment")
    git.run_git(notes, "push")
    _kill(notes, "add", action="remove")
    assert not attachment.exists()
    assert background_sync.run(notes)
    assert attachment.read_bytes() == b"memo"
    assert not git.git_output(notes, "status", "--porcelain")


@pytest.mark.skipif(os.name != "posix", reason="flock")
def test_finished_git_releases_guard_inherited_by_another_process(tmp_path: Path) -> None:
    notes = _repository(tmp_path, "inbox")
    journal = wi_save.Journal(notes)
    journal.directory.mkdir(parents=True)
    with contextlib.ExitStack() as stack:
        with journal.update_index() as guard:
            stack.callback(os.close, os.dup(guard.fileno()))
        assert not (notes / ".git/index.lock").exists()
        with journal.update_index():
            pass


@pytest.mark.parametrize("stage", ["add", "commit"])
def test_save_waits_for_released_index_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.02)
    notes = _repository(tmp_path, "inbox")
    lock = notes / ".git/index.lock"
    original = wi_save.Journal.update_index
    calls = 0
    release_thread: threading.Thread | None = None

    @contextlib.contextmanager
    def inject(self: wi_save.Journal):
        nonlocal calls, release_thread
        calls += 1
        target_call = 1 if stage == "add" else 2
        if calls == target_call:
            lock.write_bytes(b"transient lock")
            release_thread = threading.Thread(target=lambda: (time.sleep(0.08), lock.unlink(missing_ok=True)))
            release_thread.start()
        with original(self) as guard:
            yield guard

    monkeypatch.setattr(wi_save.Journal, "update_index", inject)
    _change(notes, "adopt", 1)
    assert release_thread is not None
    release_thread.join()
    assert not lock.exists()
    assert "state: adopted" in git.git_output(tmp_path / "remote.git", "show", f"main:{_FIRST}")


@pytest.mark.parametrize("stage", ["add", "commit"])
def test_save_reports_uncommitted_when_index_lock_persists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    monkeypatch.setattr(stale_lock, "DEFAULT_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.01)
    monkeypatch.setattr(
        stale_lock,
        "command_context",
        lambda *_args, **_kwargs: stale_lock.LockContext(
            git_operation=lambda: True,
            scan_git=lambda: stale_lock.ProcessScan((stale_lock.ProcessInfo(4242, "git"),), False),
            scan_updaters=lambda: stale_lock.ProcessScan(),
        ),
    )
    notes = _repository(tmp_path, "inbox")
    lock = notes / ".git/index.lock"
    original = wi_save.Journal.update_index
    calls = 0

    @contextlib.contextmanager
    def inject(self: wi_save.Journal):
        nonlocal calls
        calls += 1
        target_call = 1 if stage == "add" else 2
        if calls == target_call:
            lock.write_bytes(b"persistent lock")
        with original(self) as guard:
            yield guard

    monkeypatch.setattr(wi_save.Journal, "update_index", inject)
    with pytest.raises(ActionableError) as caught:
        _change(notes, "adopt", 1)
    assert "今回の依頼は未保存です" in str(caught.value)
    assert "確認結果: git-active" in str(caught.value)
    assert "候補プロセス: git(PID 4242)" in str(caught.value)
    assert caught.value.next_action
    assert lock.read_bytes() == b"persistent lock"
    assert "state: inbox" in git.git_output(tmp_path / "remote.git", "show", f"main:{_FIRST}")
    lock.unlink()
    monkeypatch.setattr(wi_save.Journal, "update_index", original)
    _change(notes, "adopt", 1)
    assert "state: adopted" in git.git_output(tmp_path / "remote.git", "show", f"main:{_FIRST}")


def test_recover_waits_for_released_index_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.02)
    notes = _repository(tmp_path, "inbox")
    _kill(notes, "written")
    lock = notes / ".git/index.lock"
    lock.write_bytes(b"transient lock")
    releaser = threading.Thread(target=lambda: (time.sleep(0.08), lock.unlink(missing_ok=True)))
    releaser.start()
    try:
        wi_save.recover_if_pending(notes)
    finally:
        releaser.join()
    assert not lock.exists()
    assert not git.git_output(notes, "status", "--porcelain")


def test_recover_reports_uncommitted_when_index_lock_persists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stale_lock, "DEFAULT_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.01)
    monkeypatch.setattr(stale_lock.psutil, "process_iter", lambda *_args, **_kwargs: iter([]))
    notes = _repository(tmp_path, "inbox")
    _kill(notes, "written")
    lock = notes / ".git/index.lock"
    lock.write_bytes(b"persistent lock")
    with pytest.raises(ActionableError) as caught:
        _change(notes, "adopt", 1)
    assert "今回の依頼は未保存です" in str(caught.value)
    assert "確認結果: orphan" in str(caught.value)
    assert "候補プロセス: なし" in str(caught.value)
    assert caught.value.next_action
    assert lock.read_bytes() == b"persistent lock"
    lock.unlink()
    _change(notes, "adopt", 1)
    assert "state: adopted" in git.git_output(tmp_path / "remote.git", "show", f"main:{_FIRST}")


@pytest.mark.real_host
@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.parametrize("phase", ["add", "commit", "recover"])
@pytest.mark.parametrize("with_git", [False, True])
def test_index_lock_diagnosis_works_after_hold_timeout_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, with_git: bool
) -> None:
    monkeypatch.setattr(git_sync_lock, "LOCK_HOLD_TIMEOUT_SECONDS", 1.2)
    monkeypatch.setattr(git_sync, "_ROLLBACK_RESERVE_SECONDS", 0.1)
    monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.05)
    monkeypatch.setattr(stale_lock, "scan_update_dotfiles_processes", stale_lock.ProcessScan)
    notes = _repository(tmp_path, "inbox")
    lock = notes / ".git/index.lock"
    if phase == "recover":
        _kill(notes, "written")
        lock.write_bytes(b"persistent lock")
    else:
        original = wi_save.Journal.update_index
        calls = 0

        @contextlib.contextmanager
        def inject(self: wi_save.Journal):
            nonlocal calls
            calls += 1
            if calls == (1 if phase == "add" else 2):
                lock.write_bytes(b"persistent lock")
            with original(self) as guard:
                yield guard

        monkeypatch.setattr(wi_save.Journal, "update_index", inject)

    with contextlib.ExitStack() as stack:
        holder: subprocess.Popen[bytes] | None = None
        if with_git:
            holder = stack.enter_context(
                subprocess.Popen(
                    ["git", "cat-file", "--batch"],
                    cwd=notes,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            )
            stack.callback(holder.wait)
            stack.callback(holder.kill)
            assert holder.pid is not None
        with pytest.raises(ActionableError) as caught:
            _change(notes, "adopt", 1)
        message = str(caught.value)
        assert "今回の依頼は未保存です" in message
        assert caught.value.next_action
        assert lock.read_bytes() == b"persistent lock"
        if with_git:
            assert holder is not None
            assert "確認結果: git-active" in message
            assert f"PID {holder.pid}" in message
        else:
            assert "確認結果: orphan" in message
            assert "候補プロセス: なし" in message


@pytest.mark.real_host
@pytest.mark.skipif(os.name != "posix", reason="SIGSTOP")
@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.parametrize("operation", ["add", "commit"])
@pytest.mark.parametrize("finishes_in_time", [True, False])
def test_recover_waits_for_interrupted_child_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, finishes_in_time: bool
) -> None:
    monkeypatch.setattr(git_sync_lock, "LOCK_HOLD_TIMEOUT_SECONDS", 8.0 if finishes_in_time else 1.2)
    monkeypatch.setattr(git_sync, "_ROLLBACK_RESERVE_SECONDS", 0.1)
    monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.05)
    notes = _repository(tmp_path, "inbox")
    script = notes / (".git/filter" if operation == "add" else ".git/hooks/pre-commit")
    script.write_text(
        '#!/bin/sh\nif test -f .git/index.lock; then kill -STOP "$PPID"; touch .git/paused; fi\ncat\n', encoding="utf-8"
    )
    script.chmod(0o755)
    if operation == "add":
        (notes / ".git/info/attributes").write_text("*.md filter=pause\n", encoding="utf-8")
        git.run_git(notes, "config", "filter.pause.clean", ".git/filter")
    process = multiprocessing.get_context("spawn").Process(target=_change, args=(notes, "adopt", 1))
    process.start()
    assert process.pid
    parent = psutil.Process(process.pid)
    children: list[psutil.Process] = []
    releaser: threading.Thread | None = None
    try:
        while True:
            if (notes / ".git/paused").exists():
                children = parent.children()
                if any(child.status() == psutil.STATUS_STOPPED for child in children):
                    break
            assert process.is_alive()
            time.sleep(0.02)
        git_pids = [child.pid for child in children if child.cmdline()[1] == operation]
        assert git_pids
        process.kill()
        process.join()
        lock = notes / ".git/index.lock"
        identity = lock.stat()
        script.unlink(missing_ok=True)
        if operation == "add":
            (notes / ".git/info/attributes").unlink(missing_ok=True)
        if finishes_in_time:

            def _stop_children() -> None:
                time.sleep(0.2)
                for child in children:
                    with contextlib.suppress(psutil.NoSuchProcess):
                        child.kill()

            releaser = threading.Thread(target=_stop_children)
            releaser.start()
            _change(notes, "adopt", 1)
            assert "state: adopted" in git.git_output(tmp_path / "remote.git", "show", f"main:{_FIRST}")
        else:
            with pytest.raises(ActionableError) as caught:
                _change(notes, "adopt", 1)
            message = str(caught.value)
            assert "今回の依頼は未保存です" in message
            assert "確認結果: git-active" in message
            assert any(f"PID {pid}" in message for pid in git_pids), message
            assert caught.value.next_action
            assert os.path.samestat(identity, lock.stat())
    finally:
        if releaser is not None:
            releaser.join()
        if process.is_alive():
            process.kill()
            process.join()
        for child in children:
            if child.is_running():
                with contextlib.suppress(psutil.NoSuchProcess):
                    child.kill()
        process_tree.wait_until_released(children, timeout=5.0)
        script.unlink(missing_ok=True)
        if operation == "add":
            (notes / ".git/info/attributes").unlink(missing_ok=True)
