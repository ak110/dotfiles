from __future__ import annotations

import contextlib
import contextvars
import functools
import pathlib
import re
import sys
import threading
import time
from collections.abc import Callable, Generator
from types import FrameType
from typing import Any, Literal

from agent_toolkit._agents_server import child_io
from agent_toolkit._common.service_load import Breakdown

type Operation = Literal[
    "snapshot", "restore", "result_state", "legacy_slots", "projection_rows", "write_projection", "fingerprint", "inventory"
]
type Request = Literal["full", "partial", "heartbeat", "deliveries", "reload"]


def _cpu() -> int | None:
    try:
        return time.thread_time_ns()
    except OSError:
        return None


class Totals:
    """workerとイベントループで共有する。区間をまたぐ呼出しのCPUはどちらにも足さない。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values = Breakdown()
        self._main: int | None = None

    def rotate(self) -> Breakdown:
        with self._lock:
            values, self._values = self._values, Breakdown()
            before, self._main = self._main, _cpu()
            if before is not None and self._main is not None and self._main >= before:
                values.main_cpu_ns = self._main - before
        values.site_cpu_ns = _top(values.site_cpu_ns)
        values.site_read_bytes = _top(values.site_read_bytes)
        values.site_read_count = _top(values.site_read_count)
        values.child_read_count = _top(values.child_read_count)
        values.child_write_count = _top(values.child_write_count)
        values.origins = _top(values.origins)
        return values

    def ended_child(self, name: str, read_count: int, write_count: int) -> None:
        with self._lock:
            for values, count in (
                (self._values.child_read_count, read_count),
                (self._values.child_write_count, write_count),
            ):
                values[name] = values.get(name, 0) + count

    def call(self, kind: str, site: str, cpu_ns: int, transfer: tuple[int, int, int] | None) -> None:
        with self._lock:
            values = self._values
            values.thread_cpu_ns[kind] = values.thread_cpu_ns.get(kind, 0) + cpu_ns
            values.site_cpu_ns[site] = values.site_cpu_ns.get(site, 0) + cpu_ns
            if transfer is not None:
                for counts, value in zip(
                    (values.thread_read_bytes, values.thread_read_count, values.thread_write_count), transfer, strict=True
                ):
                    counts[kind] = counts.get(kind, 0) + value

    def origin(self, name: str) -> None:
        with self._lock:
            origins = self._values.origins
            origins[name] = origins.get(name, 0) + 1

    def sample(self, kind: str, site: str, cpu_ns: int, read: tuple[int, int] | None = None) -> None:
        with self._lock:
            values = self._values
            values.thread_cpu_ns[kind] = values.thread_cpu_ns.get(kind, 0) + cpu_ns
            values.site_cpu_ns[site] = values.site_cpu_ns.get(site, 0) + cpu_ns
            if read is not None:
                if read[0] > 0:
                    values.thread_read_bytes[kind] = values.thread_read_bytes.get(kind, 0) + read[0]
                    values.site_read_bytes[site] = values.site_read_bytes.get(site, 0) + read[0]
                if read[1] > 0:
                    values.thread_read_count[kind] = values.thread_read_count.get(kind, 0) + read[1]
                    values.site_read_count[site] = values.site_read_count.get(site, 0) + read[1]

    def request(self, name: Request, targets: int) -> None:
        with self._lock:
            values = self._values
            values.calls[name] = values.calls.get(name, 0) + 1
            values.targets[name] = values.targets.get(name, 0) + targets

    @contextlib.contextmanager
    def measure(self, name: Operation) -> Generator[None]:
        with self._lock:
            values = self._values
        start = _cpu()
        try:
            yield
        finally:
            end = _cpu()
            with self._lock:
                calls = self._values.calls
                calls[name] = calls.get(name, 0) + 1
                if self._values is not values or start is None or end is None or end < start:
                    self._values.incomplete[name] = self._values.incomplete.get(name, 0) + 1
                else:
                    values.cpu_ns[name] = values.cpu_ns.get(name, 0) + end - start


def _top(values: dict[str, int]) -> dict[str, int]:
    ranked = sorted(values.items(), key=lambda item: item[1], reverse=True)
    if len(ranked) <= SITE_LIMIT:
        return values
    return dict(ranked[: SITE_LIMIT - 1]) | {"other": sum(value for _, value in ranked[SITE_LIMIT - 1 :])}


def _task_read(native_id: int | None) -> tuple[int, int] | None:
    if native_id is None:
        return None
    try:
        raw = pathlib.Path(f"/proc/self/task/{native_id}/io").read_bytes()
    except OSError:
        return None
    values = dict(line.split(b": ", 1) for line in raw.splitlines() if b": " in line)
    return int(values[b"rchar"]), int(values[b"syscr"])


def _thread_transfer() -> tuple[int, int, int] | None:
    try:
        raw = pathlib.Path("/proc/thread-self/io").read_bytes()
    except OSError:
        return None
    values = dict(line.split(b": ", 1) for line in raw.splitlines() if b": " in line)
    return int(values[b"rchar"]), int(values[b"syscr"]), int(values[b"syscw"])


def counted_call[T](totals: Totals, kind: str, function: Callable[..., T], *arguments: Any) -> T:
    """接続ごとのスレッドで呼び、そのCPUと読み書きを呼出しごとに足す。

    接続ごとのスレッドは接続の終了とともに終わり、1秒ごとの標本にも`/proc/self/task`の差にも最後の分が残らないため、
    呼出しの前後の差で数える。標本は同じスレッドを数えない（`PER_CALL_THREAD_PREFIX`）。  pyfltr: allow-comment
    """
    cpu, before = _cpu(), _thread_transfer()
    try:
        return function(*arguments)
    finally:
        end, after = _cpu(), _thread_transfer()
        if cpu is not None and end is not None and end >= cpu:
            delta = (
                None if before is None or after is None else (after[0] - before[0], after[1] - before[1], after[2] - before[2])
            )
            name = getattr(function, "__qualname__", type(function).__qualname__)
            totals.call(kind, f"{function.__module__.removeprefix(_PACKAGE + '.')}:{name}", end - cpu, delta)


def per_call_counter() -> Callable[..., Any] | None:
    """区間の中で作る接続に渡し、その接続ごとのスレッドの呼出しを`counted_call`で数えさせる。  pyfltr: allow-comment"""
    if (totals := CURRENT.get()) is None:
        return None
    return functools.partial(counted_call, totals, PER_CALL_THREAD_PREFIX)


def origin(name: str) -> None:
    if (totals := CURRENT.get()) is not None:
        totals.origin(name)


CURRENT: contextvars.ContextVar[Totals | None] = contextvars.ContextVar("service_load_totals", default=None)


def request(name: Request, targets: int) -> None:
    if (totals := CURRENT.get()) is not None:
        totals.request(name, targets)


@contextlib.contextmanager
def measure(name: Operation) -> Generator[None]:
    """awaitを含まない同期関数だけに付ける。  pyfltr: allow-comment"""
    if (totals := CURRENT.get()) is None:
        yield
    else:
        with totals.measure(name):
            yield


# 区間記録の大きさの上限（`service_load`の16KiB）に9区間が収まるよう、関数別は上位だけを残す。  pyfltr: allow-comment
SITE_LIMIT = 8
SAMPLE_INTERVAL_SECONDS = 1.0
_PACKAGE = "agent_toolkit"
_NUMBERED = re.compile(r"[_-]?\d+$")
PER_CALL_THREAD_PREFIX = "agents-server-peer"


def thread_kind(name: str) -> str:
    """`asyncio_3`や`Thread-2`の番号を除き、同じ種類のスレッドをまとめる。  pyfltr: allow-comment"""
    return "main" if name == "MainThread" else _NUMBERED.sub("", name) or name


def frame_site(frame: FrameType | None) -> str:
    """最も内側の`agent_toolkit`の関数を`<モジュール>:<修飾名>`で返す。無ければ最も内側の関数を返す。  pyfltr: allow-comment"""
    innermost = frame
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        if module == _PACKAGE or module.startswith(_PACKAGE + "."):
            return f"{module.removeprefix(_PACKAGE + '.')}:{frame.f_code.co_qualname}"
        frame = frame.f_back
    if innermost is None:
        return "unknown"
    return f"{innermost.f_globals.get('__name__', '?')}:{innermost.f_code.co_qualname}"


class ThreadSampler:
    """各スレッドのCPU時間の増分を、その時点のスタックの関数へ割り当てる。

    増分は前回の標本からの1秒間に使った分で、標本の時点の関数へまとめて寄せる統計的な推定である。
    `pthread_getcpuclockid`の無い環境（Windows）では何もしない。  pyfltr: allow-comment
    """

    def __init__(self, totals: Totals, interval: float = SAMPLE_INTERVAL_SECONDS) -> None:
        self._totals = totals
        self._interval = interval
        self._previous: dict[int, int] = {}
        self._previous_read: dict[int, tuple[int, int]] = {}
        self._children = child_io.ChildSampler() if sys.platform == "linux" else None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def sample_once(self) -> None:
        threads = {thread.ident: thread for thread in threading.enumerate()}
        own = threading.get_ident()
        current: dict[int, int] = {}
        current_read: dict[int, tuple[int, int]] = {}
        for ident, frame in sys._current_frames().items():  # pylint: disable=protected-access
            thread = threads.get(ident)
            name = thread.name if thread is not None else "unknown"
            if ident == own or name.startswith(PER_CALL_THREAD_PREFIX):
                continue
            try:
                cpu = time.clock_gettime_ns(time.pthread_getcpuclockid(ident))
            except OSError:
                continue
            current[ident] = cpu
            before = self._previous.get(ident)
            native_id = thread.native_id if thread is not None else None
            if before is None:
                if (io_now := _task_read(native_id)) is not None:
                    current_read[ident] = io_now
                continue
            if cpu <= before:
                if (prev_io := self._previous_read.get(ident)) is not None:
                    current_read[ident] = prev_io
                continue
            delta_read: tuple[int, int] | None = None
            if (io_now := _task_read(native_id)) is not None:
                current_read[ident] = io_now
                if (prev_io := self._previous_read.get(ident)) is not None:
                    delta_read = max(0, io_now[0] - prev_io[0]), max(0, io_now[1] - prev_io[1])
            self._totals.sample(thread_kind(name), frame_site(frame), cpu - before, delta_read)
        self._previous = current
        self._previous_read = current_read

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            self.sample_once()
            if self._children is not None:
                for ended in self._children.poll():
                    self._totals.ended_child(*ended)

    def __enter__(self) -> ThreadSampler:
        if hasattr(time, "pthread_getcpuclockid"):
            self._thread = threading.Thread(target=self._run, name="atk-load-sampler", daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
