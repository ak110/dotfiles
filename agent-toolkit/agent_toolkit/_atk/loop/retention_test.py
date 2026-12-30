from __future__ import annotations

import json
import os
import pathlib

import pytest

from agent_toolkit._atk.loop import periodic, retention, runner
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started
from agent_toolkit._common import state_paths


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> FakeOps:
    return FakeOps(tmp_path)


DAY = 86400.0


def _old(path: pathlib.Path, at: float, text: str = "") -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(text, encoding="utf-8")
    os.utime(path, (at, at))
    return path


def _rotate(supervisor: sv.Supervisor, ops: FakeOps, now: float) -> None:
    current = supervisor.state.orchestrator
    assert current is not None
    (supervisor.directory / "handoff.json").write_text(json.dumps({"session_id": current, "note": ""}), encoding="utf-8")
    ops.status[current] = "completed"
    generation = supervisor.state.generation
    supervisor.step(now, "gen-1")
    assert supervisor.state.generation == generation + 1


def test_records_past_the_retention_are_removed_but_pending_and_current_handoff_stay(tmp_path: pathlib.Path) -> None:
    loop = tmp_path / "state" / "process-loop"
    ops = FakeOps(loop)
    supervisor = sv.Supervisor(loop / "supervisor", ops)
    supervisor.step(NOW, "gen-1")
    first = supervisor.state.orchestrator
    assert first is not None
    _rotate(supervisor, ops, NOW + 60)
    ops.end("worker-a")
    supervisor.step(NOW + 120, "gen-1")
    pending = [item["body"] for item in supervisor.state.pending]
    assert len(pending) == 1, "後任のターンの実行中は配達しない"

    later = NOW + 8 * DAY
    old = later - 7 * DAY - 1
    fresh = later - 7 * DAY + 60
    directory = loop / "supervisor"
    expired = [
        _old(directory / "events" / "99.md", old),
        _old(directory / "launch" / "start-1.json", old),
        _old(directory / "handoffs" / "older.md", old),
        _old(directory / "work" / "sub" / "out.txt", old),
        _old(loop / "publications" / "publish-x" / "handoff-1.md", old),
        _old(directory / "audit" / "history" / "20261201-000000.md", old),
    ]
    publication = loop / "publications" / "awaiting-ci"
    marker = _old(publication / "pending.md", old, "初回CIを監視中")
    proof = _old(publication / "evidence" / "verification.json", old, "{}")
    assert pending[0] is not None
    kept = [
        marker,
        proof,
        _old(pathlib.Path(pending[0]), old),
        _old(directory / "handoffs" / f"{first}.md", old),
        _old(directory / "events" / "2.md", fresh),
        _old(loop / "publications" / "publish-x" / "work-contract.md", fresh),
        _old(directory / "state.json", old),
        _old(directory / "audit" / "last.md", old),
        _old(directory / "audit" / "history" / "20261208-000000.md", fresh),
        _old(directory / "periodic.json", old, "{}"),
    ]
    _old(loop / "lanes" / "lane-01" / "selection.yaml", old)
    _old(loop / "lanes" / "lane-20261201-000000-001" / "selection.yaml", old)
    _old(loop / "lanes" / "lane-02" / "selection.yaml", fresh)
    for name in ("lane-01", "lane-20261201-000000-001", "lane-02"):
        os.utime(loop / "lanes" / name, (old, old))
    ops.lanes = {"lane-20261201-000000-001"}

    supervisor.step(later, "gen-1")

    assert [path for path in expired if path.exists()] == []
    assert all(path.exists() for path in kept)
    assert not list((directory / "work" / "sub").glob("*")) and (directory / "work").is_dir()
    assert sorted(path.name for path in (loop / "lanes").iterdir()) == ["lane-02", "lane-20261201-000000-001"]

    marker.rename(publication / "completed.md")
    ops.lanes = None
    os.utime(loop / "lanes" / "lane-02" / "selection.yaml", (old, old))
    supervisor.step(later + 2 * retention.SWEEP_INTERVAL_SECONDS, "gen-1")
    assert not list(publication.rglob("*.md"))
    retention.sweep(loop, max(later, loop.stat().st_mtime) + 9 * DAY, (), None, pytest.fail)
    assert not publication.exists() and not (directory / "work" / "sub").exists()
    assert (loop / "lanes" / "lane-02").exists(), "レーンの登録を読めない時はlanes/に触れない"


def test_pruning_orchestrators_keeps_the_periodic_origin(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _ = _started(tmp_path, ops)
    _rotate(supervisor, ops, NOW + DAY)
    _rotate(supervisor, ops, NOW + 2 * DAY)
    current = supervisor.state.orchestrator
    assert [row["generation"] for row in supervisor.state.orchestrators] == [1, 2, 3]

    now = NOW + 8.5 * DAY
    assert current is not None
    ops.status[current] = "running"
    supervisor.step(now, "gen-1")
    assert [row["generation"] for row in supervisor.state.orchestrators] == [2, 3], "替わってから7日を過ぎた第1世代だけを除く"
    assert supervisor.state.orchestrators_pruned_until == NOW + DAY
    supervisor.step(now + DAY, "gen-1")
    assert [row["session_id"] for row in supervisor.state.orchestrators] == [current], "今の世代は残す"
    assert supervisor.state.periodic_origin == NOW
    assert supervisor.orchestrator_sessions() == {current}

    saved = json.loads((tmp_path / "supervisor" / "state.json").read_text(encoding="utf-8"))
    assert saved["periodic_origin"] == NOW and saved["orchestrators_pruned_until"] == NOW + 2 * DAY


def test_a_state_saved_before_the_periodic_origin_takes_it_from_the_first_generation(
    tmp_path: pathlib.Path, ops: FakeOps
) -> None:
    directory = tmp_path / "supervisor"
    directory.mkdir()
    rows = [
        {"generation": 1, "session_id": "old-1", "started_at": NOW - 30 * DAY, "reason": "起動", "predecessor": None},
        {"generation": 2, "session_id": "old-2", "started_at": NOW - 20 * DAY, "reason": "交代", "predecessor": "old-1"},
    ]
    (directory / "state.json").write_text(
        json.dumps({"supervisor_id": "sup", "orchestrator": "old-2", "orchestrators": rows}), encoding="utf-8"
    )
    ops.status["old-2"] = "running"
    supervisor = sv.Supervisor(directory, ops)
    supervisor.step(NOW, "gen-1")
    assert [row["session_id"] for row in supervisor.state.orchestrators] == ["old-2"]
    assert supervisor.state.periodic_origin == NOW - 30 * DAY
    assert {since for _, since in ops.commands} == {NOW - 30 * DAY}, "起点は最初の世代のままで、期日を過ぎている"
    assert {key for key, _ in ops.commands} == {job.key for job in periodic.JOBS if job.command}


def test_lane_directories_are_matched_by_the_assignment_id_not_the_display_number(tmp_path: pathlib.Path) -> None:
    registry = state_paths.state_dir() / "lanes" / "session-1"
    registry.mkdir(parents=True)
    record = {"lane": "lane-20261207-000000-001", "display_lane": "lane-02"}
    (registry / "lane-20261207-000000-001.json").write_text(json.dumps(record), encoding="utf-8")
    ops = runner.AgentsOperations(tmp_path)
    assert ops.registered_lanes() == {"lane-20261207-000000-001"}

    (registry / "lane-20261207-000000-002.json").write_text("{", encoding="utf-8")
    assert ops.registered_lanes() is None, "登録を読めない時はlanes/に触れない"


def test_merge_queue_records_expire_only_after_work_ends(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _ = _started(tmp_path, ops)
    directory = supervisor.directory
    active, launching, ended = [directory / f"merge-queue-{i}" for i in range(3)]
    old = NOW - 8 * DAY
    for path in (active, launching, ended):
        _old(path / "progress.log", old)
        os.utime(path, (old, old))
    rows = {
        "a": {"attempt": 0, "session": "worker", "record": str(active), "started": old},
        "b": {"attempt": 1, "since": old, "launch": {"record": str(launching), "arguments": {}}, "record": str(ended)},
    }
    (directory / "merge-queue.json").write_text(json.dumps(rows), encoding="utf-8")
    retention.sweep(tmp_path, NOW, supervisor._kept_files(), None, pytest.fail)
    assert active.exists() and launching.exists() and not ended.exists()


@pytest.mark.parametrize("text", ['{"a": {"attempt": 0, "since": 1.0}, "b": {"attempt": 1}}', '{"a": null}', "[]", "{"])
def test_unreadable_merge_queue_row_keeps_records_and_does_not_delay_messages(
    tmp_path: pathlib.Path, ops: FakeOps, text: str
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    supervisor.add_note("n", "届ける伝言")
    ops.status[orchestrator] = "completed"
    now = NOW + 8 * DAY
    record = supervisor.directory / "merge-queue-a-0"
    _old(record / "progress.log", NOW)
    os.utime(record, (NOW, NOW))
    (supervisor.directory / "merge-queue.json").write_text(text, encoding="utf-8")
    supervisor.step(now, "gen-1")
    assert record.exists() and any("届ける伝言" in body for _, body in ops.sent)


def test_publication_can_write_after_sweep_of_empty_directories(tmp_path: pathlib.Path) -> None:
    publications = tmp_path / "publications"
    for directory in (publications, publications / "active"):
        for name, age in (("new", 0), ("boundary", 7 * DAY), ("expired", 7 * DAY + 1)):
            path = directory / name
            path.mkdir(parents=True)
            _old(path, NOW - age)
    retention.sweep(tmp_path, NOW, (), None, pytest.fail)
    for directory in (publications, publications / "active"):
        assert not (directory / "expired").exists()
        (directory / "new" / "pending.md").write_text("公開中", encoding="utf-8")
        (directory / "boundary" / "completed.md").write_text("完了", encoding="utf-8")
