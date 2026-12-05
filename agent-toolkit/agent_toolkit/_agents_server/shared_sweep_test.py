"""共有状態の掃引が、解放要求の一時記録と起動単位の終了診断を既存の保持期限と参照に従って回収することを確かめる。"""

import json
import os
import pathlib
import time

import pytest

from agent_toolkit._agents_server import logging_config, shared_layout, shared_sweep, wait_journal
from agent_toolkit._common import session_registry

_DAY = 24 * 60 * 60


def test_orphaned_release_files_follow_existing_session_sweep(tmp_path: pathlib.Path) -> None:
    session_registry.publish(
        "active", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(tmp_path), state_root=tmp_path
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
    monkeypatch.setattr(session_registry, "_OWNER_SERVER_INSTANCE", "srv-registry")
    session_registry.publish(
        "held", state=session_registry.PublicationState.RESULT_INTERRUPTED, turn_seq=3, state_root=tmp_path
    )
    record = session_registry.registry_directory(tmp_path) / "held.json"
    _age(record, days=5, now=now)
    results = shared_layout.results_directory("root-a", tmp_path)
    results.mkdir(parents=True)
    result = results / "held-result.json"
    result.write_text(json.dumps({"status": "interrupted", "error": {"diagnostics": {"server_instance": "srv-result"}}}))

    shared_sweep.sweep_stale_shared_state(keep_root_session_id="root-a", state_root=tmp_path, now=now)

    assert by_registry.exists() and by_result.exists() and unreferenced_new.exists()
    assert not unreferenced_old.exists()

    # 参照元の登録簿と結果が期限で回収された後は、参照を失った診断も回収する。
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
    monkeypatch.setattr(session_registry, "_OWNER_SERVER_INSTANCE", "srv-referenced")
    session_registry.publish("held", state=session_registry.PublicationState.RESULT_COMPLETED, state_root=tmp_path)
    size = referenced.stat().st_size

    shared_sweep.sweep_stale_shared_state(
        keep_root_session_id=None, state_root=tmp_path, now=now, instance_max_bytes=size * 3 + size // 2
    )

    assert referenced.exists() and current.exists() and newest.exists()
    assert not oldest.exists() and not middle.exists()


@pytest.mark.parametrize("record", ("running", "consumed", "announced"))
def test_sweep_keeps_a_root_until_legacy_undelivered_results_are_announced(tmp_path: pathlib.Path, record: str) -> None:
    """旧版の退避物に記録の鍵の無い結果が残るrootは保持し、旧形式のファイルを読むだけで変えない。

    退避物が残る`consumed`のrunは、旧版が出力から除いた（移譲済みの）子の結果で、未案内である。  pyfltr: allow-comment
    """
    now = time.time()
    root = shared_layout.status_directory("old-root", tmp_path)
    directory = root / "wait-results" / "root.json"
    run = {"run_id": "run-1", "targets": ["session-a"], "status": "running" if record == "running" else "consumed"}
    stashed = directory / "run-1" / "results" / "session-a.json"
    stashed.parent.mkdir(parents=True)
    stashed.write_text(json.dumps({"status": "completed", "turn_seq": 1, "finalized_at": "t"}), encoding="utf-8")
    paths = [directory / "run-1.json", stashed]
    paths[0].write_text(json.dumps(run), encoding="utf-8")
    if record == "announced":
        wait_journal.record(
            "old-root", [(["end:session-a:1:t"], {"session_id": "session-a"})], recipient=None, state_root=tmp_path
        )
        paths.extend(wait_journal.journal_path("old-root", tmp_path).parent.iterdir())
    for path in paths:
        _age(path, days=8, now=now)

    shared_sweep.sweep_stale_shared_state(keep_root_session_id=None, state_root=tmp_path, now=now)

    assert root.exists() == (record != "announced")
    assert not (shared_layout.results_directory("old-root", tmp_path) / "session-a.json").exists()
    if record != "announced":
        assert stashed.is_file() and (directory / "run-1.json").is_file()
