# pylint: disable=protected-access

import asyncio
import concurrent.futures
import pathlib
import threading
import typing
import unittest.mock

import pytest
import watchdog.events

from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import config, state, wi_operations
from agent_toolkit._atk.serve import runtime as serve_runtime
from agent_toolkit._atk.wi import background_sync


@pytest.mark.asyncio
async def test_state_publishes_only_markdown_change_events(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = [
        ("on_opened", watchdog.events.FileOpenedEvent(str(tmp_path / "entry.md")), False),
        ("on_closed_no_write", watchdog.events.FileClosedNoWriteEvent(str(tmp_path / "entry.md")), False),
        ("on_created", watchdog.events.FileCreatedEvent(str(tmp_path / "entry.md")), True),
        ("on_modified", watchdog.events.FileModifiedEvent(str(tmp_path / "entry.md")), True),
        ("on_deleted", watchdog.events.FileDeletedEvent(str(tmp_path / "entry.md")), True),
        ("on_created", watchdog.events.FileCreatedEvent(str(tmp_path / "entry.lock")), False),
        ("on_modified", watchdog.events.FileModifiedEvent(str(tmp_path / "entry.lock")), False),
        ("on_deleted", watchdog.events.FileDeletedEvent(str(tmp_path / "entry.lock")), False),
        (
            "on_moved",
            watchdog.events.FileMovedEvent(
                str(tmp_path / "entry.tmp"),
                str(tmp_path / "entry.md"),
            ),
            True,
        ),
        (
            "on_moved",
            watchdog.events.FileMovedEvent(
                str(tmp_path / "entry.md"),
                str(tmp_path / "entry.tmp"),
            ),
            True,
        ),
        (
            "on_moved",
            watchdog.events.FileMovedEvent(
                str(tmp_path / "entry.lock"),
                str(tmp_path / "entry.lock.bak"),
            ),
            False,
        ),
    ]
    for handler_name, event, expected in events:
        current = state.ServeState(tmp_path, debounce_seconds=0)
        current._loop = asyncio.get_running_loop()
        published = threading.Event()
        monkeypatch.setattr(current, "publish", published.set)
        getattr(current, handler_name)(event)
        await asyncio.sleep(0)
        assert published.is_set() is expected


@pytest.mark.asyncio
async def test_sse_multiple_subscribers_and_cleanup(tmp_path: pathlib.Path) -> None:
    current = state.ServeState(tmp_path)
    first = current.events(heartbeat=1)
    second = current.events(heartbeat=1)

    assert "event: subscribed" in await anext(first)
    assert "event: subscribed" in await anext(second)
    first_next = asyncio.create_task(anext(first))
    second_next = asyncio.create_task(anext(second))
    await asyncio.sleep(0)
    current.publish()
    assert "event: changed" in await first_next
    assert "event: changed" in await second_next
    await first.aclose()
    await second.aclose()


@pytest.mark.asyncio
async def test_background_sync_task_starts_and_stops(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    called = asyncio.Event()
    queued = asyncio.Event()
    waiting_workers: list[asyncio.Task[object]] = []
    loop = asyncio.get_running_loop()
    capture_runtime = unittest.mock.Mock(wraps=serve_runtime.register_lifecycle)
    monkeypatch.setattr(serve_runtime, "register_lifecycle", capture_runtime)

    class _Operations(wi_operations.Operations):
        def background_sync(self, begin: typing.Callable[[], bool]) -> bool | None:
            if not begin():
                return None
            calls.append("sync")
            loop.call_soon_threadsafe(called.set)
            return True

    current_state = state.ServeState(tmp_path)
    app = serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        current_state,
        operations=_Operations(tmp_path),
        worker_limit=1,
        timing_log_path=tmp_path / "timing.jsonl",
    )
    runtime: serve_runtime.ServeRuntime = capture_runtime.call_args.args[1]
    semaphore = runtime.workers._semaphore
    acquire = semaphore.acquire

    async def observe_acquire() -> bool:
        task = asyncio.current_task()
        assert task is not None
        waiting_workers.append(task)
        queued.set()
        return await acquire()

    acquired = False
    try:
        async with app.test_app():  # ty: ignore[invalid-context-manager]
            runtime.sync_requested.set()
            await asyncio.wait_for(called.wait(), timeout=5)
            await asyncio.wait_for(acquire(), timeout=5)
            acquired = True
            monkeypatch.setattr(semaphore, "acquire", observe_acquire)
            runtime.sync_requested.set()
            await asyncio.wait_for(queued.wait(), timeout=5)
            current_state.request_shutdown()
        assert calls == ["sync"]
    finally:
        if acquired:
            semaphore.release()
        await asyncio.gather(*waiting_workers, return_exceptions=True)
    assert calls == ["sync"]


@pytest.mark.asyncio
async def test_shutdown_awaits_running_background_sync(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    allow_finish = threading.Event()
    finished = threading.Event()
    stopping = asyncio.Event()
    background_tasks: list[asyncio.Task[None]] = []
    calls: list[str] = []
    loop = asyncio.get_running_loop()
    capture_runtime = unittest.mock.Mock(wraps=serve_runtime.register_lifecycle)
    monkeypatch.setattr(serve_runtime, "register_lifecycle", capture_runtime)

    class _Operations(wi_operations.Operations):
        def background_sync(self, begin: typing.Callable[[], bool]) -> bool | None:
            if not begin():
                return None
            calls.append("sync")
            loop.call_soon_threadsafe(started.set)
            assert allow_finish.wait(timeout=5)
            finished.set()
            return True

    current_state = state.ServeState(tmp_path)
    published = unittest.mock.Mock(wraps=current_state.publish)
    monkeypatch.setattr(current_state, "publish", published)
    app = serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        current_state,
        operations=_Operations(tmp_path),
        timing_log_path=tmp_path / "timing.jsonl",
    )
    runtime: serve_runtime.ServeRuntime = capture_runtime.call_args.args[1]

    async def exercise_lifecycle() -> None:
        async with app.test_app():  # ty: ignore[invalid-context-manager]
            runtime.sync_requested.set()
            await asyncio.wait_for(started.wait(), timeout=5)
            background = runtime.background_task
            assert background is not None
            background_tasks.append(background)
            cancel = background.cancel

            def observe_cancel(msg: str | None = None) -> bool:
                stopping.set()
                return cancel(msg)

            monkeypatch.setattr(background, "cancel", observe_cancel)
            current_state.request_shutdown()
            runtime.sync_requested.set()

    lifecycle = asyncio.create_task(exercise_lifecycle())
    try:
        await asyncio.wait_for(stopping.wait(), timeout=5)
        (background,) = background_tasks
        await asyncio.sleep(0)
        assert not background.done()
        assert not lifecycle.done()
        assert not finished.is_set()
    finally:
        allow_finish.set()
        await asyncio.wait_for(lifecycle, timeout=5)
    assert finished.is_set()
    assert calls == ["sync"]
    assert unittest.mock.call("sync-ok") not in published.call_args_list


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_task", [False, True], ids=["stop-request", "lifecycle-cancel"])
async def test_shutdown_discards_periodic_sync_waiting_in_executor(
    monkeypatch: pytest.MonkeyPatch, *, cancel_task: bool
) -> None:
    loop = asyncio.get_running_loop()
    occupied = threading.Event()
    submitted = asyncio.Event()
    stop = threading.Event()
    sync = unittest.mock.Mock(return_value=True)

    def operation(begin: typing.Callable[[], bool]) -> bool | None:
        if begin():
            return sync()
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        loop.set_default_executor(executor)
        blocker = loop.run_in_executor(executor, occupied.wait, 10)
        run_in_executor = unittest.mock.Mock(wraps=loop.run_in_executor)

        def observe_submit(*args: typing.Any) -> asyncio.Future[object]:
            future = run_in_executor(*args)
            submitted.set()
            return future

        monkeypatch.setattr(loop, "run_in_executor", observe_submit)
        periodic = asyncio.create_task(serve_runtime.BoundedWorkers(1).run_periodic(operation, stop))
        try:
            await asyncio.wait_for(submitted.wait(), timeout=5)
            stop.set()
            if cancel_task:
                periodic.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(periodic, timeout=5)
                assert not blocker.done()
            else:
                occupied.set()
                assert await asyncio.wait_for(periodic, timeout=5) is None
        finally:
            occupied.set()
            await blocker
            await asyncio.gather(periodic, return_exceptions=True)

    sync.assert_not_called()


@pytest.mark.asyncio
async def test_shutdown_cancels_unstarted_sync_in_running_worker(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker_entered = asyncio.Event()
    release_worker = threading.Event()
    worker_finished = asyncio.Event()
    loop = asyncio.get_running_loop()
    git_sync = unittest.mock.Mock(return_value=True)
    monkeypatch.setattr(background_sync, "run", git_sync)
    capture_runtime = unittest.mock.Mock(wraps=serve_runtime.register_lifecycle)
    monkeypatch.setattr(serve_runtime, "register_lifecycle", capture_runtime)

    class _Operations(wi_operations.Operations):
        def background_sync(self, begin: typing.Callable[[], bool]) -> bool | None:
            loop.call_soon_threadsafe(worker_entered.set)
            try:
                assert release_worker.wait(timeout=10)
                return super().background_sync(begin)
            finally:
                loop.call_soon_threadsafe(worker_finished.set)

    current_state = state.ServeState(tmp_path)
    app = serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        current_state,
        operations=_Operations(tmp_path),
        timing_log_path=tmp_path / "timing.jsonl",
    )
    runtime: serve_runtime.ServeRuntime = capture_runtime.call_args.args[1]

    async def exercise_lifecycle() -> None:
        async with app.test_app():  # ty: ignore[invalid-context-manager]
            runtime.sync_requested.set()
            await asyncio.wait_for(worker_entered.wait(), timeout=5)
            current_state.request_shutdown()

    lifecycle = asyncio.create_task(exercise_lifecycle())
    try:
        await asyncio.wait_for(asyncio.shield(lifecycle), timeout=5)
        assert not worker_finished.is_set()
    finally:
        release_worker.set()
        await lifecycle
        if worker_entered.is_set():
            await asyncio.wait_for(worker_finished.wait(), timeout=5)
    git_sync.assert_not_called()
