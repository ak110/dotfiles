from __future__ import annotations

import contextlib
import json
import os
import pathlib
import time
from collections.abc import Mapping

import psutil
import pytest

from agent_toolkit._agents_server import expiry_sweep
from agent_toolkit._atk import git_sync_lock, lane_records, lane_worker_locks
from agent_toolkit._common import (
    agents_generation_index,
    plugin_root_leases,
    process_identity,
    session_registry,
    state_paths,
    unused_locks,
)

_DAY = 86400


def _age(path: pathlib.Path, days: int = 8) -> pathlib.Path:
    stamp = time.time() - days * _DAY
    os.utime(path, (stamp, stamp))
    return path


def _lane_lock(name: str) -> tuple[pathlib.Path, pathlib.Path]:
    record = lane_records.record_directory("/repo", "develop") / f"{name}.json"
    reservation = lane_worker_locks.reservation(record)
    with lane_worker_locks.locked(reservation):
        pass
    return record, _age(reservation.with_suffix(".lock"))


def _reserve(lock: pathlib.Path, payload: Mapping[str, object]) -> pathlib.Path:
    reservation = lock.with_suffix(".json")
    reservation.write_text(json.dumps({"token": "t", "processes": [payload]}), encoding="utf-8")
    return reservation


def test_only_finished_lane_locks_expire() -> None:
    _, finished = _lane_lock("lane-finished")
    _, crashed = _lane_lock("lane-crashed")
    dead = _reserve(crashed, {"pid": 2**31 - 1, "create_time": 1.0, "start_id": None})
    record, registered = _lane_lock("lane-registered")
    record.parent.mkdir(parents=True)
    record.write_text("{}", encoding="utf-8")
    _, starting = _lane_lock("lane-starting")
    owner = session_registry.owner_process()
    assert owner is not None
    _reserve(starting, session_registry.process_payload(owner))
    _, held = _lane_lock("lane-held")
    _, recent = _lane_lock("lane-reused")
    with lane_worker_locks.locked(recent.with_suffix(".json")):
        pass
    with unused_locks.locked(held):
        assert expiry_sweep.sweep(None)
        assert held.exists()
    assert not finished.exists() and not crashed.exists() and not dead.exists()
    assert registered.exists() and starting.exists() and recent.exists()
    record.unlink()
    assert expiry_sweep.sweep(None)
    assert not held.exists() and not registered.exists()


def _run_generation(root: pathlib.Path) -> None:
    start_id = process_identity.start_id(psutil.Process())
    assert start_id is not None
    with agents_generation_index.locked_index(state_paths.state_dir() / "services" / "agents-server-fixture") as data:
        data["generations"]["running"] = {
            "generation": "running",
            "version": "2.1.0",
            "root": str(root),
            "ready": True,
            "process": f"{os.getpid()}:{start_id.rsplit(':', 1)[-1]}",
            "epoch": 1,
        }


def _use_copy(root: pathlib.Path) -> None:
    marker = {"source": str(root), "version": "2.1.0", "root_name": root.name}
    (root.parent / plugin_root_leases.SHARED_PLUGIN_ROOT_MARKER).write_text(json.dumps(marker), encoding="utf-8")
    plugin_root_leases.register_plugin_root_use(root.parent)


@pytest.mark.parametrize("start", [_run_generation, _use_copy])
def test_lane_locks_stay_while_a_version_without_identity_check_runs(tmp_path: pathlib.Path, start) -> None:
    root = tmp_path / f"{plugin_root_leases.SHARED_PLUGIN_ROOT_PREFIX}-fixture" / "agent-toolkit"
    (root / "agent_toolkit" / "_atk").mkdir(parents=True)
    start(root)
    _, lock = _lane_lock("lane-finished")
    assert expiry_sweep.sweep(None)
    assert lock.exists()
    source = pathlib.Path(lane_worker_locks.__file__)
    (root / source.relative_to(source.parents[2])).touch()
    assert expiry_sweep.sweep(None)
    assert not lock.exists()


def test_only_unused_repository_locks_expire(tmp_path: pathlib.Path) -> None:
    gone, held, used = (git_sync_lock.repo_lock_path(tmp_path / name) for name in ("gone", "held", "used"))
    for lock in (gone, held, used):
        lock.touch()
        _age(lock)
    orphan = gone.with_name(gone.name + ".holder")
    orphan.write_text("{}", encoding="utf-8")
    _age(orphan)
    other = gone.with_name("update-dotfiles.lock")
    other.touch()
    _age(other)
    with git_sync_lock.repo_lock(tmp_path / "used"):
        pass
    with git_sync_lock.repo_lock(tmp_path / "held"):
        _age(held)
        assert expiry_sweep.sweep(None)
        assert held.exists()
    assert not gone.exists() and not orphan.exists()
    assert other.exists()
    assert used.exists() or os.name == "nt"


@pytest.mark.skipif(os.name == "nt", reason="Windowsでは開いているファイルの削除が共有違反になる")
@pytest.mark.parametrize("kind", ["lane", "repository"])
def test_sweep_between_open_and_lock_keeps_exclusion(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    import fcntl

    if kind == "lane":
        _, lock = _lane_lock("lane-finished")
        hold: contextlib.AbstractContextManager[object] = lane_worker_locks.locked(lock.with_suffix(".json"))
    else:
        lock = git_sync_lock.repo_lock_path(tmp_path)
        lock.touch()
        _age(lock)
        hold = git_sync_lock.repo_lock(tmp_path)
    opened = lock.stat()
    flock = fcntl.flock
    swept = False

    def interleave(descriptor: int, operation: int) -> None:
        nonlocal swept
        if not swept and os.path.samestat(os.fstat(descriptor), opened):
            swept = True
            assert expiry_sweep.sweep(None)
            assert not lock.exists()
        flock(descriptor, operation)

    monkeypatch.setattr(fcntl, "flock", interleave)
    with hold:
        assert swept and lock.exists()
        assert not unused_locks.remove_if_unused(lock, unused=lambda: True)
