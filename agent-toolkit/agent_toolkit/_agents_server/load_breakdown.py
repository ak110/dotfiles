from __future__ import annotations

import contextlib
import contextvars
import threading
import time
from collections.abc import Generator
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
            return values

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
