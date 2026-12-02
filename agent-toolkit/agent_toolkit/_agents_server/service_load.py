from __future__ import annotations

import dataclasses
import logging
import pathlib
import sys
import time
from collections.abc import Callable

import psutil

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


def read_counters() -> Counters:
    try:
        cpu = time.process_time()
    except OSError:
        cpu = None
    if sys.platform not in ("linux", "win32"):
        return Counters(cpu)
    try:
        io = psutil.Process().io_counters()
    except OSError, psutil.Error, NotImplementedError:
        return Counters(cpu)
    if sys.platform == "linux":
        # キャッシュ経由の読込も数えるため、物理I/Oでなくsyscallの転送量を使う。pyfltr: allow-comment
        return Counters(cpu, "linux_syscalls", io.read_count, io.write_count, io.read_chars, io.write_chars)
    # Windowsのプロセス転送統計からファイルだけを分離することはできない。pyfltr: allow-comment
    return Counters(cpu, "windows_transfers", io.read_count, io.write_count, io.read_bytes, io.write_bytes)


def _delta[T: (int, float)](current: T | None, previous: T | None) -> T | None:
    if current is None or previous is None or not 0 <= previous <= current:
        return None
    return current - previous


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
        self._previous = _Baseline(at, wall_time, events, current)
        peak, self._peak = self._peak, active
        if previous is None:
            return
        self._sequence += 1
        prior = previous.counters
        source = current.io_source if current.io_source == prior.io_source else None
        self._snapshot.windows.append(
            service_load.Window(
                sequence=self._sequence,
                started_at=previous.wall_time,
                ended_at=wall_time,
                elapsed_seconds=at - previous.at,
                cpu_seconds=_delta(current.cpu_seconds, prior.cpu_seconds),
                io_source=source,
                read_count=_delta(current.read_count, prior.read_count) if source else None,
                write_count=_delta(current.write_count, prior.write_count) if source else None,
                read_bytes=_delta(current.read_bytes, prior.read_bytes) if source else None,
                write_bytes=_delta(current.write_bytes, prior.write_bytes) if source else None,
                active_agents_peak=peak,
                events=events - previous.events,
            )
        )
        del self._snapshot.windows[: -service_load.HISTORY_SIZE]
        await self._store()

    async def _store(self) -> None:
        try:
            await run_file_operation(atomic_write, self._path, self._snapshot.model_dump_json())
        except OSError:
            if not self._write_failed:
                _LOG.exception("管理サービスの区間計測を保存できません。次の区間で再試行します")
            self._write_failed = True
        else:
            self._write_failed = False
