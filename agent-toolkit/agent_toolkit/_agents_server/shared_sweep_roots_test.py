from __future__ import annotations

import os
import pathlib

from agent_toolkit._agents_server import shared_sweep


def _aged_file(path: pathlib.Path, timestamp: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    os.utime(path, (timestamp, timestamp))


def test_sweep_stale_shared_state_removes_expired_and_keeps_current(tmp_path: pathlib.Path) -> None:
    now = 1_000_000.0
    old = now - shared_sweep.STALE_SHARED_STATE_SECONDS - 1
    current = tmp_path / "agents-server" / "current"
    stale = tmp_path / "agents-server" / "stale"
    fresh = tmp_path / "agents-server" / "fresh"
    uncollected = tmp_path / "agents-server" / "uncollected"
    _aged_file(current / "root.json", old)
    _aged_file(stale / "root.json", old)
    _aged_file(uncollected / "results" / "child.json", old)
    _aged_file(fresh / "root.json", now)
    abandoned, starting = (tmp_path / "agents-server" / f"settings-{name}" for name in ("abandoned", "starting"))
    for directory, at in ((abandoned, old), (starting, now)):
        (directory / "claude-settings").mkdir(parents=True)
        os.utime(directory, (at, at))
    _aged_file(tmp_path / "agents-server" / "sessions" / "old.json", old)
    _aged_file(tmp_path / "agents-server" / "sessions" / "new.json", now)
    record = tmp_path / "agents-server" / "compaction" / "thread.jsonl"
    _aged_file(record, old)
    _aged_file(record.with_name("thread.jsonl.lock"), old)
    orphan_lock = tmp_path / "agents-server" / "compaction" / "orphan.jsonl.lock"
    _aged_file(orphan_lock, old)

    shared_sweep.sweep_stale_shared_state(
        keep_root_session_id="current",
        state_root=tmp_path,
        now=now,
    )

    assert current.is_dir()
    assert not stale.exists()
    assert (uncollected / "results" / "child.json").is_file()
    assert fresh.is_dir()
    assert not abandoned.exists()
    assert starting.is_dir()
    assert not (tmp_path / "agents-server" / "sessions" / "old.json").exists()
    assert (tmp_path / "agents-server" / "sessions" / "new.json").is_file()
    assert not record.exists()
    assert not record.with_name("thread.jsonl.lock").exists()
    assert not orphan_lock.exists()


def test_sweep_stale_shared_state_continues_after_root_removal_failure(
    tmp_path: pathlib.Path,
    monkeypatch,
) -> None:
    now = 1_000_000.0
    old = now - shared_sweep.STALE_SHARED_STATE_SECONDS - 1
    _aged_file(tmp_path / "agents-server" / "stale" / "root.json", old)
    registry = tmp_path / "agents-server" / "sessions" / "old.json"
    _aged_file(registry, old)
    monkeypatch.setattr(shared_sweep.shutil, "rmtree", lambda _path: (_ for _ in ()).throw(OSError("busy")))

    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)

    assert not registry.exists()
