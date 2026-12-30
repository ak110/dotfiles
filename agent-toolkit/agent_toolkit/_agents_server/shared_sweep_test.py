import json
import os
import pathlib
import tempfile
import time

import pytest

from agent_toolkit._agents_server import logging_config, shared_layout, shared_sweep
from agent_toolkit._common import session_registry
from agent_toolkit._testing import legacy_registry
from agent_toolkit._testing.legacy_registry import own_as

_DAY = 24 * 60 * 60


def test_orphaned_release_files_follow_existing_session_sweep(tmp_path: pathlib.Path) -> None:
    legacy_registry.publish(
        "active", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(tmp_path), state_root=tmp_path
    )
    directory = session_registry.registry_directory(tmp_path)
    now = time.time()
    records = [directory / "orphan.release-request", directory / "orphan.release-response"]
    for path in records:
        path.write_text("{}\n", encoding="utf-8")
        old = now - 8 * 24 * 60 * 60
        os.utime(path, (old, old))
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)
    assert all(not path.exists() for path in records)
    assert session_registry.resolve("active", state_root=tmp_path).state is session_registry.Resolution.RUNNING


def _diagnostics(state_root: pathlib.Path, instance: str, *, age_days: float, now: float, size: int = 0) -> pathlib.Path:
    path = logging_config.instance_path(instance, state_root)
    logging_config.append_instance_event(path, writer="server", event="started", padding="x" * size)
    stamp = now - age_days * _DAY
    os.utime(path, (stamp, stamp))
    return path


def _age(path: pathlib.Path, *, days: float, now: float) -> None:
    stamp = now - days * _DAY
    os.utime(path, (stamp, stamp))


def test_session_expiry_keeps_reset_consumption_records_byte_for_byte(tmp_path: pathlib.Path) -> None:
    now = time.time()
    base = tmp_path / "agents-server"
    reset = base / "codex-auto-reset" / "account.json"
    expired = base / "expired-root" / "root.json"
    original = b'{"used": 1, "status": "completed"}\n'
    for path in (reset, expired):
        path.parent.mkdir(parents=True)
        path.write_bytes(original)
        _age(path, days=8, now=now)
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)
    assert reset.read_bytes() == original
    assert not expired.parent.exists()


def test_instance_diagnostics_follow_references(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(logging_config, "_CURRENT_INSTANCE", None)
    now = time.time()
    by_registry = _diagnostics(tmp_path, "srv-registry", age_days=9, now=now)
    by_result = _diagnostics(tmp_path, "srv-result", age_days=9, now=now)
    unreferenced_old = _diagnostics(tmp_path, "srv-old", age_days=8, now=now)
    unreferenced_new = _diagnostics(tmp_path, "srv-new", age_days=6, now=now)
    own_as(monkeypatch, "srv-registry")
    legacy_registry.publish("held", state=legacy_registry.PublicationState.RESULT_INTERRUPTED, turn_seq=3, state_root=tmp_path)
    record = session_registry.registry_directory(tmp_path) / "held.json"
    _age(record, days=5, now=now)
    results = shared_layout.results_directory("root-a", tmp_path)
    results.mkdir(parents=True)
    result = results / "held-result.json"
    result.write_text(json.dumps({"status": "interrupted", "error": {"diagnostics": {"server_instance": "srv-result"}}}))

    shared_sweep.sweep_stale_shared_state(keep_root_session_id="root-a", state_root=tmp_path, now=now)

    assert by_registry.exists() and by_result.exists() and unreferenced_new.exists()
    assert not unreferenced_old.exists()

    _age(record, days=8, now=now)
    result.unlink()
    shared_sweep.sweep_stale_shared_state(keep_root_session_id="root-a", state_root=tmp_path, now=now)
    assert not record.exists()
    assert not by_registry.exists() and not by_result.exists()
    assert unreferenced_new.exists()


def test_instance_diagnostics_capacity_keeps_referenced(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    now = time.time()
    referenced = _diagnostics(tmp_path, "srv-referenced", age_days=5, now=now, size=4000)
    oldest = _diagnostics(tmp_path, "srv-oldest", age_days=4, now=now, size=4000)
    middle = _diagnostics(tmp_path, "srv-middle", age_days=3, now=now, size=4000)
    newest = _diagnostics(tmp_path, "srv-newest", age_days=1, now=now, size=4000)
    current = _diagnostics(tmp_path, "srv-current", age_days=6, now=now, size=4000)
    monkeypatch.setattr(logging_config, "_CURRENT_INSTANCE", logging_config.ServerInstance("srv-current", current))
    own_as(monkeypatch, "srv-referenced")
    legacy_registry.publish("held", state=legacy_registry.PublicationState.RESULT_COMPLETED, state_root=tmp_path)
    size = referenced.stat().st_size

    shared_sweep.sweep_stale_shared_state(
        keep_root_session_id=None, state_root=tmp_path, now=now, instance_max_bytes=size * 3 + size // 2
    )

    assert referenced.exists() and current.exists() and newest.exists()
    assert not oldest.exists() and not middle.exists()


def test_sweep_removes_a_stale_root_that_only_holds_old_format_wait_runs(tmp_path: pathlib.Path) -> None:
    now = time.time()
    root = shared_layout.status_directory("old-root", tmp_path)
    directory = root / "wait-results" / "root.json"
    stashed = directory / "run-1" / "results" / "session-a.json"
    stashed.parent.mkdir(parents=True)
    stashed.write_text(json.dumps({"status": "completed", "turn_seq": 1, "finalized_at": "t"}), encoding="utf-8")
    (directory / "run-1.json").write_text(json.dumps({"run_id": "run-1", "status": "running"}), encoding="utf-8")
    receipt = root / "results" / "handoff-receipts" / "session-a.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text("{}", encoding="utf-8")
    for path in (stashed, directory / "run-1.json", receipt):
        _age(path, days=8, now=now)

    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)

    assert not root.exists()


def _old_file(path: pathlib.Path, *, now: float, days: float = 8, text: str = "") -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _age(path, days=days, now=now)
    return path


def test_launch_records_left_in_the_temporary_directory_expire(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    now = time.time()
    temporary = tmp_path / "temporary"
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    expired = _old_file(temporary / "agent-toolkit-agents-server-launch-old.json", now=now)
    recent = _old_file(temporary / "agent-toolkit-agents-server-launch-new.json", now=now, days=6)
    unrelated = _old_file(temporary / "other.json", now=now)

    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path / "state", now=now)

    assert not expired.exists()
    assert recent.exists() and unrelated.exists()


def test_unused_registry_locks_are_removed_and_used_ones_kept(tmp_path: pathlib.Path) -> None:
    now = time.time()
    registry = session_registry.registry_directory(tmp_path)
    locks = registry / ".locks"
    orphan = _old_file(locks / "orphan.lock", now=now)
    recent = _old_file(locks / "recent.lock", now=now, days=1)
    legacy_registry.publish(
        "active", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(tmp_path), state_root=tmp_path
    )
    registered = locks / "active.lock"
    _age(registered, days=8, now=now)
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)
    assert not orphan.exists()
    assert recent.exists()
    assert registered.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIXのflockで他の保持者を作る")
def test_held_registry_lock_is_kept(tmp_path: pathlib.Path) -> None:
    now = time.time()
    lock = _old_file(session_registry.registry_directory(tmp_path) / ".locks" / "held.lock", now=now)
    with session_registry.registry_lock("held", state_root=tmp_path):
        _age(lock, days=8, now=now)
        shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)
        assert lock.exists()


def test_unused_result_locks_are_removed_inside_live_root(tmp_path: pathlib.Path) -> None:
    now = time.time()
    results = tmp_path / "agents-server" / "live-root" / "results"
    _old_file(tmp_path / "agents-server" / "live-root" / "root.json", now=now, days=0)
    removable = [
        _old_file(results / ".gone.claim.lock", now=now),
        _old_file(results / "gone.publish.lock", now=now),
    ]
    kept = [
        _old_file(results / ".pending.claim.lock", now=now),
        _old_file(results / "pending.publish.lock", now=now),
        _old_file(results / "pending.json", now=now, days=1, text="{}"),
        _old_file(results / ".registered.claim.lock", now=now),
        _old_file(results / "registered.publish.lock", now=now),
        _old_file(results / ".fresh.claim.lock", now=now, days=1),
        _old_file(results / "fresh.publish.lock", now=now, days=1),
    ]
    legacy_registry.publish(
        "registered", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(tmp_path), state_root=tmp_path
    )
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)
    assert [path for path in removable if path.exists()] == []
    assert [path for path in kept if not path.exists()] == []


def test_root_with_unclaimed_result_is_kept_after_expiry(tmp_path: pathlib.Path) -> None:
    now = time.time()
    root = tmp_path / "agents-server" / "old-root"
    result = _old_file(root / "results" / "child.json", now=now, text="{}")
    claim = _old_file(root / "results" / ".child.claim.lock", now=now)
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)
    assert result.exists()
    assert claim.exists()


def test_wait_locks_and_hosts_are_not_swept_by_lock_expiry(tmp_path: pathlib.Path) -> None:
    now = time.time()
    root = tmp_path / "agents-server" / "live-root"
    _old_file(root / "root.json", now=now, days=0)
    wait_lock = _old_file(root / "wait-locks" / "writer.lock", now=now)
    host = _old_file(root / "hosts" / "writer.json", now=now, text="{}")
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)
    assert wait_lock.exists()
    assert host.exists()


def test_pending_session_registry_and_lock_are_kept(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    now = time.time()
    legacy_registry.publish(
        "pending", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(tmp_path), state_root=tmp_path
    )
    registry = session_registry.registry_directory(tmp_path)
    record = registry / "pending.json"
    lock = registry / ".locks" / "pending.lock"
    for path in (record, lock):
        _age(path, days=8, now=now)
    monkeypatch.setattr(shared_sweep.registry_index, "pending_session_ids", lambda _root=None: {"pending"})
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)
    assert record.exists()
    assert lock.exists()


def test_retired_lane_records_follow_shared_sweep(tmp_path: pathlib.Path) -> None:
    now = time.time()
    lanes = tmp_path / "lanes"
    retired = lanes / "retired-session"
    for name in ("cleanup-result.json", "operation.lock", "lane-x.lock", "lane-x-integration/out.txt"):
        _old_file(retired / name, now=now, text="{}")
    _age(retired / "lane-x-integration", days=8, now=now)
    _age(retired, days=8, now=now)
    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)
    assert not retired.exists()


def test_undeletable_alias_does_not_stop_the_rest_of_the_sweep(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    now = time.time()
    aliases = shared_layout.aliases_directory(tmp_path)
    aliases.mkdir(parents=True)
    for name in ("a", "b", "c"):
        (aliases / f"{name}.json").write_text(json.dumps({"root_session_id": "gone"}), encoding="utf-8")
    old = _diagnostics(tmp_path, "srv-old", age_days=8, now=now)
    unlink = pathlib.Path.unlink

    def refuse(path: pathlib.Path, *args: bool, **kwargs: bool) -> None:
        if path == aliases / "b.json":
            raise PermissionError("使用中")
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "unlink", refuse)
    with caplog.at_level("WARNING"):
        shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)
    assert [path.name for path in aliases.iterdir()] == ["b.json"]
    assert not old.exists()
    assert "b.json" in caplog.text
