from __future__ import annotations

import dataclasses
import logging
import os
import pathlib
import sys
import time
from collections.abc import Callable

import psutil

from agent_toolkit._agents_server import load_breakdown
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._common import service_load
from agent_toolkit._common.atomic_file import atomic_write

_LOG = logging.getLogger(__name__)
# 通常1秒の監視巡回が長く止まった時間を、前後の負荷で割らない。pyfltr: allow-comment
_MAX_TICK_GAP_SECONDS = 15


@dataclasses.dataclass(frozen=True)
class Counters:
    cpu_seconds: float | None
    io_source: service_load.IOSource | None = None
    read_count: int | None = None
    write_count: int | None = None
    read_bytes: int | None = None
    write_bytes: int | None = None
    reaped_cpu_seconds: float | None = None
    unattributed_read_bytes: int | None = None
    unattributed_write_bytes: int | None = None
    unattributed_read_count: int | None = None
    unattributed_write_count: int | None = None
    children_started: int | None = None
    children_alive: int | None = None


_IO_FIELDS = (b"syscr", b"syscw", b"rchar", b"wchar")


def _parse_io(raw: bytes) -> tuple[int, int, int, int]:
    values = dict(line.split(b": ", 1) for line in raw.splitlines() if b": " in line)
    counts = [int(values[key]) for key in _IO_FIELDS]
    return counts[0], counts[1], counts[2], counts[3]


_TASK_GONE = (FileNotFoundError, ProcessLookupError, PermissionError)


class _LinuxThreadIO:
    """自プロセスのスレッドごとの転送量を足し上げ、回収した子の累積を本体から分ける。

    `/proc/self/io`は回収した子と終了したスレッドの生涯の累積を回収の時点で加える。agents_serverは委譲先
    （Claude CLI、Codex app-server）を子として持つため、子の終了した区間に数GBの読み取りが本体へ加わっていた。
    `/proc/self/task/<tid>/io`はそのスレッドだけを数えるので、前回の値との差を足し上げて本体の累積にする。
    終了したスレッドの前回からの差は本体から外れ、合計との差（未帰属）へ入る。
    終了中のスレッドの読み取りは消えたものと同じ失敗（ENOENT、ESRCH、EACCES）になるため、消えたスレッドとして扱う。
    区間の帰属は`_attribute`が決める。  pyfltr: allow-comment
    """

    def __init__(self, root: pathlib.Path = pathlib.Path("/proc/self")) -> None:
        self._root = root
        self._threads: dict[str, tuple[int, int, int, int]] = {}
        self._total = [0, 0, 0, 0]

    def __call__(self) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int], int | None]:
        current = {}
        alive: int | None = 0
        with os.scandir(self._root / "task") as tasks:
            for task in tasks:
                try:
                    current[task.name] = _parse_io(pathlib.Path(task.path, "io").read_bytes())
                except _TASK_GONE:
                    alive = None
                    continue
                try:
                    children = pathlib.Path(task.path, "children").read_bytes().split()
                except _TASK_GONE:
                    alive = None
                else:
                    alive = None if alive is None else alive + len(children)
        for tid, values in current.items():
            before = self._threads.get(tid, (0, 0, 0, 0))
            for index, (now, then) in enumerate(zip(values, before, strict=True)):
                self._total[index] += max(0, now - then)
        self._threads = current
        whole = _parse_io((self._root / "io").read_bytes())
        own = (self._total[0], self._total[1], self._total[2], self._total[3])
        return own, whole, alive


_thread_io = _LinuxThreadIO()

_SPAWN_EVENTS = frozenset({"subprocess.Popen", "os.fork", "os.forkpty", "os.posix_spawn", "os.spawn", "os.system"})
_spawns = [0]
_spawn_counter_installed = [False]


def _count_spawn(event: str, _arguments: tuple[object, ...]) -> None:
    if event in _SPAWN_EVENTS:
        _spawns[0] += 1


def _children_started() -> int:
    """このプロセスが起動した子の累積数。初回の呼び出しで数え始め、以後の起動を数える。

    短命の子は監視の巡回の間に起動・回収されて生存中の子にも回収した子のCPU（tick単位）にも現れないため、
    起動の監査イベントで数える。  pyfltr: allow-comment
    """
    if not _spawn_counter_installed[0]:
        sys.addaudithook(_count_spawn)
        _spawn_counter_installed[0] = True
    return _spawns[0]


def read_counters() -> Counters:
    try:
        cpu = time.process_time()
    except OSError:
        cpu = None
    if sys.platform not in ("linux", "win32"):
        return Counters(cpu)
    if sys.platform == "linux":
        try:
            started = _children_started()
            own, whole, alive = _thread_io()
            children = os.times()
        except OSError, ValueError, KeyError:
            return Counters(cpu)
        # キャッシュ経由の読込も数えるため、物理I/Oでなくsyscallの転送量を使う。pyfltr: allow-comment
        # 回収分は合計から本体を引いた値で、子のCPUと合わせて別の欄に置き、負荷の判定に使わない。pyfltr: allow-comment
        return Counters(
            cpu,
            "linux_syscalls",
            own[0],
            own[1],
            own[2],
            own[3],
            children.children_user + children.children_system,
            whole[2] - own[2],
            whole[3] - own[3],
            whole[0] - own[0],
            whole[1] - own[1],
            started,
            alive,
        )
    try:
        io = psutil.Process().io_counters()
    except OSError, psutil.Error, NotImplementedError:
        return Counters(cpu)
    # Windowsのプロセス転送統計からファイルだけを分離することはできない。子の転送は含まない。pyfltr: allow-comment
    return Counters(cpu, "windows_transfers", io.read_count, io.write_count, io.read_bytes, io.write_bytes)


def _delta[T: (int, float)](current: T | None, previous: T | None) -> T | None:
    if current is None or previous is None or not 0 <= previous <= current:
        return None
    return current - previous


def _attribute(own: int | None, residual: int | None, *, without_children: bool) -> tuple[int | None, int | None]:
    """合計とスレッドの和の差（残差）を、区間に子が関わらなかったと断定できるときだけ本体へ足す。

    残差は回収した子の生涯の累積と、区間中に終了した本体のスレッドの分の和で、2つを分ける手段がない。
    子を起動せず、区間の開始時に生存中の子もなく、回収した子のCPUも増えていない区間の残差は、
    終了した本体のスレッドの分なので本体へ足し、本体の過大を見落とさない。
    それ以外（子が関わった、または子の有無を読めない区間）は未帰属として残し、本体の判定に使わない。  pyfltr: allow-comment
    """
    if own is None or residual is None or not without_children:
        return own, residual
    return own + residual, 0


def _without_children(current: Counters, prior: Counters) -> bool:
    return (
        _delta(current.children_started, prior.children_started) == 0
        and prior.children_alive == 0
        and _delta(current.reaped_cpu_seconds, prior.reaped_cpu_seconds) == 0
    )


@dataclasses.dataclass(frozen=True)
class _Baseline:
    at: float
    wall_time: float
    events: int
    counters: Counters


class Recorder:
    def __init__(
        self,
        directory: pathlib.Path,
        generation: str,
        process: str,
        *,
        counters: Callable[[], Counters] = read_counters,
    ) -> None:
        self._snapshot = service_load.Snapshot(schema_version=1, generation=generation, process=process, windows=[])
        self._path = directory / (generation + service_load.FILE_SUFFIX)
        self._counters = counters
        self._previous: _Baseline | None = None
        self._last_tick: tuple[float, float] | None = None
        self._peak = 0
        self._sequence = 0
        self._write_failed = False
        self.ingress_events = 0
        self.totals = load_breakdown.Totals()

    async def sample(self, *, at: float, wall_time: float, active: int, events: int) -> None:
        last_tick, self._last_tick = self._last_tick, (at, wall_time)
        if last_tick is not None and not (
            0 <= at - last_tick[0] <= _MAX_TICK_GAP_SECONDS and 0 <= wall_time - last_tick[1] <= _MAX_TICK_GAP_SECONDS
        ):
            self._previous = None
            self._peak = 0
            if self._snapshot.windows:
                self._snapshot.windows.clear()
                await self._store()
        self._peak = max(self._peak, active)
        previous = self._previous
        if previous is not None and at - previous.at < service_load.INTERVAL_SECONDS:
            return
        current = self._counters()
        breakdown = self.totals.rotate() if load_breakdown.CURRENT.get() is self.totals else None
        self._previous = _Baseline(at, wall_time, events, current)
        peak, self._peak = self._peak, active
        if previous is None:
            return
        self._sequence += 1
        prior = previous.counters
        source = current.io_source if current.io_source == prior.io_source else None
        reaped_cpu = _delta(current.reaped_cpu_seconds, prior.reaped_cpu_seconds)
        without_children = _without_children(current, prior)
        attributed = {
            name: _attribute(
                _delta(getattr(current, name), getattr(prior, name)) if source else None,
                _delta(getattr(current, f"unattributed_{name}"), getattr(prior, f"unattributed_{name}")) if source else None,
                without_children=without_children,
            )
            for name in ("read_count", "write_count", "read_bytes", "write_bytes")
        }
        self._snapshot.windows.append(
            service_load.Window(
                sequence=self._sequence,
                breakdown=breakdown,
                started_at=previous.wall_time,
                ended_at=wall_time,
                elapsed_seconds=at - previous.at,
                cpu_seconds=_delta(current.cpu_seconds, prior.cpu_seconds),
                io_source=source,
                read_count=attributed["read_count"][0],
                write_count=attributed["write_count"][0],
                read_bytes=attributed["read_bytes"][0],
                write_bytes=attributed["write_bytes"][0],
                reaped_cpu_seconds=reaped_cpu,
                unattributed_read_bytes=attributed["read_bytes"][1],
                unattributed_write_bytes=attributed["write_bytes"][1],
                unattributed_read_count=attributed["read_count"][1],
                unattributed_write_count=attributed["write_count"][1],
                active_agents_peak=peak,
                events=events - previous.events,
            )
        )
        del self._snapshot.windows[: -service_load.HISTORY_SIZE]
        await self._store()

    async def _store(self) -> None:
        try:
            await run_file_operation(atomic_write, self._path, self._snapshot.serialize())
        except OSError:
            if not self._write_failed:
                _LOG.exception("管理サービスの区間計測を保存できません。次の区間で再試行します")
            self._write_failed = True
        else:
            self._write_failed = False
