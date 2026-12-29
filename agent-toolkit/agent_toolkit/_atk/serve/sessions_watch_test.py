import asyncio
import json
import pathlib
import queue as queues
import threading

import pytest
import quart

from agent_toolkit._atk.serve import (
    plans,
    retained,
    runtime,
    session_watch,
    sessions,
    sessions_events,
    sessions_local,
    state,
    wi_operations,
)
from agent_toolkit._testing.serve_sessions_support import _context, _load_remote_helper, _write


@pytest.mark.asyncio
@pytest.mark.parametrize("stopping", [False, True])
async def test_background_rescan_delivery_and_stop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stopping: bool
) -> None:
    context = _context(tmp_path)
    loop = asyncio.get_running_loop()
    app = quart.Quart(__name__)
    current = runtime.ServeRuntime(wi_operations.Operations(tmp_path), runtime.BoundedWorkers(1), state.ServeState(tmp_path))
    runtime.register_lifecycle(app, current, plans.create_context(root=tmp_path / "plans", hostname="local"), context)
    await app.startup()
    context.state.watch_loop = loop
    entered = asyncio.Event()
    release = threading.Event()
    calls: list[bool] = []

    def scan(*_args: object) -> list:
        calls.append(True)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait()
        return []

    monkeypatch.setattr(sessions_local, "_scan_local_sessions", scan)
    queue = await sessions.subscribe(context.state)
    tracker = session_watch.RecordChangeTracker([], lambda *_args: None)
    sessions_local._start_background_rescan(context, tracker, changed=True)
    await entered.wait()
    thread = context.state.local_rescan_thread
    assert thread is not None
    task = None
    try:
        if stopping:
            task = asyncio.create_task(app.shutdown())
            while not context.state.local_rescan_stopping:
                await asyncio.sleep(0)
            sessions_local._start_background_rescan(context, tracker, changed=True)
            assert not task.done()
        release.set()
        if task is not None:
            await task
            assert queue.empty()
        else:
            assert json.loads(await queue.get()) == {"type": "refresh"}
            await app.shutdown()
    finally:
        release.set()
        await sessions.stop_local_watch_async(context)
    assert not thread.is_alive()
    assert context.state.local_rescan_thread is None
    assert calls == [True]


def test_closed_loop_does_not_create_delivery(tmp_path: pathlib.Path) -> None:
    context = _context(tmp_path)
    loop = asyncio.new_event_loop()
    loop.close()

    def unexpected():
        pytest.fail("予約拒否後にcoroutineを生成した")

    sessions_events.schedule_delivery(context.state, loop, unexpected)


@pytest.mark.asyncio
async def test_refresh_notification_is_delivered_to_subscribers(tmp_path: pathlib.Path) -> None:
    context = _context(tmp_path)
    queue = await sessions.subscribe(context.state)
    try:
        await sessions.deliver_refresh(context.state)
        assert json.loads(await queue.get()) == {"type": "refresh"}

        await sessions.deliver_refresh(context.state)
        await sessions.deliver_refresh(context.state)
        assert json.loads(await queue.get()) == {"type": "refresh"}
        assert queue.empty()
    finally:
        await sessions.unsubscribe(context.state, queue)
    assert context.state.subscribers == set()


@pytest.mark.asyncio
async def test_list_requested_after_a_refresh_does_not_share_an_older_read(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    collected: list[asyncio.Future[tuple[list[sessions.SessionSummary], list[dict[str, str]]]]] = []
    started: asyncio.Queue[None] = asyncio.Queue()

    async def collect(_context: object) -> tuple[list[sessions.SessionSummary], list[dict[str, str]]]:
        reading = asyncio.get_running_loop().create_future()
        collected.append(reading)
        started.put_nowait(None)
        return await reading

    monkeypatch.setattr(sessions, "_collect_sessions", collect)
    older = [asyncio.create_task(sessions.list_sessions(context)) for _ in range(2)]
    await started.get()
    assert len(collected) == 1
    await sessions.deliver_refresh(context.state)
    newer = asyncio.create_task(sessions.list_sessions(context))
    await started.get()
    assert len(collected) == 2
    collected[1].set_result(([], [{"host": context.hostname}]))
    assert (await newer)[1] == [{"host": context.hostname}]
    collected[0].set_result(([], []))
    assert [warnings for _entries, warnings in await asyncio.gather(*older)] == [[], []]


@pytest.mark.asyncio
async def test_burst_of_session_notices_keeps_other_screens_notices(tmp_path: pathlib.Path) -> None:
    context = _context(tmp_path)
    app = quart.Quart(__name__)
    app.config["SESSIONS_CONTEXT"] = context
    queue = await sessions.subscribe(context.state)
    await retained.for_app(app).publish("settings", "remote-host")
    for index in range(40):
        await sessions_events.deliver_record(context.state, "remote-host", "claude", f"/r/{index}.jsonl")
    received = [json.loads(queue.get_nowait()) for _ in range(queue.qsize())]
    assert {"type": "observation", "kind": "settings", "host": "remote-host"} in received
    assert {"type": "refresh"} in received
    assert len(received) < 20


@pytest.mark.real_observer
@pytest.mark.asyncio
async def test_local_watch_notifies_new_records_and_appends(tmp_path: pathlib.Path) -> None:

    (tmp_path / "state").mkdir()
    context = _context(tmp_path, state_dir=tmp_path / "state")
    root = tmp_path / "claude" / "projects"
    root.mkdir(parents=True)
    await sessions.start_local_watch_async(context)
    queue = await sessions.subscribe(context.state)
    try:
        path = _write(tmp_path / "claude" / "projects" / "repo" / "new.jsonl", [{"type": "user", "message": {"content": "a"}}])
        assert json.loads(await queue.get()) == {"type": "refresh"}
        await asyncio.to_thread(sessions.list_local_sessions, context)
        while not queue.empty():
            queue.get_nowait()

        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "assistant", "message": {"content": "b"}}) + "\n")

        message = json.loads(await queue.get())
        assert message == {"type": "record", "host": "local-host", "engine": "claude", "path": str(path)}

        root.rename(root.with_name("old"))
        assert json.loads(await queue.get()) == {"type": "refresh"}
        replacement = tmp_path / "incoming"
        (replacement / "repo").mkdir(parents=True)
        replacement.rename(root)
        assert json.loads(await queue.get()) == {"type": "refresh"}
        new = _write(root / "repo" / "next.jsonl", [{"type": "user", "message": {"content": "c"}}])
        assert json.loads(await queue.get()) == {"type": "refresh"}
        record = {**message, "path": str(new)}
        assert json.loads(await queue.get()) == record
        with new.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "assistant", "message": {"content": "d"}}) + "\n")
        assert json.loads(await queue.get()) == record
    finally:
        await sessions.unsubscribe(context.state, queue)
        await sessions.stop_local_watch_async(context)
    assert context.state.record_watch is None


@pytest.mark.real_observer
def test_remote_watch_follows_replaced_archive(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _load_remote_helper()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    archive = tmp_path / "codex" / "archived_sessions"
    archive.mkdir(parents=True)
    replacement = tmp_path / "incoming"
    name = "rollout-00000000-0000-4000-8000-000000000001.jsonl"
    _write(replacement / name, [{"type": "response_item", "payload": {"role": "user", "content": []}}])
    events: queues.Queue[dict] = queues.Queue()
    monkeypatch.setattr(helper, "_emit", events.put)
    watch, tracker = helper._start_watch()
    assert watch is not None
    try:
        archive.rmdir()
        assert events.get() == {"type": "refresh"}
        replacement.rename(archive)
        assert events.get() == {"type": "refresh"}
        path = archive / name
        assert [entry["path"] for entry in helper._list_payload(tracker)["entries"]] == [str(path)]
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "response_item", "payload": {"role": "assistant", "content": []}}) + "\n")
        assert events.get() == {"type": "record", "engine": "codex", "path": str(path)}
    finally:
        watch.stop()
