"""時間切れの例外を、pytestが試験の失敗として受け取れる区間へ届ける。

pytest-timeoutのsignal方式は、割り込んだ場所で例外を投げる。準備・本体・後始末の間はpytestが例外を試験の失敗へ変えるが、
その外（結果の作成と送信、開始と終了の通知）で投げると、pytestの内部の失敗になり、xdistは残りの試験を実行せずに終わる。
このため、外で迎えた時間切れは保留し、次の区間か、試験の終わりに投げる。pyfltr: allow-comment
"""

import contextlib
import dataclasses
import functools
import signal
from collections.abc import Callable, Generator
from types import FrameType
from typing import Any, Literal

import pytest


@dataclasses.dataclass
class _State:
    in_phase: bool = False
    pending: Callable[[], Any] | None = None


_state = _State()


def defer_outside_phases() -> None:
    handler = signal.getsignal(signal.SIGALRM)
    if not callable(handler):
        return
    original: Callable[[int, FrameType | None], Any] = handler

    def deferring(signum: int, frame: FrameType | None) -> Any:
        if _state.in_phase:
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
    """区間の中だけ時間切れをその場で投げる。後始末では、保留した分をfixtureを片付けた後に投げる。  pyfltr: allow-comment"""
    _state.in_phase = True
    try:
        yield
    finally:
        _state.in_phase = False
        if when == "teardown":
            deliver()


def report_pending(item: pytest.Item) -> pytest.TestReport | None:
    """後始末の結果を送る間などに保留した時間切れを、試験の失敗として1件報告する。  pyfltr: allow-comment"""
    call = pytest.CallInfo.from_call(deliver, "teardown")
    if call.excinfo is None:
        return None
    report = pytest.TestReport.from_item_and_call(item, call)
    item.ihook.pytest_runtest_logreport(report=report)
    return report
