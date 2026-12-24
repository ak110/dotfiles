"""pytest-timeoutのsignal方式は、割り込んだ場所で例外を投げる。
準備・本体・後始末の間はpytestが例外を試験の失敗へ変えるが、その外（結果の作成と送信、開始と終了の通知）で投げると、
pytestの内部の失敗になり、xdistは残りの試験を実行せずに終わる。 pyfltr: allow-comment(外部制約)
"""

import atexit
import contextlib
import dataclasses
import functools
import os
import signal
import sys
import threading
from collections.abc import Callable, Generator
from types import FrameType
from typing import Any, Literal

import pytest


@dataclasses.dataclass
class _State:
    in_phase: bool = False
    pending: Callable[[], Any] | None = None


_state = _State()
_SETTINGS = pytest.StashKey[Any]()
_STOPPED = pytest.StashKey[bool]()


def remember(item: pytest.Item, settings: Any) -> None:
    item.stash[_SETTINGS] = settings


def stopped_by_failure(item: pytest.Item) -> None:
    item.stash[_STOPPED] = True


def restart_after_failure(item: pytest.Item) -> None:
    settings = item.stash.get(_SETTINGS, None)
    if item.stash.get(_STOPPED, False) and settings is not None and not settings.func_only:
        item.ihook.pytest_timeout_set_timer(item=item, settings=settings)


def defer_outside_phases(timeout: float) -> None:
    handler = signal.getsignal(signal.SIGALRM)
    if not callable(handler):
        return
    original: Callable[[int, FrameType | None], Any] = handler

    def deferring(signum: int, frame: FrameType | None) -> Any:
        if _state.in_phase:
            signal.setitimer(signal.ITIMER_REAL, timeout)
            return original(signum, frame)
        _state.pending = functools.partial(original, signum, None)
        return None

    signal.signal(signal.SIGALRM, deferring)


def deliver() -> None:
    pending, _state.pending = _state.pending, None
    if pending is not None:
        pending()


@contextlib.contextmanager
def phase(when: Literal["setup", "call", "teardown"]) -> Generator[None]:
    _state.in_phase = True
    try:
        yield
    finally:
        _state.in_phase = False
        if when == "teardown":
            deliver()


def in_phase() -> bool:
    return _state.in_phase


def leave_waiting_threads(code: int) -> None:
    remaining = [thread.name for thread in threading.enumerate() if not thread.daemon and thread is not threading.main_thread()]
    if code == 0 or not remaining:
        return
    print(f"残ったスレッドを待たずに終了する: {', '.join(remaining)}", file=sys.stderr)
    atexit._run_exitfuncs()  # noqa: SLF001
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


def report_pending(item: pytest.Item) -> pytest.TestReport | None:
    call = pytest.CallInfo.from_call(deliver, "teardown")
    if call.excinfo is None:
        return None
    report = pytest.TestReport.from_item_and_call(item, call)
    item.ihook.pytest_runtest_logreport(report=report)
    return report
