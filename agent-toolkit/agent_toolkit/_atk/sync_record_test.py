from __future__ import annotations

import concurrent.futures
import contextlib
import pathlib
import subprocess
import threading
import time
import types
from collections.abc import Callable, Generator

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import git_sync, git_sync_lock, publisher, sync_record
from agent_toolkit._atk.detached_commit import Upstream
from agent_toolkit._atk.wi import background_sync, sync
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import REAL_GIT_CPU, reject_pushes
from agent_toolkit._testing.wi_entry_files import write_awi

pytestmark = REAL_GIT_CPU

_FILENAME = "20261125-090001-001.md"
_OLD = "以前の診断"


@pytest.fixture(name="clones")
def _clones(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, pathlib.Path]:
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", origin=str(remote))
    write_awi(notes, _FILENAME)
    git_repository.commit_all(notes, "base")
    git_repository.run_git(notes, "push", "--quiet", "--set-upstream", "origin", "main")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    return remote, notes


def _commit(notes: pathlib.Path, name: str) -> None:
    (notes / name).write_text(name, encoding="utf-8")
    git_repository.commit_all(notes, name)


def _atk(tmp_path: pathlib.Path, *args: str) -> int:
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", *args], home=tmp_path)
    return result.value.code if isinstance(result.value.code, int) else 1


def _claim(tmp_path: pathlib.Path, _notes: pathlib.Path) -> None:
    assert _atk(tmp_path, "start-processing", "--target-repo=github.com/example/repo", _FILENAME) == 0


def _mutate(_tmp_path: pathlib.Path, notes: pathlib.Path) -> None:
    with sync.Storage().mutation(notes, push_pending=True) as mutation:
        (notes / "new.md").write_text("new", encoding="utf-8")
        mutation.commit("new", ["new.md"])


def _guard(_tmp_path: pathlib.Path, notes: pathlib.Path) -> None:
    with sync.Storage().mutation(notes, push_pending=True) as mutation:
        (notes / "new.md").write_text("new", encoding="utf-8")
        mutation.commit_guarded("new", ["new.md"], lambda: None)


def _background(_tmp_path: pathlib.Path, notes: pathlib.Path) -> None:
    assert background_sync.run(notes)


def _pull(tmp_path: pathlib.Path, _notes: pathlib.Path) -> None:
    assert _atk(tmp_path, "pull") == 0


@pytest.mark.parametrize(
    ("state", "step"),
    [("failed", "fetch"), ("retry-pending", "send"), ("recovery-required", "fetch"), ("failed", None)],
    ids=["fetch", "send", "recovery", "previous-version"],
)
@pytest.mark.parametrize("operation", [_claim, _mutate, _guard, _background, _pull])
def test_every_successful_sync_clears_the_previous_failure(
    clones: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    operation: Callable[[pathlib.Path, pathlib.Path], None],
    state: str,
    step: sync_record.Step | None,
) -> None:
    _remote, notes = clones
    failures = {step: {"state": state, "at": 1.0, "reason": _OLD}} if step else None
    sync_record.write(notes, state, fetched_at=1.0, reason=_OLD, failures=failures)

    operation(tmp_path, notes)

    assert not background_sync.warn_if_unhealthy(notes)
    assert _OLD not in capsys.readouterr().err
    record = background_sync.read_status(notes)
    assert record["state"] == "synced"
    fetched = sync.last_pull_time(notes)
    assert fetched is not None and fetched > 1.0 and fetched == record["last_fetch"]
    assert not background_sync.fetch_is_stale(notes)


def test_failed_send_stays_visible_after_successful_fetch_until_it_is_sent(
    clones: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote, notes = clones
    monkeypatch.setattr(git_sync, "_REMOTE_PUSH_RETRY_DELAYS", ())
    _commit(notes, "mine.md")
    reject_pushes(remote, "protected branch hook declined", times=99)

    assert _atk(tmp_path, "commit") == 1
    shown = capsys.readouterr().err
    assert "protected branch hook declined" in shown and "同期が未回復" not in shown
    monkeypatch.setattr(sync_record, "_shown_reasons", {})
    before = sync.last_pull_time(notes)

    assert _atk(tmp_path, "pull") == 0
    assert "同期が未回復" in capsys.readouterr().err
    record = background_sync.read_status(notes)
    assert record["state"] == "failed" and list(record["failures"]) == ["send"]
    after = sync.last_pull_time(notes)
    assert after is not None and after != before
    assert not background_sync.fetch_is_stale(notes)

    reject_pushes(remote, "", times=0)
    assert _atk(tmp_path, "commit") == 0
    assert "同期が未回復" not in capsys.readouterr().err
    assert background_sync.read_status(notes)["state"] == "synced"


def test_unsaved_change_shown_by_pull_is_recorded_and_not_warned_again(
    clones: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, notes = clones
    peer = tmp_path / "peer"
    git_repository.run_git(tmp_path, "clone", "--quiet", str(remote), str(peer))
    _commit(peer, "shared.md")
    git_repository.run_git(peer, "push", "--quiet")
    (notes / "shared.md").write_text("未保存", encoding="utf-8")

    assert _atk(tmp_path, "pull") == 1

    shown = capsys.readouterr().err
    assert "未保存の変更があるため" in shown and "同期が未回復" not in shown
    record = background_sync.read_status(notes)
    assert record["state"] == "recovery-required" and list(record["failures"]) == ["fetch"]


@pytest.mark.parametrize("operation", ["fetch", "push"])
@pytest.mark.parametrize("foreground", [True, False])
def test_failure_of_an_earlier_background_transfer_does_not_undo_a_later_success(
    clones: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch, operation: str, foreground: bool
) -> None:
    _remote, notes = clones
    _commit(notes, "mine.md")
    waiting, release = threading.Event(), threading.Event()
    git_run = background_sync.git.run
    worker_thread: list[int] = []

    def fail_after_foreground(args, *positional, **kwargs):
        if args[0] == operation and threading.get_ident() in worker_thread:
            waiting.set()
            assert release.wait(30)
            raise subprocess.CalledProcessError(128, args, stderr="認証に失敗")
        return git_run(args, *positional, **kwargs)

    def work() -> bool | None:
        worker_thread.append(threading.get_ident())
        return background_sync.run(notes)

    monkeypatch.setattr(background_sync.git, "run", fail_after_foreground)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(work)
        try:
            assert waiting.wait(30)
            if foreground:
                sync.synchronize(notes)
        finally:
            release.set()
        assert worker.result() is foreground

    record = background_sync.read_status(notes)
    assert record["state"] == ("synced" if foreground else "failed")
    assert background_sync.warn_if_unhealthy(notes) is not foreground


def _push(notes: pathlib.Path) -> None:
    with sync.repo_lock(notes):
        sync.push_pending_commits(notes)


def _receive(notes: pathlib.Path) -> None:
    with sync.repo_lock(notes):
        sync.pull(notes)


def _guarded(notes: pathlib.Path) -> None:
    with sync.repo_lock(notes):
        (notes / "new.md").write_text("new", encoding="utf-8")
        sync.commit_guarded(notes, "new", ["new.md"], lambda: None)


def _claiming(notes: pathlib.Path) -> None:
    with sync.repo_lock(notes):
        (notes / "new.md").write_text("new", encoding="utf-8")
        sync.commit_and_push(notes, "new", ["new.md"], exclusive_claim=True)


def _publisher(notes: pathlib.Path) -> None:
    owner = publisher.Publisher("host", "user", "Linux")
    path = notes / "atk-repository-publishers" / "owner.json"
    with sync.repo_lock(notes):
        publisher._send(notes, Upstream("origin", "refs/heads/main", "refs/remotes/origin/main"), path, None, owner)


@pytest.mark.parametrize(
    ("operation", "command", "step"),
    [
        (_receive, "fetch", "fetch"),
        (_push, "push", "send"),
        (_claiming, "push", "send"),
        (_guarded, "push", None),
        (_publisher, "push", None),
    ],
)
def test_unresponsive_remote_keeps_its_own_diagnosis_after_the_lock_deadline(
    clones: tuple[pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
    operation: Callable[[pathlib.Path], None],
    command: str,
    step: str | None,
) -> None:
    _remote, notes = clones
    if operation is _push:
        _commit(notes, "mine.md")
    before = git_repository.git_output(notes, "rev-parse", "HEAD")
    network = git_command._network_operation
    passed = [0.0]
    hanging = [True]

    def hang(args, index, cwd, capture_output, limit, *rest):
        if not hanging[0]:
            return network(args, index, cwd, capture_output, limit, *rest)
        passed[0] += limit
        raise subprocess.TimeoutExpired(args, limit)

    monkeypatch.setattr(git_command, "time", types.SimpleNamespace(monotonic=lambda: time.monotonic() + passed[0]))
    monkeypatch.setattr(git_command, "_network_operation", hang)
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        operation(notes)

    assert raised.value.cmd[:2] == ["git", command] and raised.value.timeout > 100
    record = sync_record.read(notes)
    if step is None:
        assert not record["failures"]
        assert git_repository.git_output(notes, "rev-parse", "HEAD") == before
    else:
        assert record["state"] == "failed" and list(record["failures"]) == [step]
        assert record["reason"] == git_sync.git_timeout_reason(raised.value)

    hanging[0] = False
    sync.synchronize(notes)
    assert sync_record.read(notes)["state"] == "synced"
    assert not background_sync.warn_if_unhealthy(notes)


class _Pause:
    def __init__(self) -> None:
        self.reached = threading.Event()
        self.release = threading.Event()

    def stop(self) -> None:
        self.reached.set()
        assert self.release.wait(30)

    @contextlib.contextmanager
    def during(self, work: Callable[[], object]) -> Generator[concurrent.futures.Future[object]]:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(work)
            try:
                assert self.reached.wait(30)
                yield running
            finally:
                self.release.set()


def _stop_first_fetch(monkeypatch: pytest.MonkeyPatch, *, failing: bool = True) -> _Pause:
    pause = _Pause()
    original = background_sync._Transfer.fetch
    git_run = background_sync.git.run_quiet

    def fetch(transfer: background_sync._Transfer) -> None:
        if pause.reached.is_set():
            original(transfer)
            return

        def run_quiet(args, *positional, **kwargs):
            if args[0] != "fetch" or "--refmap=" not in args:
                git_run(args, *positional, **kwargs)
                return
            pause.stop()
            if not failing:
                git_run(args, *positional, **kwargs)
                return
            raise subprocess.CalledProcessError(128, args, stderr="Connection reset by peer")

        with monkeypatch.context() as context:
            context.setattr(background_sync.git, "run_quiet", run_quiet)
            original(transfer)

    monkeypatch.setattr(background_sync._Transfer, "fetch", fetch)
    return pause


def test_worker_still_sends_when_only_a_fetch_succeeded_during_its_failed_fetch(
    clones: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, notes = clones
    _commit(notes, "mine.md")
    waited: list[str] = []
    monkeypatch.setattr(
        background_sync,
        "time",
        types.SimpleNamespace(time=time.time, sleep=lambda _seconds: waited.append(sync_record.read(notes)["state"])),
    )
    pause = _stop_first_fetch(monkeypatch)
    with pause.during(lambda: background_sync.run(notes, retry_transient=True)) as worker:
        _receive(notes)
        assert sync_record.read(notes)["state"] == "pending"
        pause.release.set()
        assert worker.result() is True

    assert waited == ["retry-pending"]
    assert git_repository.git_output(remote, "show", "main:mine.md") == "mine.md"
    assert sync_record.read(notes)["state"] == "synced"


def test_worker_records_its_failure_while_another_operation_keeps_the_worktree_lock(
    clones: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _remote, notes = clones
    _commit(notes, "mine.md")
    monkeypatch.setattr(git_sync_lock, "LOCK_WAIT_TIMEOUT_SECONDS", 0.05)
    pause = _Pause()

    def hold() -> None:
        with sync.repo_lock(notes, timeout=30):
            pause.stop()

    with pause.during(hold):
        assert background_sync.run(notes) is False
    record = sync_record.read(notes)
    assert record["state"] == "failed" and "lock" in record["reason"]


def test_refused_send_is_still_warned_after_a_later_fetch_failed_and_recovered(
    clones: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    remote, notes = clones
    monkeypatch.setattr(git_sync, "_REMOTE_PUSH_RETRY_DELAYS", ())
    _commit(notes, "mine.md")
    reject_pushes(remote, "protected branch hook declined", times=99)
    assert background_sync.run(notes) is False
    hidden = remote.rename(remote.with_name("hidden.git"))
    assert background_sync.run(notes) is False
    assert set(sync_record.read(notes)["failures"]) == {"fetch", "send"}
    hidden.rename(remote)
    _receive(notes)
    capsys.readouterr()

    assert background_sync.warn_if_unhealthy(notes)
    assert "protected branch hook declined" in capsys.readouterr().err


def _overlap(remote: pathlib.Path, notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    peer = tmp_path / "peer"
    git_repository.run_git(tmp_path, "clone", "--quiet", str(remote), str(peer))
    _commit(peer, "shared.md")
    git_repository.run_git(peer, "push", "--quiet")
    (notes / "shared.md").write_text("未保存", encoding="utf-8")


def test_unsaved_change_found_after_another_fetch_is_recorded(
    clones: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, notes = clones
    pause = _stop_first_fetch(monkeypatch, failing=False)
    with pause.during(lambda: background_sync.run(notes)) as worker:
        _receive(notes)
        _overlap(remote, notes, tmp_path)
        pause.release.set()
        assert worker.result() is False
    assert sync_record.read(notes)["state"] == "recovery-required"


def test_failure_found_under_the_lock_does_not_undo_a_sync_that_follows_it(
    clones: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, notes = clones
    _overlap(remote, notes, tmp_path)
    pause = _Pause()
    original = background_sync._Transfer.failed

    def failed(transfer, error, **kwargs):
        pause.stop()
        return original(transfer, error, **kwargs)

    monkeypatch.setattr(background_sync._Transfer, "failed", failed)
    with pause.during(lambda: background_sync.run(notes)):
        assert sync_record.read(notes)["state"] == "recovery-required"
        (notes / "shared.md").unlink()
        sync.synchronize(notes)
    assert sync_record.read(notes)["state"] == "synced"


def test_periodic_query_does_not_clear_a_failure_recorded_after_it(
    clones: tuple[pathlib.Path, pathlib.Path], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, notes = clones
    _receive(notes)
    fetched = sync.last_pull_time(notes)
    monkeypatch.delenv(background_sync.DISABLE_BACKGROUND_SYNC_ENV)
    pause = _Pause()
    original = background_sync._differs_from_remote

    def differs(target: pathlib.Path, upstream: Upstream) -> bool:
        found = original(target, upstream)
        pause.stop()
        return found

    monkeypatch.setattr(background_sync, "_differs_from_remote", differs)
    with pause.during(lambda: background_sync.follow_upstream(notes, threading.Event())) as query:
        _overlap(remote, notes, tmp_path)
        with pytest.raises(git_sync.UnsavedChangesError):
            _receive(notes)
        pause.release.set()
        assert query.result() is False
    assert sync_record.read(notes)["state"] == "recovery-required"
    assert sync.last_pull_time(notes) == fetched


def test_worker_failure_for_a_delivered_commit_does_not_report_a_later_local_commit(
    clones: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _remote, notes = clones
    _commit(notes, "mine.md")
    pause = _Pause()

    def push(transfer: background_sync._Transfer) -> None:
        pause.stop()
        raise subprocess.CalledProcessError(128, ["git", "push"], stderr=f"{transfer.head}: 認証に失敗")

    monkeypatch.setattr(background_sync._Transfer, "push", push)
    with pause.during(lambda: background_sync.run(notes)):
        sync.synchronize(notes)
        _commit(notes, "later.md")
    assert sync_record.read(notes)["state"] == "pending"


def test_interrupted_save_that_cannot_be_restored_is_recorded_until_a_sync_succeeds(
    clones: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _remote, notes = clones

    def refuse(_notes: pathlib.Path) -> None:
        raise ActionableError("中断した保存を戻せない", next_action="内容を確かめる")

    with monkeypatch.context() as context:
        context.setattr(background_sync.restore, "save_interrupted", refuse)
        assert background_sync.run(notes) is False
    record = sync_record.read(notes)
    assert (record["state"], record["reason"]) == ("recovery-required", "中断した保存を戻せない")

    sync.synchronize(notes)
    assert sync_record.read(notes)["state"] == "synced"
