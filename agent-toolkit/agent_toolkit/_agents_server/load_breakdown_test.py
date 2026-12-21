from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from agent_toolkit._agents_server import load_breakdown, retained_results, service_load
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._common import service_load as schema

if TYPE_CHECKING:
    import pathlib


@pytest.mark.asyncio
async def test_thread_cpu_and_calls_share_window(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = service_load.Recorder(tmp_path, "test", "111:222", counters=lambda: service_load.Counters(2))
    clock = iter([10, 12, 19, 20, 25, 30, 100, 120])
    monkeypatch.setattr(load_breakdown, "_cpu", lambda: next(clock))

    async def tick(at: int) -> None:
        await recorder.sample(at=at, wall_time=at, active=8, events=at)

    with load_breakdown.CURRENT.set(recorder.totals):
        load_breakdown.request("heartbeat", 5)
        await tick(0)
        load_breakdown.request("full", 8)
        load_breakdown.request("partial", 2)
        load_breakdown.request("partial", 1)
        observed = await run_file_operation(retained_results.result_state, tmp_path / "a.json", (2, "end"))
        assert observed == "unpublished"
        await run_file_operation(retained_results.expose_legacy_slots, tmp_path, "root")
        for at in range(10, 301, 10):
            await tick(at)
        path = tmp_path / "test.load.json"
        row = schema.Snapshot.model_validate_json(path.read_bytes()).windows[0]
        assert row.breakdown is not None
        assert row.breakdown.main_cpu_ns == 20
        assert row.breakdown.calls == {"full": 1, "partial": 2, "result_state": 1, "legacy_slots": 1}
        assert row.breakdown.targets == {"full": 8, "partial": 3}
        assert row.breakdown.cpu_ns == {"result_state": 7, "legacy_slots": 5}
        assert row.active_agents_peak == 8
        assert schema.Window.model_validate(row.model_dump(exclude={"breakdown"})).breakdown is None
        load_breakdown.request("heartbeat", 4)
        for at in range(400, 701, 10):
            await tick(at)
        sample = schema.Snapshot.model_validate_json(path.read_bytes())
        assert len(sample.windows) == 1
        assert sample.windows[0].breakdown == schema.Breakdown(main_cpu_ns=20)


def test_missing_clock_and_overlapping_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    totals = load_breakdown.Totals()
    with load_breakdown.CURRENT.set(totals):
        with load_breakdown.measure("inventory"):
            totals.rotate()
        monkeypatch.setattr(load_breakdown, "_cpu", lambda: None)
        with pytest.raises(OSError), load_breakdown.measure("result_state"):
            raise OSError
        values = totals.rotate()
        assert values.main_cpu_ns is None
        assert values.cpu_ns == {}
        assert values.calls == values.incomplete == {"inventory": 1, "result_state": 1}


@pytest.mark.asyncio
async def test_parallel_workers(tmp_path: pathlib.Path) -> None:
    totals = load_breakdown.Totals()
    with load_breakdown.CURRENT.set(totals):
        await asyncio.gather(
            *(run_file_operation(retained_results.result_state, tmp_path / "test.json", (1, "end")) for _ in range(50))
        )
    assert totals.rotate().calls == {"result_state": 50}


@pytest.mark.asyncio
async def test_full_history_keeps_load_with_large_breakdowns(tmp_path: pathlib.Path) -> None:
    recorder = service_load.Recorder(tmp_path, "test", "111:222", counters=lambda: service_load.Counters(2))
    for at in range(0, 2701, 10):
        await recorder.sample(at=at, wall_time=at, active=8, events=at)
    snapshot = schema.Snapshot.model_validate_json((tmp_path / "test.load.json").read_bytes())
    for row in snapshot.windows:
        row.breakdown = schema.Breakdown(cpu_ns={str(i): 123456789 for i in range(120)})
    data = snapshot.serialize()
    assert len(data.encode()) <= 16 * 1024
    restored = schema.Snapshot.model_validate_json(data)
    assert len(restored.windows) == 9
    assert restored.windows[0].breakdown is None
    assert restored.windows[-1].breakdown is not None
    assert all(row.active_agents_peak == 8 for row in restored.windows)


@pytest.mark.asyncio
async def test_per_connection_threads_and_origins_reach_the_window_record(tmp_path: pathlib.Path) -> None:
    """接続ごとのスレッドのCPU・読み取りと接続元の数が、負荷の区間の記録ファイルに出る。  pyfltr: allow-comment"""
    recorder = service_load.Recorder(tmp_path, "test", "111:222", counters=lambda: service_load.Counters(2))
    kind = load_breakdown.PER_CALL_THREAD_PREFIX
    with load_breakdown.CURRENT.set(recorder.totals):
        await recorder.sample(at=0, wall_time=0, active=2, events=0)
        recorder.totals.call(kind, "_agents_server.service_transport:receive", 7, (4096, 3, 2))
        load_breakdown.origin("python3:list_sessions")
        load_breakdown.origin("python3:list_sessions")
        for at in range(10, 301, 10):
            await recorder.sample(at=at, wall_time=at, active=2, events=at)
    row = schema.Snapshot.model_validate_json((tmp_path / "test.load.json").read_bytes()).windows[0]
    assert row.breakdown is not None
    assert row.breakdown.thread_cpu_ns[kind] == 7
    assert row.breakdown.site_cpu_ns["_agents_server.service_transport:receive"] == 7
    assert row.breakdown.thread_read_bytes == {kind: 4096}
    assert row.breakdown.thread_read_count == {kind: 3}
    assert row.breakdown.thread_write_count == {kind: 2}
    assert row.breakdown.origins == {"python3:list_sessions": 2}
