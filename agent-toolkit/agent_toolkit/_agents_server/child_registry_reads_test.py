from __future__ import annotations

import json
import os
import pathlib
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._agents_server import child_registry_reads, resume_waits, state, wait_file
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._common import session_registry, state_paths
from agent_toolkit._common.process_identity import ProcessIdentity


@pytest.fixture
def past_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(child_registry_reads, "time", SimpleNamespace(time_ns=lambda: time.time_ns() + 3_000_000_000))


def _write_record(path: pathlib.Path, *, turn: int = 1, owner: ProcessIdentity | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "version": 2,
        "session_id": path.stem,
        "updated_at": "2026-12-03T00:00:00+00:00",
        "terminal": False,
        "engine": "claude",
        "cwd": str(path.parent),
        "model": None,
        "effort": None,
        "model_type": None,
        "launch_kind": "delegate",
        "turn_seq": turn,
        "status": "running",
    }
    if owner is not None:
        body["processes"] = [session_registry.process_payload(owner)]
    replacement = path.with_suffix(".new")
    replacement.write_text(json.dumps(body), encoding="utf-8")
    replacement.replace(path)


@pytest.mark.asyncio
@pytest.mark.usefixtures("past_stamp")
async def test_wait_reads_only_changed_child_records(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    for child in ("first", "second"):
        _write_record(session_registry.registry_directory() / f"{child}.json")
    source_reads: list[str] = []
    read_text = pathlib.Path.read_text

    def count_reads(path: pathlib.Path, *args: Any, **kwargs: Any) -> str:
        if path.parent == session_registry.registry_directory():
            source_reads.append(path.stem)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", count_reads)
    manager = AgentsServerManager(status_writer=None)
    parent = state.SessionState("parent", str(tmp_path), engine="claude")
    resume_waits.begin_auto_resume_wait(parent, {"status": "completed", "agent_message": "待機中: first", "error": None})
    parent.live_child_session_ids.update(("first", "second"))
    manager.sessions[parent.session_id] = parent
    try:
        for _ in range(20):
            await manager._process_auto_resume(process_controls=False)
        assert sorted(source_reads) == ["first", "second"]
        _write_record(session_registry.registry_directory() / "second.json", turn=2)
        await manager._process_auto_resume(process_controls=False)
        assert source_reads[2:] == ["second"]
        assert parent.live_child_session_ids == {"first", "second"}
    finally:
        await manager.close()


@pytest.mark.usefixtures("past_stamp")
def test_wait_lookup_still_checks_process_liveness(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    identity = ProcessIdentity(123, 123.0)
    child_file = session_registry.registry_directory(tmp_path) / "child.json"
    _write_record(child_file, owner=identity)
    alive = True
    monkeypatch.setattr(ProcessIdentity, "exists", lambda self: self == identity and alive)
    monkeypatch.setattr(session_registry.reclaim_records, "pending", lambda *_: False)

    def resolve() -> session_registry.SessionResolution:
        return session_registry.resolve("child", state_root=tmp_path, load_payload=child_registry_reads.load_payload)

    assert resolve().state is session_registry.Resolution.RUNNING
    alive = False
    stopped = resolve()
    assert stopped.state is session_registry.Resolution.TERMINAL
    assert stopped.inferred_terminal


@pytest.mark.usefixtures("past_stamp")
def test_wait_lookup_does_not_retain_removed_or_malformed_records(tmp_path: pathlib.Path) -> None:
    child_file = session_registry.registry_directory(tmp_path) / "child.json"
    _write_record(child_file)
    written = child_file.stat().st_mtime_ns - 10_000_000_000
    os.utime(child_file, ns=(written, written))

    def resolve() -> session_registry.SessionResolution:
        return session_registry.resolve("child", state_root=tmp_path, load_payload=child_registry_reads.load_payload)

    assert resolve().recorded_turn_seq == 1
    child_file.unlink()
    assert resolve().state is session_registry.Resolution.MISSING
    child_file.write_text("{", encoding="utf-8")
    assert resolve().state is session_registry.Resolution.UNREADABLE
    _write_record(child_file, turn=3)
    assert resolve().recorded_turn_seq == 3


def test_recent_coarse_stamp_does_not_reuse_body(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    child_file = session_registry.registry_directory(tmp_path) / "child.json"
    _write_record(child_file)
    rounded = 42_000_000_000
    stamp = wait_file.stamp(child_file)
    monkeypatch.setattr(wait_file, "stamp", lambda _: (*stamp[:3], rounded, rounded))
    monkeypatch.setattr(child_registry_reads, "time", SimpleNamespace(time_ns=lambda: rounded))
    first = child_registry_reads.load_payload(child_file)
    _write_record(child_file, turn=3)
    second = child_registry_reads.load_payload(child_file)
    assert first != second


@pytest.mark.usefixtures("past_stamp")
def test_replace_during_read_uses_new_record(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    child_file = session_registry.registry_directory(tmp_path) / "child.json"
    _write_record(child_file)
    read_text = pathlib.Path.read_text
    reads = 0

    def replace_on_first_read(path: pathlib.Path, *args: Any, **kwargs: Any) -> str:
        nonlocal reads
        value = read_text(path, *args, **kwargs)
        if path == child_file:
            reads += 1
            if reads == 1:
                _write_record(child_file, turn=3)
        return value

    monkeypatch.setattr(pathlib.Path, "read_text", replace_on_first_read)
    for _ in range(2):
        result = session_registry.resolve("child", state_root=tmp_path, load_payload=child_registry_reads.load_payload)
        assert result.recorded_turn_seq == 3
    assert reads == 3
