import concurrent.futures
import contextlib
import datetime
import os
import pathlib
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import types
from typing import Any

import filelock
import pytest

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.wi import background_sync, sync
from agent_toolkit._atk.wi.mutations import transitions
from agent_toolkit._common import windows_job
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_entry_files import write_awi


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="hookを所有するWindows Jobの終了が、所属プロセスを止める条件で確かめる")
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
        # 時間上限なし: 同期を始めるだけで終わる。  # pyfltr: allow-comment
        hook = windows_job.start_owned_process([sys.executable, "-c", source, str(notes)], job=job)
        assert hook.wait() == 0
        job.terminate()
    deadline = time.monotonic() + 60
    while background_sync.read_status(notes).get("state") != "synced":
        assert time.monotonic() < deadline, "hookのJobと一緒に同期が止まった"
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
        (peer / "other.md").write_text("別のcloneの更新\n", encoding="utf-8")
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
        assert (notes / "other.md").read_text(encoding="utf-8") == "別のcloneの更新\n"


def test_default_read_schedules_and_explicit_modes_do_not(tmp_path, monkeypatch, capsys):
    requests: list[pathlib.Path] = []
    monkeypatch.setattr(background_sync.sync, "has_remote", lambda _notes: True)
    monkeypatch.setattr(background_sync, "read_status", lambda _notes: {})
    monkeypatch.setattr(background_sync, "schedule", requests.append)
    background_sync.prepare_read(tmp_path, skip=True, force=False)
    assert not requests
    background_sync.prepare_read(tmp_path, skip=False, force=False)
    assert requests == [tmp_path]
    assert not capsys.readouterr().err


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
    # 負けた側は着手のcommitを取り消し、勝った側の着手が上流に残る。  # pyfltr: allow-comment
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
        assert background_sync.run(notes) is False
        assert background_sync.read_status(notes)["state"] == "recovery-required"
        background_sync.prepare_read(notes, skip=True, force=False)
        assert "手動回復が必要" in capsys.readouterr().err
        assert git_repository.git_output(notes, "diff", "--name-only", "--diff-filter=U") == "item.md"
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
    _, status = background_sync._files(notes)
    status.parent.mkdir(parents=True)
    background_sync._report(status, state, last_fetch=None, reason="以前の診断")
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
            raise subprocess.CalledProcessError(128, args, stderr=b"Connection reset by peer")
        return result

    monkeypatch.setattr(background_sync.git, "run", lose_first_push_result)
    assert background_sync.run(notes, retry_transient=True) is True
    assert waits == [5.0]
    assert operations.count("push") == 1
    assert "fetch" in operations[operations.index("push") + 1 :]
    assert background_sync.read_status(notes)["state"] == "synced"
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == expected
    assert git_repository.git_output(remote, "rev-parse", "HEAD") == expected


@pytest.mark.parametrize(("age", "scheduled"), [(sync.PULL_MIN_INTERVAL_SECONDS + 1, True), (1.0, False)])
def test_shared_settings_read_schedules_fetch_only_when_last_fetch_is_old(tmp_path, monkeypatch, age, scheduled):
    """`atk wi`を使わないホストでも、共有設定を読む入口から古い取得を予約する。  pyfltr: allow-comment"""
    notes = tmp_path / "notes"
    notes.mkdir()
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(background_sync, "_quiet_checks", {})
    monkeypatch.setattr(background_sync.sync, "has_remote", lambda _notes: True)
    now = 1_800_000_000.0
    monkeypatch.setattr(background_sync, "time", types.SimpleNamespace(time=lambda: now, monotonic=lambda: 100.0))
    last_fetch = now - age
    monkeypatch.setattr(background_sync, "read_status", lambda _notes: {"last_fetch": last_fetch})
    monkeypatch.delenv(background_sync.DISABLE_BACKGROUND_SYNC_ENV)
    requests: list[pathlib.Path] = []
    monkeypatch.setattr(background_sync, "schedule", requests.append)
    # 同期で送信する書込の入口はパスだけを求め、送信がworkerと衝突しないよう予約しない。  # pyfltr: allow-comment
    assert config_settings.shared_settings_path() == notes.resolve() / config_settings.SHARED_SETTINGS_FILENAME
    assert not requests
    assert (
        config_settings.shared_settings_path(fetch_if_stale=True) == notes.resolve() / config_settings.SHARED_SETTINGS_FILENAME
    )
    assert requests == ([notes] if scheduled else [])
    # 同じプロセスの続く読込（hookや設定キーごとの解決）では、間隔内の再判定とgitの起動を重ねない。  # pyfltr: allow-comment
    monkeypatch.setattr(background_sync.sync, "has_remote", lambda _notes: pytest.fail("間隔内に再判定した"))
    config_settings.shared_settings_path(fetch_if_stale=True)
    assert requests == ([notes] if scheduled else [])


def test_shared_settings_read_continues_when_schedule_fails(tmp_path, monkeypatch, capsys):
    notes = tmp_path / "notes"
    notes.mkdir()
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(background_sync, "_quiet_checks", {})
    monkeypatch.setattr(background_sync.sync, "has_remote", lambda _notes: True)
    monkeypatch.setattr(background_sync, "read_status", lambda _notes: {})
    monkeypatch.setattr(background_sync.sync, "pulled_recently", lambda _notes: False)

    def fail(_notes):
        raise OSError("起動できない")

    monkeypatch.delenv(background_sync.DISABLE_BACKGROUND_SYNC_ENV)
    monkeypatch.setattr(background_sync, "schedule", fail)
    assert config_settings.shared_settings_path(fetch_if_stale=True) is not None
    assert capsys.readouterr().err == ""


def test_worker_keeps_recovery_pending_while_explicit_sync_holds_lock(tmp_path, monkeypatch):
    from contextlib import ExitStack

    notes = tmp_path / "notes"
    notes.mkdir()
    monkeypatch.setattr(background_sync.sync, "has_remote", lambda _notes: True)
    monkeypatch.setattr(background_sync, "_INITIAL_RETRY_SECONDS", 0.01)
    attempts = []
    waits = []

    def synchronize(_notes, status):
        attempts.append(1)
        background_sync._report(status, "retry-pending" if len(attempts) == 1 else "synced", last_fetch=None)
        return False

    with ExitStack() as lock:

        def wait(seconds):
            waits.append(seconds)
            assert len(attempts) == 1 and background_sync.read_status(notes)["state"] == "retry-pending"
            if len(waits) == 1:
                lock.enter_context(background_sync.exclusive(notes, timeout=0))
            elif len(waits) == 2:
                lock.close()
            else:
                pytest.fail("明示同期の終了後も復旧しない")

        monkeypatch.setattr(background_sync, "_synchronize", synchronize)
        monkeypatch.setattr(background_sync, "time", types.SimpleNamespace(time=time.time, sleep=wait))
        assert background_sync.run(notes, retry_transient=True) is True
    assert len(attempts) == 2
    assert waits == [0.01, 0.02]
    assert background_sync.read_status(notes)["state"] == "synced"


def test_waiting_schedule_syncs_after_running_worker(tmp_path, monkeypatch):
    notes = tmp_path / "notes"
    notes.mkdir()
    monkeypatch.delenv(background_sync.DISABLE_BACKGROUND_SYNC_ENV, raising=False)
    monkeypatch.setattr(background_sync.sync, "has_remote", lambda _notes: True)
    monkeypatch.setattr(background_sync.state_paths, "state_dir", lambda: tmp_path / "state")
    synchronized = threading.Event()

    def synchronize(_notes, status):
        background_sync._report(status, "synced", last_fetch=None)
        synchronized.set()
        return True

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


def _cross_device_temp_dir(reference: pathlib.Path) -> pathlib.Path | None:
    ref_dev = reference.stat().st_dev
    candidates = [pathlib.Path(tempfile.gettempdir())]
    if os.name == "posix":
        candidates.insert(0, pathlib.Path("/dev/shm"))
    for candidate in candidates:
        with contextlib.suppress(OSError):
            if candidate.is_dir() and os.access(candidate, os.W_OK | os.X_OK) and candidate.stat().st_dev != ref_dev:
                return candidate
    return None


leaf_git_commands = git_repository.leaf_git_commands


@pytest.mark.windows
@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("layout", ["blocked-quarantine-pack", "cross-device"])
def test_periodic_sync_packs_inside_target_objects_and_shares_edited_wi(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], layout: str
) -> None:
    cross_dir = _cross_device_temp_dir(tmp_path) if layout == "cross-device" else None
    if layout == "cross-device" and cross_dir is None:
        pytest.skip("別ファイルシステムの一時領域が無い環境")

    remote = git_repository.init_bare_repository(tmp_path / "remote.git")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", origin=str(remote))
    edited_name = "20261219-210000-001.md"
    peer_name = "20261219-210000-002.md"
    edited_path = write_awi(notes, edited_name)
    git_repository.commit_all(notes, "initial wi")
    git_repository.run_git(notes, "push", "-u", "origin", "main")

    peer = tmp_path / "peer"
    git_repository.run_git(tmp_path, "clone", "--branch", "main", str(remote), str(peer))
    write_awi(peer, peer_name)
    git_repository.commit_all(peer, "peer wi")
    git_repository.run_git(peer, "push")

    git_repository.run_git(notes, "config", "fetch.unpackLimit", "1" if layout == "cross-device" else "100")

    updated_text = edited_path.read_text(encoding="utf-8") + "\n編集後の追記\n"
    rel_edited = edited_path.relative_to(notes).as_posix()
    with sync.local_save(True), sync.DEFAULT_STORAGE.mutation(notes, push_pending=True) as mutation:
        edited_path.write_text(updated_text, encoding="utf-8")
        mutation.commit("chore: edit wi locally", [rel_edited])

    real_tempdir = tempfile.TemporaryDirectory
    quarantines: list[pathlib.Path] = []

    def make_quarantine(*_args: object, **_kwargs: object) -> tempfile.TemporaryDirectory[str]:
        created = real_tempdir(dir=cross_dir, prefix="atk-xdev-") if cross_dir is not None else real_tempdir(prefix="atk;alt ")
        quarantines.append(pathlib.Path(created.name))
        return created

    real_git_run = background_sync.git.run

    def intercept_git_run(args: list[str], *positional: Any, **kwargs: Any) -> Any:
        result = real_git_run(args, *positional, **kwargs)
        if args[0] == "fetch" and layout == "blocked-quarantine-pack":
            assert quarantines
            quarantine = quarantines[-1]
            env = kwargs.get("env")
            assert isinstance(env, dict) and env.get("GIT_OBJECT_DIRECTORY") == str(quarantine)
            pack_dir = quarantine / "pack"
            if pack_dir.is_dir() and not any(pack_dir.iterdir()):
                pack_dir.rmdir()
            assert not pack_dir.exists()
            pack_dir.write_bytes(b"")
        return result

    monkeypatch.setattr(background_sync.tempfile, "TemporaryDirectory", make_quarantine)
    monkeypatch.setattr(background_sync.git, "run", intercept_git_run)

    with background_sync.PERIODIC_STOP.set(threading.Event()):
        assert background_sync.run(notes) is True

    assert background_sync.read_status(notes)["state"] == "synced"
    background_sync.prepare_read(notes, skip=True, force=False)
    assert capsys.readouterr().err == ""

    git_repository.run_git(peer, "pull", "--ff-only")
    assert (peer / rel_edited).read_text(encoding="utf-8") == updated_text
    assert (notes / "2026" / "12" / peer_name).is_file()
    git_repository.run_git(notes, "fsck", "--full")
