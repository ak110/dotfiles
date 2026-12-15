import asyncio
import pathlib
import threading
import time
import typing

import pytest
import watchdog.events

from agent_toolkit._atk.serve import state
from agent_toolkit._testing.serve_support import _FakeTimer


@pytest.mark.asyncio
async def test_state_publishes_once_after_last_change(
    tmp_path: pathlib.Path,
) -> None:
    clock = [1_000.0]
    timers: list[_FakeTimer] = []

    def _make_timer(
        interval: float,
        function: typing.Callable[..., None],
        args: tuple[typing.Any, ...] = (),
    ) -> _FakeTimer:
        timer = _FakeTimer(interval, function, args)
        timers.append(timer)
        return timer

    current = state.ServeState(
        tmp_path,
        debounce_seconds=0.03,
        monotonic=lambda: clock[0],
        timer_factory=_make_timer,
    )
    current._loop = asyncio.get_running_loop()
    events = current.events(heartbeat=0)
    assert (await anext(events)).startswith("event: subscribed")
    event = watchdog.events.FileModifiedEvent(str(tmp_path / "entry.md"))

    current.on_modified(event)
    clock[0] += 0.01
    current.on_modified(event)
    clock[0] += 0.01
    current.on_modified(event)

    for timer in timers[:-1]:
        timer.function(*timer.args)
    await asyncio.sleep(0)
    assert (await anext(events)).startswith("event: heartbeat")
    timers[-1].function(*timers[-1].args)
    await asyncio.sleep(0)
    assert (await anext(events)).startswith("event: changed")
    assert (await anext(events)).startswith("event: heartbeat")
    await events.aclose()
    current.stop()


@pytest.mark.asyncio
async def test_state_discards_pending_notification_when_stopped(
    tmp_path: pathlib.Path,
) -> None:
    clock = [1_000.0]
    timers: list[_FakeTimer] = []

    def make_timer(interval, function, args=()):
        timer = _FakeTimer(interval, function, args)
        timers.append(timer)
        return timer

    current = state.ServeState(tmp_path, debounce_seconds=0.02, monotonic=lambda: clock[0], timer_factory=make_timer)
    current._loop = asyncio.get_running_loop()
    events = current.events(heartbeat=0)
    assert (await anext(events)).startswith("event: subscribed")

    current.on_modified(watchdog.events.FileModifiedEvent(str(tmp_path / "entry.md")))
    published: list[str] = []
    current.publish_listener = published.append
    current.stop()
    clock[0] += 0.04
    timers[0].function(*timers[0].args)
    await asyncio.sleep(0)

    assert not published
    assert (await anext(events)).startswith("event: heartbeat")
    await events.aclose()


@pytest.mark.asyncio
async def test_state_does_not_publish_when_stopped_after_timer_fired(tmp_path: pathlib.Path) -> None:
    timers: list[_FakeTimer] = []

    def make_timer(interval, function, args=()):
        timer = _FakeTimer(interval, function, args)
        timers.append(timer)
        return timer

    current = state.ServeState(tmp_path, debounce_seconds=0.02, timer_factory=make_timer)
    current._loop = asyncio.get_running_loop()
    published: list[str] = []
    current.publish_listener = published.append
    current.on_modified(watchdog.events.FileModifiedEvent(str(tmp_path / "entry.md")))
    timers[0].function(*timers[0].args)
    current.stop()
    await asyncio.sleep(0)

    assert not published


def test_stop_cancels_pending_notification_timer(tmp_path: pathlib.Path) -> None:
    pending: list[threading.Timer] = []

    def make_timer(interval, function, args=()):
        timer = threading.Timer(interval, function, args)
        pending.append(timer)
        return timer

    # pyfltr: allow-comment 同じworkerの先行試験が残したTimerを数えないよう、この状態が作ったTimerだけを見る。
    current = state.ServeState(tmp_path, debounce_seconds=3.0, timer_factory=make_timer)
    current.on_modified(watchdog.events.FileModifiedEvent(str(tmp_path / "entry.md")))
    assert pending
    assert all(timer.is_alive() for timer in pending)

    started = time.monotonic()
    current.stop()

    assert time.monotonic() - started < 1.5
    assert not any(t.is_alive() for t in pending)
