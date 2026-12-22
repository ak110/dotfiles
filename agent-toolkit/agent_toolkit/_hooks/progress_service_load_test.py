from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Iterable, Mapping
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import service_load
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_load import Counters, Recorder
from agent_toolkit._atk.loop import place_status, runner, supervisor_records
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
        ("linux", Counters(1, "linux_syscalls", 2, 3, 6, 7, 0.75, 10, 20, 10, 10, 4, 1)),
        ("win32", Counters(1, "windows_transfers", 2, 3, 4, 5)),
        ("darwin", Counters(1)),
    ],
)
def test_process_counter_units(monkeypatch, platform, expected):
    monkeypatch.setattr(service_load, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(service_load.time, "process_time", lambda: 1)
    io = SimpleNamespace(read_count=2, write_count=3, read_bytes=4, write_bytes=5, read_chars=6, write_chars=7)
    monkeypatch.setattr(service_load.psutil, "Process", lambda: SimpleNamespace(io_counters=lambda: io))
    monkeypatch.setattr(service_load, "_thread_io", lambda: ((2, 3, 6, 7), (12, 13, 16, 27), 1))
    monkeypatch.setattr(service_load.child_io, "children_started", lambda: 4)
    monkeypatch.setattr(service_load.os, "times", lambda: SimpleNamespace(children_user=0.5, children_system=0.25))
    assert service_load.read_counters() == expected


@pytest.mark.parametrize("size", [1, 9])
def test_readonly_details_report_the_requested_windows(tmp_path, monkeypatch, capsys, size):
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


@pytest.mark.asyncio
async def test_reaped_children_reads_are_recorded_apart_and_not_judged(tmp_path):
    """委譲先の子の回収で加わる数GBの読み取りは別の欄に記録し、本体の過大と判定しない。  pyfltr: allow-comment"""
    _publish(tmp_path, "generated", "100:123")
    supplied = iter(
        [
            Counters(10, "linux_syscalls", 300, 200, 8000, 4000, 1.0, 0, 0),
            Counters(12, "linux_syscalls", 305, 204, 8700, 4500, 61.0, 5 * 1024**3, 1024),
        ]
    )
    recorder = Recorder(tmp_path, "generated", "100:123", counters=supplied.__next__)
    await _window(recorder, events=6)
    observed, snapshot = projection.read_current(tmp_path, now=_EPOCH + _INTERVAL)
    assert observed == "normal"
    assert snapshot is not None
    row = snapshot.windows[0]
    assert (row.reaped_cpu_seconds, row.unattributed_read_bytes, row.unattributed_write_bytes) == (60.0, 5 * 1024**3, 1024)
    assert "回収した子のCPU 60秒、未帰属（子か終了したスレッド）の読み/書き 5368709120B/1024B" in (
        progress_service_load.format_window(row)
    )


@pytest.mark.asyncio
async def test_residual_without_reaped_children_counts_as_service_reads(tmp_path):
    """子の回収が無い区間の残差（終了した本体スレッドの分）は本体に数え、過大を見落とさない。  pyfltr: allow-comment"""
    _publish(tmp_path, "generated", "100:123")
    supplied = iter(
        [
            Counters(10, "linux_syscalls", 300, 200, 8000, 4000, 1.0, 0, 0, 0, 0, 5, 0),
            Counters(12, "linux_syscalls", 305, 204, 8700, 4500, 1.0, 5 * 1024**3, 0, 40, 0, 5, 0),
        ]
    )
    recorder = Recorder(tmp_path, "generated", "100:123", counters=supplied.__next__)
    await _window(recorder, events=6)
    observed, snapshot = projection.read_current(tmp_path, now=_EPOCH + _INTERVAL)
    assert snapshot is not None
    row = snapshot.windows[0]
    assert (row.read_bytes, row.unattributed_read_bytes) == (700 + 5 * 1024**3, 0)
    assert (row.read_count, row.unattributed_read_count) == (45, 0)
    assert observed == "excessive"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("started", "alive"),
    [((5, 6), (0, 0)), ((5, 5), (1, 0)), ((None, None), (None, None))],
    ids=["区間中に子を起動した", "区間の開始時に子が生存していた", "子の有無を読めない"],
)
async def test_residual_with_possible_children_stays_unattributed(tmp_path, started, alive):
    """回収した子のCPUが増えなくても、子が関わりうる区間の残差は本体へ足さず未帰属に残す。  pyfltr: allow-comment"""
    _publish(tmp_path, "generated", "100:123")
    supplied = iter(
        [
            Counters(10, "linux_syscalls", 300, 200, 8000, 4000, 1.0, 0, 0, 0, 0, started[0], alive[0]),
            Counters(12, "linux_syscalls", 305, 204, 8700, 4500, 1.0, 1024**2, 0, 3, 0, started[1], alive[1]),
        ]
    )
    recorder = Recorder(tmp_path, "generated", "100:123", counters=supplied.__next__)
    await _window(recorder, events=6)
    _, snapshot = projection.read_current(tmp_path, now=_EPOCH + _INTERVAL)
    assert snapshot is not None
    row = snapshot.windows[0]
    assert (row.read_bytes, row.unattributed_read_bytes) == (700, 1024**2)
    assert (row.read_count, row.unattributed_read_count) == (5, 3)


_MEASURE_READS = """
import json, os, pathlib, subprocess, sys, threading
from agent_toolkit._agents_server import service_load

path = pathlib.Path(sys.argv[1])


def thread_read():
    worker = threading.Thread(target=path.read_bytes)
    worker.start()
    worker.join()


def child_read():
    subprocess.run([sys.executable, "-c", f"open({str(path)!r}, 'rb').read()"], check=True)


def fork_read():
    # CPUのtickに満たない短命の子。回収した子のCPUは増えない。
    pid = os.fork()
    if not pid:
        with path.open("rb") as stream:
            stream.read()
        os._exit(0)
    _, status = os.waitpid(pid, 0)
    assert status == 0


actions = {"thread": thread_read, "child": child_read, "fork": fork_read}
before = service_load.read_counters()
for name in sys.argv[2:]:
    actions[name]()
after = service_load.read_counters()
without_children = service_load._without_children(after, before)
own, unattributed = service_load._attribute(
    after.read_bytes - before.read_bytes,
    after.unattributed_read_bytes - before.unattributed_read_bytes,
    without_children=without_children,
)
print(json.dumps({"without_children": without_children, "own": own, "unattributed": unattributed}))
"""


@pytest.mark.skipif(sys.platform != "linux", reason="/proc/self/taskの転送量はLinuxだけが持つ")
@pytest.mark.parametrize(
    ("actions", "service_reads"),
    [
        (("thread",), True),
        (("child",), False),
        (("fork",), False),
        (("thread", "fork"), False),
    ],
    ids=["本体の短命スレッドだけ", "回収した子だけ", "CPUが0の短命の子だけ", "スレッドと短命の子の両方"],
)
def test_linux_counters_attribute_short_threads_and_reaped_children(tmp_path, actions, service_reads):
    """子が関わらなかった区間の残差だけを本体へ足し、子が関わった区間の残差は未帰属に残す。

    計測は新しいプロセスで行う。
    同じワーカーで先に動いた試験の子やスレッドが計測の区間に混ざると、
    子の有無の判定が試験の操作と無関係に変わるため。  pyfltr: allow-comment
    """
    data = tmp_path / "data.bin"
    size = 32 * 1024**2
    data.write_bytes(b"\0" * size)
    measured = subprocess.run(
        [sys.executable, "-c", _MEASURE_READS, str(data), *actions], capture_output=True, text=True, check=False, timeout=60
    )
    assert measured.returncode == 0, measured.stderr
    result = json.loads(measured.stdout)
    assert result["without_children"] == service_reads
    own, unattributed = result["own"], result["unattributed"]
    assert own is not None and unattributed is not None
    if service_reads:
        assert own >= size and unattributed == 0
    else:
        assert own + unattributed >= size * len(actions)
        assert unattributed >= size, "子の読み取りを本体へ足さない"


def _io_text(read_count: int, read_bytes: int) -> bytes:
    return f"rchar: {read_bytes}\nwchar: 0\nsyscr: {read_count}\nsyscw: 0\n".encode()


@pytest.mark.parametrize("error", [FileNotFoundError, ProcessLookupError, PermissionError])
@pytest.mark.parametrize("file", ["io", "children"])
def test_thread_io_treats_exiting_thread_as_gone(tmp_path, monkeypatch, error, file):
    for tid, read_bytes in (("1", 100), ("2", 50)):
        (tmp_path / "task" / tid).mkdir(parents=True)
        (tmp_path / "task" / tid / "io").write_bytes(_io_text(1, read_bytes))
        (tmp_path / "task" / tid / "children").write_bytes(b"")
    (tmp_path / "io").write_bytes(_io_text(2, 150))
    failing = tmp_path / "task" / "2" / file
    original = service_load.pathlib.Path.read_bytes

    def read_bytes(path):
        if path == failing:
            raise error
        return original(path)

    monkeypatch.setattr(service_load.pathlib.Path, "read_bytes", read_bytes)
    own, whole, alive = service_load._LinuxThreadIO(tmp_path)()
    assert own == ((1, 0, 100, 0) if file == "io" else (2, 0, 150, 0))
    assert whole == (2, 0, 150, 0)
    assert alive is None, "消えたスレッドの子の有無は分からない"


class _Orchestrator:
    """オーケストレーター1つへの送信と担当のturn終了だけを持つ偽物。  pyfltr: allow-comment

    負荷はスーパーバイザーの実際の読み取りを使う。
    """

    def __init__(self, reader: runner.AgentsOperations) -> None:
        self.reader = reader
        self.entries: list[dict[str, Any]] = []
        self.sent: list[str] = []
        self.status = "running"

    def launch_status(self, key: str) -> supervisor_records.Launch:
        raise AssertionError(key)

    def drain_remains(self) -> supervisor_records.Remains:
        raise AssertionError("終了待ちは指定していない")

    def disable_service(self) -> str | None:
        raise AssertionError("サービスを無効化しない")

    def audit_remotes(self) -> list[place_status.RemoteState]:
        return []

    def start(self, key: str, arguments: Mapping[str, Any]) -> supervisor_records.Launch:
        del key, arguments
        return supervisor_records.Launch("started", "orchestrator")

    def stop(self, session_id: str) -> None:
        raise AssertionError(f"オーケストレーター{session_id}を止めない")

    def info(self, session_id: str) -> sv.SessionInfo:
        del session_id
        return sv.SessionInfo(self.status)

    def send(self, session_id: str, text: str) -> str | None:
        del session_id
        self.sent.append(text)
        self.status = "running"
        return "reply_started"

    def send_wake(self, session_id: str, text: str, delivery_id: str) -> supervisor_records.WakeResult:
        del delivery_id
        return supervisor_records.wake_result(self.send(session_id, text))

    def wake_status(self, session_id: str, delivery_id: str) -> supervisor_records.WakeResult:
        raise AssertionError("起こしの応答は失われない")

    def take_over_children(self, predecessor: str) -> str | None:
        del predecessor
        return None

    def release_predecessor(self, session_id: str) -> bool:
        raise AssertionError(f"オーケストレーター{session_id}を交代しない")

    def journal(self) -> Iterable[Mapping[str, Any]]:
        return list(self.entries)

    def open_failure(self, proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str:
        pytest.fail(f"質問を作らない: {proposal} {title}")

    def close_failure(self, proposal: str, name: str | None) -> None:
        pytest.fail(f"質問を終了しない: {proposal} {name}")

    def read_service_load(self) -> projection.Snapshot | None:
        return self.reader.read_service_load()

    def registered_lanes(self) -> set[str] | None:
        return set()

    def quota_pressed(self, now: float) -> bool:
        return False

    def publishing_place(self) -> bool:
        return True

    def start_command(self, ident: str, key: str, since: float) -> None:
        pass

    def command_result(self, ident: str) -> supervisor_records.CommandResult | supervisor_records.CommandState:
        return supervisor_records.CommandResult(False)

    def stop_command(self, ident: str) -> None:
        raise AssertionError(ident)

    def end_worker(self, directory: pathlib.Path) -> None:
        seq = len(self.entries) + 1
        body = directory / f"worker-{seq}.md"
        body.write_text("続行できない区分: owner_input", encoding="utf-8")
        row = {"session_id": f"worker-{seq}", "status": "completed", "agent_message_path": str(body)}
        # スーパーバイザーは自分宛ての待機が案内したturn終了（`end:`の鍵）だけを起こす契機にする。  # pyfltr: allow-comment
        recipient = json.loads((directory / "supervisor" / "state.json").read_text(encoding="utf-8"))["supervisor_id"]
        self.entries.append({"seq": seq, "keys": [f"end:worker-{seq}:{seq}"], "recipient": recipient, "row": row})
        self.status = "completed"


async def _record(directory, process, counters, events):
    recorder = Recorder(directory, "gen-a", process, counters=iter(counters).__next__)
    total = 0
    for index, count in enumerate(events):
        total += count
        await _window(recorder, start=index * _INTERVAL, active=3 if count else 0, events=total)


def _load_lines(text):
    return [line for line in text.splitlines() if "agents_serverの負荷" in line]


@pytest.mark.asyncio
async def test_excessive_window_reaches_the_process_loop_orchestrator_once(tmp_path, monkeypatch):
    """サービスの計測が書いた区間を、スーパーバイザーの実際の読み取りでオーケストレーターへの伝言まで通す。

    正常・過大でない0イベント・未計測は伝言に載せず、0イベントで過大と過大だけを1回載せる。
    起こさない点検では負荷を読まず、子プロセスも起動しない。
    サービスが起動し直した後の過大は別の伝言に載せる。  pyfltr: allow-comment
    """
    directory = tmp_path / "agent-toolkit" / "services" / "agents-server"
    monkeypatch.setattr(progress_service_load.service_distribution, "normal_namespace", lambda _caller: directory)
    monkeypatch.setattr(runner.children, "_service_scope", None)
    _publish(directory, "gen-a", "100:123")
    io = ("linux_syscalls", 300, 200, 8000, 4000)
    await _record(
        directory,
        "100:123",
        [
            Counters(10, *io),
            Counters(12, *io),  # 区間1: 正常  # pyfltr: allow-comment
            Counters(12.5, *io),  # 区間2: 過大でない0イベント  # pyfltr: allow-comment
            Counters(200, *io),  # 区間3: 0イベントで過大  # pyfltr: allow-comment
            Counters(201),  # 区間4: 未計測  # pyfltr: allow-comment
            Counters(400, *io),  # 区間5: 過大  # pyfltr: allow-comment
        ],
        [17, 0, 0, 17, 17],
    )
    now = _EPOCH + 5 * _INTERVAL
    monkeypatch.setattr(time, "time", lambda: now)
    reader = runner.AgentsOperations(tmp_path / "loop")
    reads = []
    monkeypatch.setattr(reader, "read_service_load", lambda real=reader.read_service_load: reads.append(1) or real())
    orchestrator = _Orchestrator(reader)
    supervisor = sv.Supervisor(tmp_path / "supervisor", orchestrator)
    supervisor.step(now, "dist")
    orchestrator.status = "completed"

    def no_child(*_args, **_kwargs):
        raise AssertionError("起こさない点検で子プロセスを起動した")

    with monkeypatch.context() as patch:
        patch.setattr(subprocess.Popen, "__init__", no_child)
        supervisor.step(now + 1, "dist")
    assert not orchestrator.sent and not reads, "負荷の告知だけでは起こさず、負荷を読まない"

    orchestrator.end_worker(tmp_path)
    supervisor.step(now + 2, "dist")
    lines = _load_lines(orchestrator.sent[0])
    assert len(lines) == 1
    assert "区間が2件" in lines[0] and "--process 100:123 --first 3 --last 5" in lines[0]

    orchestrator.end_worker(tmp_path)
    supervisor.step(now + 3, "dist")
    assert not _load_lines(orchestrator.sent[1]), "同じ区間は1回だけ伝言に載る"

    _publish(directory, "gen-a", "200:456")
    await _record(directory, "200:456", [Counters(10, *io), Counters(12, *io), Counters(400, *io)], [17, 17])
    monkeypatch.setattr(time, "time", lambda: _EPOCH + 2 * _INTERVAL)
    orchestrator.end_worker(tmp_path)
    supervisor.step(now + 4, "dist")
    lines = _load_lines(orchestrator.sent[2])
    assert len(lines) == 1 and "--process 200:456 --first 2 --last 2" in lines[0], "起動し直した後の過大は別の伝言に載る"
