from __future__ import annotations

import contextlib
import contextvars
import re
import sys
import threading
import time
from collections.abc import Generator
from types import FrameType
from typing import Literal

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
        ranked = sorted(values.site_cpu_ns.items(), key=lambda item: item[1], reverse=True)
        if len(ranked) > SITE_LIMIT:
            values.site_cpu_ns = dict(ranked[: SITE_LIMIT - 1]) | {"other": sum(value for _, value in ranked[SITE_LIMIT - 1 :])}
        return values

    def sample(self, kind: str, site: str, cpu_ns: int) -> None:
        with self._lock:
            values = self._values
            values.thread_cpu_ns[kind] = values.thread_cpu_ns.get(kind, 0) + cpu_ns
            values.site_cpu_ns[site] = values.site_cpu_ns.get(site, 0) + cpu_ns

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
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def sample_once(self) -> None:
        names = {thread.ident: thread.name for thread in threading.enumerate()}
        own = threading.get_ident()
        current: dict[int, int] = {}
        for ident, frame in sys._current_frames().items():  # pylint: disable=protected-access
            if ident == own:
                continue
            try:
                cpu = time.clock_gettime_ns(time.pthread_getcpuclockid(ident))
            except OSError:
                continue
            current[ident] = cpu
            before = self._previous.get(ident)
            if before is None or cpu <= before:
                continue
            self._totals.sample(thread_kind(names.get(ident, "unknown")), frame_site(frame), cpu - before)
        self._previous = current

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            self.sample_once()

    def __enter__(self) -> ThreadSampler:
        if hasattr(time, "pthread_getcpuclockid"):
            self._thread = threading.Thread(target=self._run, name="atk-load-sampler", daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
