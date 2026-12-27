import asyncio
import collections.abc
import contextlib

import pytest

from agent_toolkit._atk.serve import runtime, updates
from agent_toolkit._atk.serve.notice_queue import NoticeQueue


class _Source:
    def __init__(self, name: str) -> None:
        self.name = name
        self.queues: list[NoticeQueue] = []
        self.registering = asyncio.Event()
        self.registration = asyncio.Event()
        self.registration.set()
        self.broken = False

    async def subscribe(self) -> NoticeQueue:
        self.registering.set()
        await self.registration.wait()
        if self.broken:
            raise OSError("登録できない")
        queue = NoticeQueue()
        self.queues.append(queue)
        return queue

    async def unsubscribe(self, queue: NoticeQueue) -> None:
        self.queues.remove(queue)

    def kind(self) -> updates.Kind:
        return updates.Kind(self.name, self.subscribe, self.unsubscribe)


def _stream(*sources: _Source, shutdown: asyncio.Event | None = None) -> collections.abc.AsyncGenerator[str]:
    return updates.stream([source.kind() for source in sources], shutdown or asyncio.Event())


async def _names(events: collections.abc.AsyncGenerator[str], count: int) -> list[str]:
    return [(await anext(events)).splitlines()[0].removeprefix("event: ") for _ in range(count)]


@pytest.mark.asyncio
async def test_same_notice_of_two_kinds_is_delivered_for_both() -> None:
    plans, sessions = _Source("plans"), _Source("sessions")
    async with contextlib.aclosing(_stream(plans, sessions)) as events:
        assert set(await _names(events, 2)) == {"plans.subscribed", "sessions.subscribed"}
        for source in (plans, sessions):
            source.queues[0].notify("refresh", '{"type": "refresh"}')
        assert set(await _names(events, 2)) == {"plans.message", "sessions.message"}


@pytest.mark.asyncio
async def test_a_failing_kind_retries_while_others_are_delivered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "SUBSCRIBE_RETRY_SEC", 0.001)
    plans, sessions = _Source("plans"), _Source("sessions")
    sessions.broken = True
    async with contextlib.aclosing(_stream(plans, sessions)) as events:
        seen: set[str] = set()
        while seen < {"plans.subscribed", "sessions.failed"}:
            seen |= set(await _names(events, 1))
        plans.queues[0].notify("refresh", "{}")
        while "plans.message" not in seen:
            seen |= set(await _names(events, 1))
        assert "sessions.subscribed" not in seen
        sessions.broken = False
        while "sessions.subscribed" not in seen:
            seen |= set(await _names(events, 1))
        sessions.queues[0].notify("refresh", "{}")
        assert await _names(events, 1) == ["sessions.message"]


@pytest.mark.asyncio
async def test_slow_registration_does_not_delay_other_kinds() -> None:
    wi, sessions = _Source("wi"), _Source("sessions")
    sessions.registration.clear()
    async with contextlib.aclosing(_stream(wi, sessions)) as events:
        assert await _names(events, 1) == ["wi.subscribed"]
        await sessions.registering.wait()
        wi.queues[0].notify("refresh", "{}")
        assert await _names(events, 1) == ["wi.message"]
        sessions.registration.set()
        assert await _names(events, 1) == ["sessions.subscribed"]


@pytest.mark.asyncio
async def test_disconnection_during_registration_releases_every_kind() -> None:
    class _Unreleasable(_Source):
        async def unsubscribe(self, queue: NoticeQueue) -> None:
            await super().unsubscribe(queue)
            raise OSError("解除に失敗")

    first, second, waiting = _Unreleasable("wi"), _Source("plans"), _Source("sessions")
    waiting.registration.clear()
    events = _stream(first, second, waiting)
    assert set(await _names(events, 2)) == {"wi.subscribed", "plans.subscribed"}
    await waiting.registering.wait()
    receiving = asyncio.create_task(anext(events))
    await asyncio.sleep(0)
    receiving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await receiving
    waiting.registration.set()
    await asyncio.sleep(0)
    assert [source.queues for source in (first, second, waiting)] == [[], [], []]


@pytest.mark.asyncio
async def test_shutdown_ends_the_stream_while_a_kind_is_registering() -> None:
    waiting, shutdown = _Source("sessions"), asyncio.Event()
    waiting.registration.clear()
    events = _stream(waiting, shutdown=shutdown)
    receiving = asyncio.create_task(anext(events))
    await waiting.registering.wait()
    shutdown.set()
    with pytest.raises(StopAsyncIteration):
        await receiving


@pytest.mark.asyncio
async def test_heartbeat_continues_while_notices_keep_coming(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "SSE_HEARTBEAT_SEC", 0.001)
    source = _Source("sessions")
    async with contextlib.aclosing(_stream(source)) as events:
        assert await _names(events, 1) == ["sessions.subscribed"]
        names: list[str] = []
        while names.count("heartbeat") < 3:
            source.queues[0].notify("refresh", "{}")
            names += await _names(events, 1)
        assert "sessions.message" in names
