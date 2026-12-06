from __future__ import annotations

import json
import time
from collections.abc import Iterable, Mapping
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import service_load
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_load import Counters, Recorder
from agent_toolkit._atk.loop import runner
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._common import progress_service_load
from agent_toolkit._common import service_load as projection

if TYPE_CHECKING:
    import pathlib

_INTERVAL = projection.INTERVAL_SECONDS
_EPOCH = 1_800_000_000


def _publish(directory: pathlib.Path, generation: str, pid: str) -> None:
    registry = GenerationRegistry(directory)
    registry.reserve(generation, directory, "2.0.0")
    registry.publish(generation, endpoint="test", process=pid)


async def _window(recorder: Recorder, *, start: int = 0, active: int = 0, events: int = 0) -> None:
    for tick in range(1 if start else 0, _INTERVAL + 1):
        await recorder.sample(
            at=start + tick,
            wall_time=_EPOCH + start + tick,
            active=active if tick == 5 else 0,
            events=events if tick == _INTERVAL else 0,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("final", "events", "expected"),
    [
        (Counters(12, "linux_syscalls", 305, 204, 8700, 4500), 17, "normal"),
        (Counters(12, "linux_syscalls", 305, 204, 8700, 4500), 0, "quiet"),
        (Counters(50, "linux_syscalls", 305, 204, 8700, 4500), 17, "excessive"),
        (Counters(50, "linux_syscalls", 305, 204, 8700, 4500), 0, "quiet_excessive"),
        (Counters(12), 17, "unmeasured"),
        (Counters(12, "windows_transfers", 305, 204, 8700, 4500), 17, "unmeasured"),
        (Counters(12, "linux_syscalls", 80_000, 204, 8700, 4500), 0, "quiet_excessive"),
        (Counters(12, "linux_syscalls", 305, 204, 2 * 1024**3, 4500), 0, "quiet_excessive"),
        (Counters(8, "linux_syscalls", 305, 204, 8700, 4500), 0, "unmeasured"),
    ],
)
async def test_interval_measurement(tmp_path, final, events, expected):
    directory = tmp_path / "agent-toolkit" / "services" / "agents-server"
    _publish(directory, "generated", "100:123")
    supplied = iter([Counters(10, "linux_syscalls", 300, 200, 8000, 4000), final])
    recorder = Recorder(directory, "generated", "100:123", counters=supplied.__next__)
    now = _EPOCH + _INTERVAL

    await _window(recorder, active=3, events=events)
    observed, snapshot = projection.read_current(directory, now=now)
    assert observed == expected
    assert snapshot is not None
    assert len(snapshot.windows) == 1
    row = snapshot.windows[0]
    assert (row.active_agents_peak, row.events, row.elapsed_seconds) == (3, events, _INTERVAL)
    if expected in ("normal", "quiet"):
        assert (row.cpu_seconds, row.read_count, row.write_count, row.read_bytes, row.write_bytes) == (2, 5, 4, 700, 500)


@pytest.mark.asyncio
async def test_gap_and_generation_boundaries(tmp_path):
    _publish(tmp_path, "before", "101:123")
    counters = iter(Counters(float(cpu)) for cpu in (2, 42, 1042, 1047))
    recorder = Recorder(tmp_path, "before", "101:123", counters=counters.__next__)

    await _window(recorder)
    status, snapshot = projection.read_current(tmp_path, now=_EPOCH + _INTERVAL)
    assert status == "quiet_excessive"
    assert snapshot is not None
    assert snapshot.windows[0].cpu_seconds == 40

    resume = 2 * _INTERVAL
    await recorder.sample(at=resume, wall_time=_EPOCH + resume, active=5, events=11)
    assert projection.read_current(tmp_path, now=_EPOCH + resume) == ("unmeasured", None)
    for tick in range(1, _INTERVAL + 1):
        await recorder.sample(at=resume + tick, wall_time=_EPOCH + resume + tick, active=1, events=11)
    now = _EPOCH + resume + _INTERVAL
    status, snapshot = projection.read_current(tmp_path, now=now)
    assert status == "unmeasured"
    assert snapshot is not None
    last = snapshot.windows[0]
    assert (last.sequence, last.cpu_seconds, last.active_agents_peak, last.events) == (2, 5, 5, 0)

    _publish(tmp_path, "before", "102:124")
    assert projection.read_current(tmp_path, now=now) == ("generation_changed", None)
    _publish(tmp_path, "after", "103:125")
    assert projection.read_current(tmp_path, now=now) == ("generation_changed", None)


@pytest.mark.asyncio
async def test_no_subinterval_writes_or_reads_and_persistence_failure_is_nonfatal(tmp_path, monkeypatch):
    counts = []
    stores = []

    def counters() -> Counters:
        counts.append(None)
        return Counters(len(counts))

    def unavailable(_path, data):
        stores.append(data)
        raise PermissionError("isolated test")

    monkeypatch.setattr(service_load, "atomic_write", unavailable)
    recorder = Recorder(tmp_path, "gen", "101:456", counters=counters)
    for tick in range(_INTERVAL):
        recorder.ingress_events += 1
        await recorder.sample(at=tick, wall_time=_EPOCH + tick, active=0, events=recorder.ingress_events)
    assert len(counts) == 1
    assert not stores
    await recorder.sample(at=_INTERVAL, wall_time=_EPOCH + _INTERVAL, active=0, events=recorder.ingress_events)
    assert len(counts) == 2
    assert len(stores) == 1
    assert json.loads(stores[0])["windows"][0]["events"] == _INTERVAL - 1


def test_old_or_invalid_state_does_not_create_files(tmp_path):
    assert projection.read_current(tmp_path, now=_EPOCH) == ("unmeasured", None)
    assert not any(tmp_path.iterdir())
    _publish(tmp_path, "old", "101:456")
    assert projection.read_current(tmp_path, now=_EPOCH) == ("unmeasured", None)
    output = tmp_path / ("old" + projection.FILE_SUFFIX)
    output.write_text("{}", encoding="utf-8")
    assert projection.read_current(tmp_path, now=_EPOCH) == ("unmeasured", None)
    output.write_bytes(b" " * (17 * 1024))
    assert projection.read_current(tmp_path, now=_EPOCH) == ("unmeasured", None)


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("linux", Counters(1, "linux_syscalls", 2, 3, 6, 7)),
        ("win32", Counters(1, "windows_transfers", 2, 3, 4, 5)),
        ("darwin", Counters(1)),
    ],
)
def test_process_counter_units(monkeypatch, platform, expected):
    monkeypatch.setattr(service_load, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(service_load.time, "process_time", lambda: 1)
    io = SimpleNamespace(read_count=2, write_count=3, read_bytes=4, write_bytes=5, read_chars=6, write_chars=7)
    monkeypatch.setattr(service_load.psutil, "Process", lambda: SimpleNamespace(io_counters=lambda: io))
    assert service_load.read_counters() == expected


@pytest.mark.parametrize("size", [1, 9])
def test_readonly_details_report_the_requested_windows(tmp_path, monkeypatch, capsys, size):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    directory = tmp_path / "agent-toolkit" / "services" / "agents-server"
    monkeypatch.setattr(progress_service_load.service_distribution, "normal_namespace", lambda _caller: directory)
    monkeypatch.setattr(time, "time", lambda: _EPOCH)
    _publish(directory, "example-generation", "100:123")
    # 18:42の実通知は区間4〜9。通知に必要な計測値だけを再現する。  # pyfltr: allow-comment
    observed = (
        (301, 10, 3215, 32.4, 1419185, 8694, 5324615428, 175721725),
        (301, 10, 7516, 29.08, 675426, 8052, 2245170605, 227008777),
        (300, 10, 8398, 29.39, 1057574, 9096, 3815526135, 212853374),
        (301, 9, 7727, 30.74, 1854477, 24231, 6876152501, 185536885),
        (300, 8, 3810, 18.93, 1445812, 77156, 5381673717, 132319672),
        (300, 9, 3397, 20.52, 1690479, 240457, 5460236274, 317120572),
    )
    inputs = (*observed, *observed[:3])[:size]
    windows = [
        projection.Window(
            sequence=sequence,
            started_at=end - elapsed,
            ended_at=end,
            elapsed_seconds=elapsed,
            active_agents_peak=active,
            events=events,
            cpu_seconds=cpu,
            io_source="linux_syscalls",
            read_count=reads,
            write_count=writes,
            read_bytes=read_bytes,
            write_bytes=write_bytes,
        )
        for index, (elapsed, active, events, cpu, reads, writes, read_bytes, write_bytes) in enumerate(inputs)
        for sequence, end in [(4 + index, _EPOCH - (size - index - 1) * _INTERVAL)]
    ]
    sample = projection.Snapshot(schema_version=1, generation="example-generation", process="100:123", windows=windows)
    (directory / ("example-generation" + projection.FILE_SUFFIX)).write_text(sample.model_dump_json(), encoding="utf-8")
    args = [
        "run-script",
        "progress-check-detail",
        "--",
        "--category",
        "service_load",
        "--generation",
        "example-generation",
        "--process",
        "100:123",
        "--first",
        "4",
        "--last",
        str(size + 3),
        "--json",
    ]
    with pytest.raises(SystemExit, match="0"):
        atk.main(args, home=tmp_path)
    result = json.loads(capsys.readouterr().out)["service_load"]
    assert result["count"] == size
    assert [row["sequence"] for row in result["windows"]] == list(range(4, 4 + size))

    with pytest.raises(SystemExit, match="1"):
        atk.main([*args, "--first", "3"], home=tmp_path)
    result = json.loads(capsys.readouterr().out)["service_load"]
    assert result["count"] is None and result["unconfirmed"]
    normal = [
        window.model_copy(update={"cpu_seconds": 0, "read_count": 0, "write_count": 0, "read_bytes": 0, "write_bytes": 0})
        for window in windows
    ]
    (directory / ("example-generation" + projection.FILE_SUFFIX)).write_text(
        sample.model_copy(update={"windows": normal}).model_dump_json(), encoding="utf-8"
    )
    with pytest.raises(SystemExit, match="0"):
        atk.main(args, home=tmp_path)
    result = json.loads(capsys.readouterr().out)["service_load"]
    assert result["count"] == 0 and result["unconfirmed"] is None

    _publish(directory, "another-generation", "101:124")
    with pytest.raises(SystemExit, match="1"):
        atk.main(args, home=tmp_path)
    result = json.loads(capsys.readouterr().out)["service_load"]
    assert result["count"] is None and result["windows"] == []


class _Orchestrator:
    """統括1つへの送信と担当のturn終了だけを持つ偽物。負荷は監督の実際の読み取りを使う。  pyfltr: allow-comment"""

    def __init__(self, reader: runner.AgentsOperations) -> None:
        self.reader = reader
        self.entries: list[dict[str, Any]] = []
        self.sent: list[str] = []
        self.status = "running"

    def start(self, key: str, arguments: Mapping[str, Any]) -> sv.Launch:
        del key, arguments
        return sv.Launch("started", "orchestrator")

    def stop(self, session_id: str) -> None:
        raise AssertionError(f"統括{session_id}を止めない")

    def info(self, session_id: str) -> sv.SessionInfo:
        del session_id
        return sv.SessionInfo(self.status)

    def send(self, session_id: str, text: str) -> str | None:
        del session_id
        self.sent.append(text)
        self.status = "running"
        return "reply_started"

    def journal(self) -> Iterable[Mapping[str, Any]]:
        return list(self.entries)

    def notify(self, title: str) -> None:
        raise AssertionError(f"通知しない: {title}")

    def read_service_load(self) -> projection.Snapshot | None:
        return self.reader.read_service_load()

    def end_worker(self, directory: pathlib.Path) -> None:
        seq = len(self.entries) + 1
        body = directory / f"worker-{seq}.md"
        body.write_text("報告", encoding="utf-8")
        row = {"session_id": f"worker-{seq}", "status": "completed", "agent_message_path": str(body)}
        self.entries.append({"seq": seq, "row": row})
        self.status = "completed"


@pytest.mark.asyncio
async def test_excessive_window_reaches_the_process_loop_orchestrator_once(tmp_path, monkeypatch):
    """サービスの計測が書いた正常・過大の区間を、監督の実際の読み取りで統括への伝言まで通す。  pyfltr: allow-comment"""
    directory = tmp_path / "agent-toolkit" / "services" / "agents-server"
    monkeypatch.setattr(progress_service_load.service_distribution, "normal_namespace", lambda _caller: directory)
    _publish(directory, "gen-a", "100:123")
    supplied = iter(
        [
            Counters(10, "linux_syscalls", 300, 200, 8000, 4000),
            Counters(12, "linux_syscalls", 305, 204, 8700, 4500),
            Counters(200, "linux_syscalls", 310, 208, 9400, 5000),
        ]
    )
    recorder = Recorder(directory, "gen-a", "100:123", counters=supplied.__next__)
    await _window(recorder, active=3, events=17)
    await _window(recorder, start=_INTERVAL, active=3, events=17)
    now = _EPOCH + 2 * _INTERVAL
    monkeypatch.setattr(time, "time", lambda: now)
    orchestrator = _Orchestrator(runner.AgentsOperations(tmp_path / "loop"))
    supervisor = sv.Supervisor(tmp_path / "supervisor", orchestrator)
    supervisor.step(now, "dist")

    orchestrator.end_worker(tmp_path)
    supervisor.step(now + 1, "dist")
    lines = [line for line in orchestrator.sent[0].splitlines() if "agents_serverの負荷" in line]
    assert len(lines) == 1, "正常な区間1を除き、過大な区間2だけが伝言に載る"
    assert "区間2" in lines[0] and "--first 2 --last 2" in lines[0]

    orchestrator.end_worker(tmp_path)
    supervisor.step(now + 2, "dist")
    assert "agents_serverの負荷" not in orchestrator.sent[1], "同じ区間は1回だけ伝言に載る"
