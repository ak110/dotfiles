from __future__ import annotations

import json
import logging
import os
import pathlib
import shutil
import time
import typing
from collections.abc import Callable
from typing import IO

import pytest

from agent_toolkit._agents_server import expiry_sweep, shared_sweep
from agent_toolkit._atk import ci_expiry, git_sync, plans_checkout, review_table, wait_ci_records
from agent_toolkit._common import ci_cache, file_lock, private_notes, state_paths, unused_locks
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository
from agent_toolkit._testing.plans_support import _create_saved_plan, _init_local_notes

_DAY = 86400
_STORE = "0123456789abcdef"


def _age(path: pathlib.Path, days: int = 8) -> pathlib.Path:
    stamp = time.time() - days * _DAY
    os.utime(path, (stamp, stamp))
    return path


def _old(path: pathlib.Path, days: int = 8) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"{}")
    return _age(path, days)


def test_sweep_retains_busy_and_recent_review_locks(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "review.tsv"
    review_table.init(path)
    lock = _age(review_table.lock_path(path))
    with unused_locks.locked(lock):
        assert expiry_sweep.sweep(None)
        assert lock.exists()
    assert expiry_sweep.sweep(None)
    assert not lock.exists()
    recent = tmp_path / "other.tsv"
    _old(review_table.lock_path(recent))
    review_table.init(recent)
    assert expiry_sweep.sweep(None)
    assert review_table.lock_path(recent).is_file()


@pytest.mark.skipif(os.name == "nt", reason="Windowsでは開いているファイルの削除が共有違反になる")
def test_sweep_between_open_and_lock_never_splits_writers(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "review.tsv"
    lock = _old(review_table.lock_path(path))
    acquire = file_lock.acquire_lock
    swept = False

    def interleave(stream: IO, *, blocking: bool = True) -> None:
        nonlocal swept
        if blocking and not swept and stream.name == str(lock):
            swept = True
            assert expiry_sweep.sweep(None)
            assert not lock.exists()
        acquire(stream, blocking=blocking)

    write = review_table.atomic_write

    def check_exclusive(target: pathlib.Path, data: str, *, fsync: bool) -> None:
        assert swept and lock.exists()
        assert not unused_locks.remove_if_unused(lock, unused=lambda: True)
        write(target, data, fsync=fsync)

    monkeypatch.setattr(file_lock, "acquire_lock", interleave)
    monkeypatch.setattr(review_table, "atomic_write", check_exclusive)
    assert review_table.init(path) == 0
    assert path.is_file()


def test_sweep_keeps_busy_locks_in_old_roots_and_compaction(tmp_path: pathlib.Path) -> None:
    claim = _old(tmp_path / "agents-server" / "old" / "results" / ".pending.claim.lock")
    record = _old(tmp_path / "agents-server" / "compaction" / "thread.jsonl")
    lock = _old(record.with_suffix(".jsonl.lock"))
    with unused_locks.locked(claim), unused_locks.locked(lock):
        shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path)
        assert claim.exists() and lock.exists() and record.exists()
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path)
    assert not claim.exists() and not lock.exists() and not record.exists()


@pytest.mark.parametrize("directory", ["plans", "wi-processing-lists"])
def test_only_unused_checkout_expires(tmp_path: pathlib.Path, directory: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=expiry_sweep._LOG.name)
    notes = private_notes.default_private_notes()
    _init_local_notes(notes)
    relative = pathlib.Path("2026/08/30-再実装.md")
    main, _ = _create_saved_plan(notes, relative)
    if directory != "plans":
        (notes / "plans").rename(notes / directory)
    (working,) = plans_checkout.checkout_plan(notes, str(notes / directory / relative), home=tmp_path / "other")
    working.write_text("未保存", encoding="utf-8")
    record = state_paths.state_dir() / "plan-checkouts"
    if directory != "plans":
        record /= directory
    record /= main.stem
    assert expiry_sweep.sweep(None)
    assert record.exists()
    for member in [*record.rglob("*"), record]:
        _age(member)
    assert expiry_sweep.sweep(None)
    assert record.exists()
    working.unlink()
    sibling = working.with_suffix(".bugs.md")
    sibling.touch()
    assert expiry_sweep.sweep(None)
    assert record.exists()
    sibling.unlink()
    metadata = record / "meta.json"
    original = metadata.read_bytes()
    for partial in (b"{}", b"{", json.dumps({"relative_main": relative.as_posix()}).encode()):
        metadata.write_bytes(partial)
        _age(metadata)
        assert expiry_sweep.sweep(None)
        assert (record / "files" / main.name).exists()
    metadata.write_bytes(original)
    _age(metadata)
    caplog.clear()
    with git_sync.repo_lock(notes):
        assert not expiry_sweep.sweep(None)
        assert record.exists()
    _assert_only_info(caplog)
    assert expiry_sweep.sweep(None)
    assert not record.exists()
    assert (notes / directory / relative).is_file()


def _assert_only_info(caplog: pytest.LogCaptureFixture) -> None:
    records = [record for record in caplog.records if record.name == expiry_sweep._LOG.name]
    assert [(record.levelno, record.exc_info) for record in records] == [(logging.INFO, None)]


class _Stopped(BaseException):
    pass


def test_checkout_can_be_repeated_wherever_the_sweep_stops(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = private_notes.default_private_notes()
    _init_local_notes(notes)
    relative = pathlib.Path("2026/08/30-再実装.md")
    _create_saved_plan(notes, relative)
    record = plans_checkout.checkout_record_root(relative)

    def checkout() -> None:
        for working in plans_checkout.checkout_plan(notes, str(notes / "plans" / relative), home=tmp_path / "home"):
            working.unlink()

    def stop_before(position: int) -> bool:
        remaining = position

        def interrupted(operation: Callable[..., None]) -> Callable[..., None]:
            def run(*args: typing.Any, **kwargs: typing.Any) -> None:
                nonlocal remaining
                if "dir_fd" in kwargs or pathlib.Path(args[0]).is_relative_to(record.parent):
                    if remaining == 0:
                        raise _Stopped
                    remaining -= 1
                operation(*args, **kwargs)

            return run

        with monkeypatch.context() as patch:
            for name in ("rename", "unlink", "rmdir"):
                patch.setattr(os, name, interrupted(getattr(os, name)))
            try:
                plans_checkout.sweep_checkouts(time.time() - 7 * _DAY)
            except _Stopped:
                return True
        return False

    checkout()
    stops = 0
    while True:
        for member in [*record.rglob("*"), record]:
            _age(member)
        if not stop_before(stops):
            break
        stops += 1
        if record.exists():
            assert plans_checkout.read_checkout_record(relative) is not None
        else:
            checkout()
    assert stops >= 5
    assert not list(record.parent.iterdir())


@pytest.mark.parametrize("store", ["", _STORE])
def test_ci_expiry_respects_evidence_groups_and_active_checks(store: str) -> None:
    root = state_paths.state_dir()
    candidates = root / "ci-candidate" / store
    gone = _old(candidates / ("1" * 40 + ".json.logs") / "job-1.log")
    _age(gone.parent)
    kept = _old(candidates / ("2" * 40 + ".json.logs") / "job-2.log")
    kept.with_name("job-3.log").touch()
    _age(kept.parent)
    held = _old(candidates / ("3" * 40 + ".json.logs") / "job-4.log")
    _age(held.parent)
    wi = private_notes.default_private_notes() / "2026/12/20261201-123456-001.md"
    wi.parent.mkdir(parents=True, exist_ok=True)
    wi.write_text(f"---\nstate: hold\n---\n{held}", encoding="utf-8")
    pending = _old(candidates / "last-failure-aaaaaaaaaaaa.json")
    pending.write_text(json.dumps({"candidate": "4" * 40, "run_id": None}), encoding="utf-8")
    _age(pending)
    baseline = _old(candidates / ("4" * 40 + ".json"))
    rerun = _old(candidates / ("ci-lane-" + "4" * 40 + ".rerun.json"))
    first = root / "ci-first-failures"
    old = _old(first / ("a" * 64 + ".json"), 31)
    recent = _old(first / ("b" * 64 + ".json"), 22)
    retired = _old(candidates / ("." + "c" * 40 + ".json.logs.expired") / "job-5.log")
    release = _old(root / "release-verification" / ("d" * 40) / "function-hooks-types.json", 31)
    _age(release.parent, 31)
    with ci_cache.in_use():
        assert not expiry_sweep.sweep(None)
        assert old.exists() and gone.exists()
    assert expiry_sweep.sweep(None)
    assert not old.exists() and not gone.parent.exists() and not retired.parent.exists() and not release.parent.exists()
    assert all(path.exists() for path in (held, kept, recent, pending, baseline, rerun))


@pytest.mark.parametrize("prefix", ["", "ci-lane-", f"{_STORE}/"])
def test_only_a_confirmed_superseded_baseline_expires(prefix: str) -> None:
    sha = "e" * 40
    path = state_paths.state_dir() / "ci-candidate" / f"{prefix}{sha}.json"
    path.parent.mkdir(parents=True)
    ref = "ci-lane/first"
    wait_ci_records.write_baseline(
        path, wait_ci_records.CiBaseline("github", "example/repo", f"refs/heads/{ref}", "HEAD", sha, frozenset())
    )
    ci_expiry.discard_superseded("example/repo", "ci-lane/", {})
    assert path.exists()
    _age(path)
    assert expiry_sweep.sweep(None)
    ci_expiry.discard_superseded("example/repo", "ci-candidate/", {})
    ci_expiry.discard_superseded("example/repo", "ci-lane/", {ref: sha})
    with ci_cache.in_use():
        ci_expiry.discard_superseded("example/repo", "ci-lane/", {})
    assert wait_ci_records.load_baseline(path).sha == sha
    ci_expiry.discard_superseded("example/repo", "ci-lane/", {ref: "f" * 40})
    assert not path.exists()


@pytest.mark.parametrize("prefix", ["", "ci-lane-", f"{_STORE}/"])
def test_only_the_completed_rerun_is_forgotten(prefix: str) -> None:
    sha = "e" * 40
    marker = state_paths.state_dir() / "ci-candidate" / f"{prefix}{sha}.rerun.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"run": 3, "attempt": 2}), encoding="utf-8")
    _age(marker)
    assert expiry_sweep.sweep(None)
    ci_expiry.finish_rerun(sha, 3, 1)
    assert marker.is_file()
    ci_expiry.finish_rerun(sha, 3, 2)
    assert not marker.exists()


def test_retry_busy_ci_sweep_after_one_hour(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=expiry_sweep._LOG.name)
    now = time.time()
    monkeypatch.setattr(expiry_sweep.steward, "spawn", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(expiry_sweep.time, "time", lambda: now)
    path = _old(state_paths.state_dir() / "ci-first-failures" / ("e" * 64 + ".json"), 31)
    for lock in (ci_cache.in_use(), git_sync.repo_lock(private_notes.default_private_notes())):
        assert expiry_sweep.launch(None)
        caplog.clear()
        with lock:
            assert not expiry_sweep.sweep(None)
        _assert_only_info(caplog)
        record = expiry_sweep.read()
        assert record and not record.finished and "Timeout" in record.error and path.exists()
        now += expiry_sweep.RETRY_SECONDS - 1
        assert not expiry_sweep.launch(None)
        now += 1
    assert expiry_sweep.launch(None)
    assert expiry_sweep.sweep(None)
    record = expiry_sweep.read()
    assert record and record.finished and not path.exists()


def test_no_wi_scan_without_expired_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    root = state_paths.state_dir()
    _old(root / "ci-first-failures" / ("a" * 64 + ".json"))
    _old(root / "ci-candidate" / ("b" * 40 + ".json"))
    _old(root / "release-verification" / ("c" * 40) / "function-hooks-types.json")
    private_notes.default_private_notes().mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ci_expiry, "_protected", lambda *_args: pytest.fail("WIを走査した"))
    ci_expiry.sweep(time.time())


@pytest.mark.parametrize("prefix", ["", "ci-lane-", f"{_STORE}/"])
def test_expired_rerun_only_after_candidate_advanced(tmp_path: pathlib.Path, prefix: str) -> None:
    tree = init_repository(tmp_path / "tree", commit_message="候補")
    sha = git_output(tree, "rev-parse", "HEAD")
    directory = state_paths.state_dir() / "ci-candidate"
    log = _old(directory / f"{prefix}{sha}.json.logs" / "job-1.log")
    _age(log.parent)
    marker = directory / f"{prefix}{sha}.rerun.json"
    marker.write_text(json.dumps({"run": 2, "attempt": 2, **ci_expiry.worktree_origin(str(tree))}), encoding="utf-8")
    _age(marker)
    assert expiry_sweep.sweep(None)
    assert marker.exists() and log.exists()
    (tree / "fix").touch()
    commit_all(tree, "修正")
    wi = private_notes.default_private_notes() / "2026/12/20261201-123456-001.md"
    wi.parent.mkdir(parents=True, exist_ok=True)
    wi.write_text(f"---\nstate: hold\n---\n{log}", encoding="utf-8")
    assert expiry_sweep.sweep(None)
    assert marker.exists() and log.exists()
    wi.unlink()
    assert expiry_sweep.sweep(None)
    assert not marker.exists() and not log.exists()


@pytest.mark.parametrize(("store", "log_store"), [("", ""), (_STORE, _STORE), (_STORE, "")])
@pytest.mark.parametrize("removed", ["session/work/tree", "session"])
def test_failure_log_kept_until_last_worktree_disappears(
    tmp_path: pathlib.Path, store: str, log_store: str, removed: str
) -> None:
    root = state_paths.state_dir() / "ci-candidate"
    directory = root / store
    directory.mkdir(parents=True)
    sha = "e" * 40
    log = _old(root / log_store / f"{sha}.json.logs" / "job-1.log")
    _age(log.parent)
    tree = tmp_path / "session" / "work" / "tree"
    tree.mkdir(parents=True)
    failure = directory / "last-failure-aaaaaaaaaaaa.json"
    failure.write_text(
        json.dumps(
            {
                "candidate": sha,
                "run_id": None,
                **ci_expiry.worktree_origin(str(tree)),
                "branch": "develop",
                "prefix": "ci-lane/",
                "url": "",
                "shown_job_ids": [],
            }
        ),
        encoding="utf-8",
    )
    _age(failure)
    rerun = directory / f"{sha}.rerun.json"
    rerun.write_text(json.dumps({"run": 2, "attempt": 2, **ci_expiry.worktree_origin(str(tree))}), encoding="utf-8")
    assert expiry_sweep.sweep(None)
    assert log.exists() and failure.exists()
    shutil.rmtree(tmp_path / removed)
    assert expiry_sweep.sweep(None)
    assert log.exists() and rerun.exists() and not failure.exists()
    _age(rerun)
    assert expiry_sweep.sweep(None)
    assert not log.exists() and not rerun.exists()


def test_rerun_kept_while_its_volume_is_unmounted(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    volume = tmp_path / "volume"
    volume.mkdir()
    mounted = {str(volume)}
    ismount = os.path.ismount
    monkeypatch.setattr(os.path, "ismount", lambda path: str(path) in mounted or ismount(path))
    origin = ci_expiry.worktree_origin(str(volume / "tree"))
    marker = _old(state_paths.state_dir() / "ci-candidate" / _STORE / ("e" * 40 + ".rerun.json"))
    marker.write_text(json.dumps({"run": 2, "attempt": 2, **origin}), encoding="utf-8")
    _age(marker)
    mounted.clear()
    ci_expiry.sweep(time.time())
    assert marker.exists()
    mounted.add(str(volume))
    ci_expiry.sweep(time.time())
    assert not marker.exists()
