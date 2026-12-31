import errno
import os
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from agent_toolkit._common import plugin_environment as subject

pytestmark = pytest.mark.windows


def _hold_posix_prepare_lock(path: str, entered: Any, release: Any) -> None:
    import fcntl  # noqa: PLC0415

    with Path(path).open("a+b") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        entered.set()
        assert release.wait()


def test_prepare_lock_reports_timeout_for_windows_lock_contention(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_error = OSError(errno.EDEADLK, "Resource deadlock avoided")
    fake_msvcrt = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=lambda *_args: (_ for _ in ()).throw(lock_error))
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    host_os_name = os.name
    monkeypatch.setattr(subject, "os", types.SimpleNamespace(name="nt"))
    assert os.name == host_os_name
    monkeypatch.setattr(subject, "_PREPARE_LOCK_TIMEOUT", 0.0, raising=False)
    with pytest.raises(TimeoutError, match="準備のロック"), subject.prepare_lock(tmp_path / "environment"):
        pytest.fail("競合時にロックを取得してはならない")


@pytest.mark.skipif(os.name == "nt", reason="POSIXのflockを別プロセスから検証する")
def test_prepare_lock_reacquires_after_posix_holder_exits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import multiprocessing  # noqa: PLC0415
    import threading  # noqa: PLC0415

    environment = tmp_path / "environment"
    lock = environment.with_name(environment.name + ".prepare-lock")
    context = multiprocessing.get_context("spawn")
    entered = context.Event()
    release = context.Event()
    holder = context.Process(target=_hold_posix_prepare_lock, args=(str(lock), entered, release))
    holder.start()
    waiting = threading.Event()
    acquired = threading.Event()
    failures: list[BaseException] = []

    def reacquire() -> None:
        try:
            with subject.prepare_lock(environment):
                acquired.set()
        except BaseException as error:  # pragma: no cover - 失敗時の検査用
            failures.append(error)

    original_sleep = subject.time.sleep

    def observe_wait(interval: float) -> None:
        waiting.set()
        original_sleep(interval)

    try:
        assert entered.wait()
        monkeypatch.setattr(subject.time, "sleep", observe_wait)
        contender = threading.Thread(target=reacquire)
        contender.start()
        assert waiting.wait()
        assert holder.is_alive()
        release.set()
        holder.join()
        assert holder.exitcode == 0
        contender.join()
        assert not contender.is_alive()
    finally:
        release.set()
        holder.join()
        if holder.is_alive():
            holder.terminate()
            holder.join()
    assert not failures
    assert acquired.is_set()


def test_prepare_lock_reacquires_after_windows_contention_is_released(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    logical_time = [0.0]
    attempts = [OSError(errno.EDEADLK, "Resource deadlock avoided"), OSError(errno.EACCES, "Access is denied"), None]

    def locking(*_args: object) -> None:
        error = attempts.pop(0)
        if error is not None:
            raise error

    def sleep(interval: float) -> None:
        assert interval == subject._PREPARE_LOCK_INTERVAL
        logical_time[0] += 10.1

    fake_msvcrt = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=locking)
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    host_os_name = os.name
    monkeypatch.setattr(subject, "os", types.SimpleNamespace(name="nt"))
    assert os.name == host_os_name
    monkeypatch.setattr(subject.time, "monotonic", lambda: logical_time[0])
    monkeypatch.setattr(subject.time, "sleep", sleep)
    lock = tmp_path / "environment.prepare-lock"
    with lock.open("a+b") as stream:
        subject._lock_file(stream, lock)
    assert logical_time[0] > 10
    assert not attempts


@pytest.mark.parametrize(
    "windows",
    [
        pytest.param(False, marks=pytest.mark.skipif(os.name == "nt", reason="POSIXのfcntlを実行する試験である")),
        pytest.param(True),
    ],
)
def test_prepare_lock_propagates_noncontention_error_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    error = OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(subject.time, "sleep", lambda _interval: pytest.fail("非競合例外では待機しない"))
    lock = tmp_path / "environment.prepare-lock"
    if windows:
        fake_msvcrt = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=lambda *_args: (_ for _ in ()).throw(error))
        monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
        host_os_name = os.name
        monkeypatch.setattr(subject, "os", types.SimpleNamespace(name="nt"))
        assert os.name == host_os_name
    else:
        import fcntl  # noqa: PLC0415

        monkeypatch.setattr(fcntl, "flock", lambda *_args: (_ for _ in ()).throw(error))
    with lock.open("a+b") as stream, pytest.raises(OSError) as caught:
        subject._lock_file(stream, lock)
    assert caught.value is error
