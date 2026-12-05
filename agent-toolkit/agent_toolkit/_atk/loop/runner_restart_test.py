"""配布物の世代の変化で起動し直すまでの順序を、実物の`_Runner`・`jobs.Jobs`・子プロセスで確かめる。  pyfltr: allow-comment

世代の変化を見つけたら作用の列以外の受付を閉じ、受け付けた仕事が終わった区切りで起動し直す。
待つ間に中断が成立するか停止の信号を受けたら、起動し直さずに止まる。
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import threading
import time
import typing

import psutil
import pytest

from agent_toolkit._atk.loop import children, effects, runner
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store


def _prepare(directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch, **fields: typing.Any) -> list[str]:
    """外部の観測と通知を偽り、子の起動をsleepに差し替える。送った通知の題を返す。  pyfltr: allow-comment"""
    later = time.time() + 3600
    before = m.LoopState(scheduler_id="x", last_report_at=time.time(), capacity=m.Capacity(evaluated_at=later), **fields)
    directory.mkdir(parents=True)
    (directory / "base.json").write_text(json.dumps({"state": before.model_dump(mode="json"), "keys": {}}), encoding="utf-8")
    monkeypatch.setattr(children, "agents_server", lambda: type("Journal", (), {"journal": staticmethod(lambda _s: [])})())
    monkeypatch.setattr(runner, "CYCLE_SECONDS", 0.5)
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.05)
    marker = f"loop-restart-{os.getpid()}-{time.monotonic_ns()}"
    monkeypatch.setattr(children, "argv", lambda _args: [sys.executable, "-c", "import time; time.sleep(60)", marker])

    def slow(value: typing.Any) -> typing.Callable[..., typing.Any]:
        def call(*_args: typing.Any, **_kwargs: typing.Any) -> typing.Any:
            time.sleep(0.2)
            return value

        return call

    monkeypatch.setattr(runner.observe, "service_versions", slow(()))
    monkeypatch.setattr(runner.observe, "observe", slow(None))
    monkeypatch.setattr(runner.sessions, "status", slow("running"))
    monkeypatch.setattr(runner.lane_rules, "lane_op", lambda _lane: None)
    titles: list[str] = []
    monkeypatch.setattr(effects, "_notify", lambda effect, _store: titles.append(effect.title) or (True, "送った"))
    return titles


def _children(marker_part: str) -> list[psutil.Process]:
    return [child for child in psutil.Process().children(recursive=True) if marker_part in " ".join(child.cmdline())]


def _exited(process: psutil.Process) -> bool:
    try:
        return process.status() == psutil.STATUS_ZOMBIE and process.num_threads() <= 1
    except psutil.NoSuchProcess:
        return True


def _hold(scheduler: runner._Runner) -> None:  # pylint: disable=protected-access
    """返らないレーンの操作（atkの子）を仕事として受け付ける。世代の確認より前に予約しておく。  pyfltr: allow-comment"""
    assert scheduler.jobs.submit("lane:held", lambda: children.atk(["x"], session_id=None, timeout=120), lambda _r: None)


def _until(condition: typing.Callable[[], bool], seconds: float = 20) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


@pytest.mark.timeout(60)
def test_a_generation_change_restarts_within_cycles_while_a_lane_turn_wait_and_periodic_jobs_continue(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """担当のturn終了待ちと周期ごとの観測・照会が続いても、世代が変われば数周期で起動し直す。  pyfltr: allow-comment

    turn終了待ちは`atk agents wait`の子である。
    euryaleの試走で、観測と担当の照会の仕事が世代の確認と同じ周期に毎回受け付けられ、起動し直しが起きなかった。
    """
    now = time.time()
    lane = m.Lane(
        lane_id="lane-01",
        uid="lane-01-1",
        repo=str(tmp_path),
        wis=("w1",),
        phase=m.LanePhase.IMPLEMENTING,
        phase_since=now,
        created_at=now,
        session_id="worker",
        leased=True,
    )
    _prepare(tmp_path / "store", monkeypatch, lanes={"lane-01": lane})
    monkeypatch.setattr(runner.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(runner, "generation", lambda _root: "old")
    scheduler = runner._Runner(tmp_path / "store")  # pylint: disable=protected-access
    monkeypatch.setattr(runner, "generation", lambda _root: "next")
    waits: list[psutil.Process] = []

    def give_up() -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not scheduler.stop.is_set():
            waits.extend([] if waits else _children("loop-restart-"))
            time.sleep(0.05)
        scheduler._signal()  # pylint: disable=protected-access

    helper = threading.Thread(target=give_up, daemon=True)
    helper.start()
    started = time.monotonic()
    assert scheduler.loop() == 0
    elapsed = time.monotonic() - started
    scheduler.stop.set()
    helper.join(10)
    assert waits, "担当のturn終了待ちの子が起動しなかった"
    assert scheduler.restart_to == "next", f"{elapsed:.1f}秒で起動し直さなかった"
    assert elapsed < 10 * runner.CYCLE_SECONDS
    assert all(_exited(process) for process in waits)


@pytest.mark.timeout(60)
def test_an_abort_completed_while_waiting_to_restart_stops_after_the_stop_report_and_notify(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """起動し直しを待つ間に中断が成立したら、停止の報告と通知を終えて止まり、起動し直さない。  pyfltr: allow-comment"""
    titles = _prepare(tmp_path / "store", monkeypatch)
    monkeypatch.setattr(runner.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(runner, "generation", lambda _root: "old")
    scheduler = runner._Runner(tmp_path / "store")  # pylint: disable=protected-access
    _hold(scheduler)
    monkeypatch.setattr(runner, "generation", lambda _root: "next")

    def abort_when_waiting() -> None:
        if _until(lambda: scheduler.pending_generation is not None):
            loop_store.submit_request(scheduler.directory, m.InboxRequest(request_id="a1", at=time.time(), kind="abort"))
            _until(lambda: scheduler.stop.is_set())
        scheduler._signal()  # pylint: disable=protected-access

    helper = threading.Thread(target=abort_when_waiting, daemon=True)
    helper.start()
    held = []
    assert _until(lambda: bool(held.extend(_children("loop-restart-")) or held), 10)
    assert scheduler.loop() == 0
    scheduler.stop.set()
    helper.join(10)
    after = loop_store.Store(scheduler.directory).state
    assert scheduler.pending_generation == "next" and scheduler.restart_to is None
    assert after.mode == "stopped" and not after.outbox and not after.inflight
    assert any(scheduler.store.reports.glob("*-stopped.json"))
    assert titles == ["process-loopが停止した"]
    assert all(_exited(process) for process in held)


@pytest.mark.timeout(60)
def test_a_stop_signal_while_waiting_to_restart_ends_the_process_without_exec(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """世代の変化を見つけて仕事の終わりを待つ間に停止の信号を受けたら、`run`は起動し直さずに終わる。  pyfltr: allow-comment"""
    directory = tmp_path / "state"
    _prepare(directory, monkeypatch)
    monkeypatch.setattr(runner.loop_store, "root", lambda: directory)
    monkeypatch.setattr(runner.legacy, "running", lambda: ([], []))
    executed: list[list[str]] = []
    monkeypatch.setattr(runner.os, "execv", lambda path, argv: executed.append([path, *argv]))
    handlers: dict[int, typing.Callable[..., None]] = {}
    monkeypatch.setattr(runner.signal, "signal", lambda number, handler: handlers.setdefault(number, handler))
    generations = ["old"]
    monkeypatch.setattr(runner, "generation", lambda _root: generations[-1])
    created: list[runner._Runner] = []  # pylint: disable=protected-access
    original = runner._Runner  # pylint: disable=protected-access

    class Recorded(original):  # type: ignore[misc,valid-type]
        def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
            super().__init__(*args, **kwargs)
            _hold(self)
            created.append(self)

    monkeypatch.setattr(runner, "_Runner", Recorded)

    def terminate_when_waiting() -> None:
        if _until(lambda: bool(created)):
            generations.append("next")
            _until(lambda: created[0].pending_generation is not None)
        _until(lambda: runner.signal.SIGTERM in handlers, 5)
        handlers[runner.signal.SIGTERM](runner.signal.SIGTERM, None)

    helper = threading.Thread(target=terminate_when_waiting, daemon=True)
    helper.start()
    assert runner.run() == 0
    helper.join(10)
    assert created[0].pending_generation == "next" and created[0].restart_to is None
    assert executed == []
    assert runner.RESTARTED_ENV not in os.environ
