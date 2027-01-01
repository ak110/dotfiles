import concurrent.futures
import contextlib
import datetime
import pathlib
import queue
import re
import subprocess
import sys
import threading
import time
import types

import filelock
import pytest

from agent_toolkit._atk import config_settings, sync_record
from agent_toolkit._atk.wi import background_sync, sync
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._common import windows_job
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.git_sync_support import UPSTREAM
from agent_toolkit._testing.wi_entry_files import write_awi


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="フックを所有するWindows Jobの終了が、所属プロセスを止める条件で確かめる")
@pytest.mark.timeout(120)
def test_sync_started_by_a_hook_finishes_after_the_hook_job_ends(tmp_path, monkeypatch):
    notes = git_repository.init_repository(tmp_path / "notes")
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    (notes / "item.md").write_text("内容\n", encoding="utf-8")
    git_repository.commit_all(notes, "initialize")
    git_repository.run_git(notes, "remote", "add", "origin", str(remote))
    git_repository.run_git(notes, "push", "-u", "origin", "HEAD")
    monkeypatch.delenv(background_sync.DISABLE_BACKGROUND_SYNC_ENV)
    source = (
        "import pathlib, sys\nfrom agent_toolkit._atk.wi import background_sync\n"
        "background_sync.schedule(pathlib.Path(sys.argv[1]))\n"
    )
    with windows_job.WindowsJob() as job:
        hook = windows_job.start_owned_process([sys.executable, "-c", source, str(notes)], job=job)
        assert hook.wait() == 0
        job.terminate()
    deadline = time.monotonic() + 60
    while background_sync.read_status(notes).get("state") != "synced":
        assert time.monotonic() < deadline, "フックのJobと一緒に同期が止まった"
        time.sleep(0.05)


@pytest.mark.windows
@pytest.mark.parametrize(("during_fetch", "during_push"), [(False, False), (False, True), (True, False), (True, True)])
@pytest.mark.parametrize("peer_after_fetch", [False, True])
def test_worker_pushes_locally_committed_changes_without_holding_git_lock_during_network(
    tmp_path, monkeypatch, during_fetch, during_push, peer_after_fetch
):
    remote = tmp_path / "remote.git"
    notes = tmp_path / "notes"

    def git(path, *args):
        return subprocess.run(["git", *args], cwd=path, text=True, capture_output=True, check=True).stdout.strip()

    git(tmp_path, "init", "--bare", str(remote))
    git(tmp_path, "clone", str(remote), str(notes))
    git(notes, "config", "user.name", "WI Sync Test")
    git(notes, "config", "user.email", "wi@example.invalid")
    git(notes, "commit", "--allow-empty", "-m", "initialize")
    git(notes, "push", "-u", "origin", "HEAD")
    git(notes, "commit", "--allow-empty", "-m", "pending")
    peer = tmp_path / "peer"
    if peer_after_fetch:
        git(tmp_path, "clone", str(remote), str(peer))
        git(peer, "config", "user.name", "WI Sync Test")
        git(peer, "config", "user.email", "wi@example.invalid")
        (peer / "other.md").write_text("別のクローンの更新\n", encoding="utf-8")
        git(peer, "add", "other.md")
        git(peer, "commit", "-m", "peer")

    waiting: queue.Queue[str] = queue.Queue()
    release = {"fetch": threading.Event(), "push": threading.Event()}
    git_run = background_sync.git.run

    def delayed(args, *positional, **kwargs):
        operation = args[0]
        if operation in release and not release[operation].is_set():
            waiting.put(operation)
            release[operation].wait()
        return git_run(args, *positional, **kwargs)

    monkeypatch.setattr(background_sync.git, "run", delayed)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(background_sync.run, notes)

        def reached() -> str:
            while True:
                with contextlib.suppress(queue.Empty):
                    return waiting.get(timeout=0.01)
                assert not worker.done(), f"同期が通信の前に終わった: {worker.result()}"

        try:
            for operation, add in (("fetch", during_fetch), ("push", during_push)):
                assert reached() == operation
                with sync.repo_lock(notes, timeout=0):
                    if add:
                        git(notes, "commit", "--allow-empty", "-m", f"local during {operation}")
                if peer_after_fetch and operation == "push":
                    git(peer, "push")
                release[operation].set()
        finally:
            for event in release.values():
                event.set()
        assert worker.result() is True

    assert git(notes, "rev-parse", "HEAD") == git(remote, "rev-parse", "HEAD")
    assert background_sync.read_status(notes)["state"] == "synced"
    subjects = git(remote, "log", "--format=%s").splitlines()
    assert "pending" in subjects
    assert ("local during fetch" in subjects) is during_fetch
    assert ("local during push" in subjects) is during_push
    if peer_after_fetch:
        assert (notes / "other.md").read_text(encoding="utf-8") == "別のクローンの更新\n"


@pytest.mark.parametrize("skip", [True, False])
@pytest.mark.parametrize(("age", "told"), [(60, False), (1800, True), (None, True)])
def test_read_of_unsynced_notes_tells_that_other_places_are_missing(tmp_path, monkeypatch, capsys, skip, age, told):
    received = None if age is None else time.time() - age
    monkeypatch.setattr(background_sync.git_sync, "sharing", lambda _notes: UPSTREAM)
    monkeypatch.setattr(sync, "last_pull_time", lambda _notes: received)
    monkeypatch.setattr(background_sync, "schedule", lambda _notes: None)
    background_sync.prepare_read(tmp_path, skip=skip, force=False)
    captured = capsys.readouterr()
    assert not captured.out
    assert ("未同期の内容" in captured.err and "--pull" in captured.err) is told


def test_default_read_schedules_and_explicit_modes_do_not(tmp_path, monkeypatch):
    requests: list[pathlib.Path] = []
    monkeypatch.setattr(background_sync.git_sync, "sharing", lambda _notes: UPSTREAM)
    monkeypatch.setattr(background_sync, "read_status", lambda _notes: {})
    monkeypatch.setattr(background_sync, "schedule", requests.append)
    background_sync.prepare_read(tmp_path, skip=True, force=False)
    assert not requests
    background_sync.prepare_read(tmp_path, skip=False, force=False)
    assert requests == [tmp_path]


def test_same_start_claim_returns_success_to_only_one_clone(tmp_path, monkeypatch):
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    left = git_repository.init_repository(tmp_path / "left", initial_branch="main", origin=str(remote), files={".gitkeep": ""})
    filename = "20261125-090001-001.md"
    write_awi(left, filename)
    git_repository.commit_all(left, "inbox")
    git_repository.run_git(left, "push", "-u", "origin", "main")
    right = tmp_path / "right"
    git_repository.run_git(tmp_path, "clone", "--branch", "main", str(remote), str(right))
    for notes in (left, right):
        git_repository.run_git(notes, "config", "user.name", "WI Claim Test")
        git_repository.run_git(notes, "config", "user.email", "wi-claim@example.invalid")
    joined = threading.Barrier(2, timeout=5)
    push = sync._push_claim

    def concurrent_push(notes, **kwargs):
        joined.wait()
        return push(notes, **kwargs)

    monkeypatch.setattr(sync, "_push_claim", concurrent_push)

    def claim(notes):
        try:
            return transitions.transition_entries(
                notes,
                action="start-processing",
                filenames=[filename],
                now=datetime.datetime(2026, 11, 25, tzinfo=datetime.UTC),
            ) == [filename]
        except subprocess.CalledProcessError:
            return False

    base = git_repository.git_output(left, "rev-parse", "HEAD")
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, (left, right)))
    assert sorted(results) == [False, True]
    winner, loser = (left, right) if results[0] else (right, left)
    assert git_repository.git_output(loser, "rev-parse", "HEAD") == base
    assert git_repository.git_output(loser, "status", "--porcelain") == ""
    assert git_repository.git_output(remote, "rev-parse", "main") == git_repository.git_output(winner, "rev-parse", "HEAD")
    assert git_repository.git_output(remote, "log", "-1", "--format=%s", "main") == "chore: start processing 1 entry"


@pytest.mark.parametrize("pending_wi", ["none", "new", "conflict"])
def test_worker_preserves_first_shared_settings_migration_on_remote(tmp_path, monkeypatch, capsys, pending_wi):
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(
        tmp_path / "notes", initial_branch="main", origin=str(remote), files={"item.md": "base\n"}
    )
    git_repository.commit_all(notes, "initialize")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    peer = tmp_path / "peer"
    git_repository.run_git(tmp_path, "clone", "--branch", "main", str(remote), str(peer))
    git_repository.run_git(peer, "config", "user.name", "Migration Test")
    git_repository.run_git(peer, "config", "user.email", "migration@example.invalid")

    for repo, model in ((notes, "codex:sol/medium"), (peer, "claude:sonnet/medium")):
        (repo / "atk-config.json").write_text(f'{{"review_model":"{model}"}}\n', encoding="utf-8")
        git_repository.commit_all(repo, "chore: migrate shared agent settings")
    if pending_wi == "conflict":
        for repo, body in ((notes, "local edit"), (peer, "peer edit")):
            (repo / "item.md").write_text(f"{body}\n", encoding="utf-8")
            git_repository.commit_all(repo, "edit existing WI")
    git_repository.run_git(peer, "push")
    if pending_wi == "conflict":
        assert background_sync.run(notes) is True
        background_sync.prepare_read(notes, skip=True, force=False)
        (copy,) = (notes / "conflicts").glob("*/item.md")
        assert copy.read_text(encoding="utf-8") == "local edit\n"
        assert copy.relative_to(notes).as_posix() in capsys.readouterr().err
        assert git_repository.git_output(remote, "show", "main:item.md") == "peer edit"
        return

    filename = "20261125-122101-001.md"
    if pending_wi == "new":
        write_awi(notes, filename)
        git_repository.commit_all(notes, "separate WI after the pending migration")

    assert background_sync.run(notes) is True
    assert (notes / "atk-config.json").read_bytes() == (peer / "atk-config.json").read_bytes()
    git_repository.run_git(peer, "pull", "--ff-only")
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == git_repository.git_output(peer, "rev-parse", "HEAD")
    if pending_wi == "new":
        assert (peer / "2026" / "11" / filename).is_file()
    assert git_repository.git_output(notes, "status", "--porcelain") == ""


@pytest.mark.parametrize("state", ["failed", "recovery-required"])
def test_failure_warning_remains_until_explicit_receive_succeeds(tmp_path, monkeypatch, capsys, state):
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(
        tmp_path / "notes", initial_branch="main", origin=str(remote), files={".gitkeep": ""}
    )
    git_repository.commit_all(notes, "initialize")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    sync_record.write(notes, state, fetched_at=None, reason="以前の診断")
    assert background_sync.finish_local_save(notes, 1, skip=True) == 1
    assert "以前の診断" in capsys.readouterr().err
    assert background_sync.finish_local_save(notes, 0, skip=True) == 0
    warning = capsys.readouterr().err
    assert ("手動回復が必要" if state == "recovery-required" else "通信または同期に失敗") in warning
    assert re.search(r"、\d{4}-\d\d-\d\d \d\d:\d\d）", warning), warning
    background_sync.prepare_read(notes, skip=True, force=False)
    assert "以前の診断" in capsys.readouterr().err
    background_sync.prepare_read(notes, skip=False, force=True)
    assert "以前の診断" not in capsys.readouterr().err
    assert background_sync.read_status(notes)["state"] == "synced"


def test_failure_warning_names_rejected_authentication(tmp_path, capsys):
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(
        tmp_path / "notes", initial_branch="main", origin=str(remote), files={".gitkeep": ""}
    )
    git_repository.commit_all(notes, "initialize")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    sync_record.write(notes, "failed", fetched_at=None, reason="ERROR: Unknown public SSH key.")
    assert background_sync.warn_if_unhealthy(notes)
    warning = capsys.readouterr().err
    assert "リモートの認証に失敗" in warning
    assert "remote -v" in warning
    assert "`atk wi commit`を実行" in warning
    assert "再実行" not in warning


@pytest.mark.parametrize("failure_operation", ["fetch", "push"])
def test_worker_retries_network_failure_without_blocking_local_save(tmp_path, monkeypatch, capsys, failure_operation):
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(
        tmp_path / "notes", initial_branch="main", origin=str(remote), files={".gitkeep": ""}
    )
    git_repository.commit_all(notes, "initialize")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    (notes / "local").write_text("未送信", encoding="utf-8")
    git_repository.commit_all(notes, "未送信")
    attempts: list[list[str]] = []
    waits = []
    git_run = background_sync.git.run

    def first_attempt_fails(args, *positional, **kwargs):
        if args[0] == failure_operation and not attempts:
            attempts.append(args)
            raise subprocess.CalledProcessError(128, args, stderr=b"Connection reset by peer")
        return git_run(args, *positional, **kwargs)

    def observe_wait(seconds):
        waits.append(seconds)
        assert background_sync.read_status(notes)["state"] == "retry-pending"
        assert "Connection reset by peer" in background_sync.read_status(notes)["reason"]
        assert background_sync.finish_local_save(notes, 0, skip=True) == 0
        notice = capsys.readouterr()
        assert "未送信" in notice.out
        assert "atk wi pull" not in notice.err
        assert background_sync.run(notes) is None
        with background_sync.exclusive(notes, timeout=0), sync.repo_lock(notes, timeout=0):
            pass

    monkeypatch.setattr(background_sync.git, "run", first_attempt_fails)
    monkeypatch.setattr(background_sync, "time", types.SimpleNamespace(time=time.time, sleep=observe_wait))
    assert background_sync.run(notes, retry_transient=True) is True
    assert waits == [5.0]
    assert background_sync.read_status(notes)["state"] == "synced"
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == git_repository.git_output(remote, "rev-parse", "HEAD")


def test_worker_reads_back_remote_after_push_result_is_lost(tmp_path, monkeypatch):
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", origin=str(remote))
    git_repository.commit_all(notes, "初期状態")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    (notes / "new.md").write_text("同期する内容", encoding="utf-8")
    expected = git_repository.commit_all(notes, "送信待ち")
    waits: list[float] = []
    monkeypatch.setattr(background_sync, "time", types.SimpleNamespace(time=time.time, sleep=waits.append))
    operations: list[str] = []
    git_run = background_sync.git.run

    def lose_first_push_result(args, *positional, **kwargs):
        operations.append(args[0])
        result = git_run(args, *positional, **kwargs)
        if args[0] == "push" and operations.count("push") == 1:
            git_repository.run_git(notes, "update-ref", "refs/remotes/origin/main", "HEAD~1")
            raise subprocess.CalledProcessError(128, args, stderr=b"Connection reset by peer")
        return result

    monkeypatch.setattr(background_sync.git, "run", lose_first_push_result)
    assert background_sync.run(notes, retry_transient=True) is True
    assert not waits
    assert operations.count("push") == 1
    assert "fetch" in operations[operations.index("push") + 1 :]
    assert background_sync.read_status(notes)["state"] == "synced"
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == expected
    assert git_repository.git_output(remote, "rev-parse", "HEAD") == expected


@pytest.mark.parametrize(("age", "scheduled"), [(sync.PULL_MIN_INTERVAL_SECONDS + 1, True), (1.0, False)])
def test_shared_settings_read_schedules_fetch_only_when_last_fetch_is_old(tmp_path, monkeypatch, age, scheduled):
    notes = tmp_path / "notes"
    notes.mkdir()
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(background_sync, "_quiet_checks", {})
    monkeypatch.setattr(background_sync.git_sync, "sharing", lambda _notes: UPSTREAM)
    now = 1_800_000_000.0
    monkeypatch.setattr(background_sync, "time", types.SimpleNamespace(time=lambda: now, monotonic=lambda: 100.0))
    last_fetch = now - age
    monkeypatch.setattr(sync, "last_pull_time", lambda _notes: last_fetch)
    monkeypatch.delenv(background_sync.DISABLE_BACKGROUND_SYNC_ENV)
    requests: list[pathlib.Path] = []
    monkeypatch.setattr(background_sync, "schedule", requests.append)
    assert config_settings.shared_settings_path() == notes.resolve() / config_settings.SHARED_SETTINGS_FILENAME
    assert not requests
    assert (
        config_settings.shared_settings_path(fetch_if_stale=True) == notes.resolve() / config_settings.SHARED_SETTINGS_FILENAME
    )
    assert requests == ([notes] if scheduled else [])
    monkeypatch.setattr(background_sync.git_sync, "sharing", lambda _notes: pytest.fail("間隔内に再判定した"))
    config_settings.shared_settings_path(fetch_if_stale=True)
    assert requests == ([notes] if scheduled else [])


def test_shared_settings_read_continues_when_schedule_fails(tmp_path, monkeypatch, capsys):
    notes = tmp_path / "notes"
    notes.mkdir()
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(background_sync, "_quiet_checks", {})
    monkeypatch.setattr(background_sync.git_sync, "sharing", lambda _notes: UPSTREAM)
    monkeypatch.setattr(background_sync, "read_status", lambda _notes: {})
    monkeypatch.setattr(background_sync.sync, "pulled_recently", lambda _notes: False)

    def fail(_notes):
        raise OSError("起動できない")

    monkeypatch.delenv(background_sync.DISABLE_BACKGROUND_SYNC_ENV)
    monkeypatch.setattr(background_sync, "schedule", fail)
    assert config_settings.shared_settings_path(fetch_if_stale=True) is not None
    assert capsys.readouterr().err == ""


def test_worker_resumes_recovery_after_explicit_sync_releases_lock(tmp_path, monkeypatch):
    notes = tmp_path / "notes"
    notes.mkdir()
    monkeypatch.setattr(background_sync.git_sync, "sharing", lambda _notes: UPSTREAM)
    attempts = []
    holding, released = threading.Event(), threading.Event()

    def synchronize(_notes, _lock):
        attempts.append(released.is_set())
        return "retry-pending" if len(attempts) == 1 else "synced"

    def explicit_sync():
        with background_sync.exclusive(notes, timeout=0):
            holding.set()
            time.sleep(0.1)
            released.set()

    explicit = threading.Thread(target=explicit_sync)

    def wait(_seconds):
        explicit.start()
        holding.wait()

    monkeypatch.setattr(background_sync, "_synchronize", synchronize)
    monkeypatch.setattr(background_sync, "time", types.SimpleNamespace(time=time.time, sleep=wait))
    assert background_sync.run(notes, retry_transient=True) is True
    explicit.join()
    assert attempts == [False, True]


def test_waiting_schedule_syncs_after_running_worker(tmp_path, monkeypatch):
    notes = tmp_path / "notes"
    notes.mkdir()
    monkeypatch.delenv(background_sync.DISABLE_BACKGROUND_SYNC_ENV, raising=False)
    monkeypatch.setattr(background_sync.git_sync, "sharing", lambda _notes: UPSTREAM)
    synchronized = threading.Event()

    def synchronize(_notes, _lock):
        sync_record.write(notes, "synced", fetched_at=None)
        synchronized.set()
        return "synced"

    monkeypatch.setattr(background_sync, "_synchronize", synchronize)
    started: list[list[str]] = []

    class Worker:
        def __init__(self, argv):
            started.append(argv)
            self.thread = threading.Thread(
                target=background_sync.run, args=(notes,), kwargs={"wait_for_lock": "--once" in argv}
            )
            self.thread.start()

        def wait(self):
            self.thread.join()

    monkeypatch.setattr(background_sync, "start_detached_process", lambda argv, **_options: (Worker(argv), True))
    lock, _ = background_sync._files(notes)
    lock.parent.mkdir(parents=True)
    scheduled = threading.Thread(target=background_sync.schedule, args=(notes,), kwargs={"wait_for_worker": True})
    with filelock.FileLock(lock.with_suffix(".worker"), timeout=0):
        scheduled.start()
        while not started:
            assert scheduled.is_alive()
            time.sleep(0.01)
        assert scheduled.is_alive() and not synchronized.is_set()
    scheduled.join()
    assert synchronized.is_set()
    assert background_sync.read_status(notes)["state"] == "synced"


def test_worker_does_not_publish_branch_switched_during_fetch(tmp_path, monkeypatch):
    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(
        tmp_path / "notes", initial_branch="main", origin=str(remote), files={"a.md": "a"}, commit_message="起点"
    )
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    base = git_repository.git_output(remote, "rev-parse", "main")
    git_repository.run_git(notes, "switch", "-c", "draft")
    git_repository.run_git(notes, "push", "-u", "origin", "draft")
    (notes / "draft.md").write_text("下書き", encoding="utf-8")
    draft = git_repository.commit_all(notes, "下書き")
    git_repository.run_git(notes, "switch", "main")
    original = background_sync._Transfer.fetch

    def switch(transfer):
        original(transfer)
        if git_repository.git_output(notes, "branch", "--show-current") == "main":
            git_repository.run_git(notes, "switch", "draft")

    monkeypatch.setattr(background_sync._Transfer, "fetch", switch)
    assert background_sync.run(notes) is True
    assert git_repository.git_output(remote, "rev-parse", "main") == base
    assert git_repository.git_output(remote, "rev-parse", "draft") == draft


def test_unhealthy_warning_identifies_wi_with_conflict_copy(tmp_path, capsys):
    folder = tmp_path / "attachments" / "20261226-100000-001"
    folder.mkdir(parents=True)
    (folder / "conflict-resolution.md").touch()
    background_sync.warn_if_unhealthy(tmp_path)
    assert not capsys.readouterr().err
    copy = folder / "conflict-123456abcdef.md"
    copy.touch()
    background_sync.warn_if_unhealthy(tmp_path)
    warning = capsys.readouterr().err
    assert copy.name in warning and f"atk wi show {folder.name}.md" in warning
