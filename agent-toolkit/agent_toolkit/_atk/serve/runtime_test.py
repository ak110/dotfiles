"""serveの各監視の開始・join待機と、同じloopの独立taskの進行を検証する。"""

import asyncio
import json
import pathlib
import threading
from collections.abc import Callable
from typing import Any, Literal

import pytest
import watchdog.observers.api

from agent_toolkit._atk.serve import plans, runtime, sessions, state, wi_operations


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [1, 2])
async def test_failed_sync_retries_and_clears_error_without_remote_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failures: int
) -> None:
    """失敗した同期を再試行し、差分のない成功でも表示を復旧する。定期の失敗は2回目から警告する。  pyfltr: allow-comment"""
    operations = wi_operations.Operations(tmp_path)
    calls: list[str] = []
    recovered = asyncio.Event()
    notifications: list[str] = []

    def fail() -> bool:
        raise OSError("一時的な通信失敗")

    def retry(begin: Callable[[], bool]) -> bool | None:
        if not begin():
            return None
        calls.append("retry")
        if len(calls) <= failures:
            raise OSError("一時的な通信失敗")
        return False

    def publish(event: str) -> None:
        notifications.append(event)
        if event == "sync-ok":
            recovered.set()

    current_state = state.ServeState(tmp_path)
    monkeypatch.setattr(current_state, "publish", publish)
    monkeypatch.setattr(operations, "sync", fail)
    monkeypatch.setattr(operations, "background_sync", retry)
    monkeypatch.setattr(runtime, "_SYNC_RETRY_INTERVAL_SECONDS", 0.001)
    current = runtime.ServeRuntime(operations, runtime.BoundedWorkers(1), current_state)
    with pytest.raises(OSError, match="通信失敗"):
        await current.synchronize()
    caplog.set_level("INFO")
    task = asyncio.create_task(current.background_sync_loop())
    try:
        await recovered.wait()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert calls == ["retry"] * (failures + 1)
    assert notifications == ["sync-error"] * (failures + 1) + ["sync-ok"]
    levels = [record.levelname for record in caplog.records if "定期Git同期に失敗" in record.getMessage()]
    assert levels == ["INFO", "WARNING"][:failures]


@pytest.mark.asyncio
async def test_background_sync_loop_does_not_sync_after_stop_request(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    operations = wi_operations.Operations(tmp_path)
    started: list[str] = []
    monkeypatch.setattr(operations, "background_sync", lambda _begin: started.append("sync"))
    current_state = state.ServeState(tmp_path)
    current = runtime.ServeRuntime(operations, runtime.BoundedWorkers(1), current_state)
    waiting = asyncio.Event()
    wait = current.sync_requested.wait

    async def observed_wait() -> Literal[True]:
        waiting.set()
        return await wait()

    monkeypatch.setattr(current.sync_requested, "wait", observed_wait)
    task = asyncio.create_task(current.background_sync_loop())
    await waiting.wait()
    current_state.stop_requested.set()
    current.sync_requested.set()

    await task

    assert started == []


@pytest.mark.parametrize("outcome", ["pulled", "failed"])
@pytest.mark.asyncio
async def test_background_sync_loop_does_not_notify_after_stop_request(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    operations = wi_operations.Operations(tmp_path)
    current_state = state.ServeState(tmp_path)
    notifications: list[str] = []
    monkeypatch.setattr(current_state, "publish", notifications.append)

    def sync(begin: Callable[[], bool]) -> bool | None:
        assert begin()
        current_state.stop_requested.set()
        if outcome == "failed":
            raise OSError("通信失敗")
        return True

    monkeypatch.setattr(operations, "background_sync", sync)
    current = runtime.ServeRuntime(operations, runtime.BoundedWorkers(1), current_state)
    current.sync_requested.set()

    await current.background_sync_loop()

    assert notifications == []


@pytest.mark.parametrize("owner", ["wi", "plans", "sessions"])
@pytest.mark.parametrize("stage", ["start", "stop"])
@pytest.mark.asyncio
async def test_observer_lifecycle_waits_do_not_stall_event_loop(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, owner: str, stage: str
) -> None:
    root = tmp_path / "plans"
    root.mkdir()
    wi = state.ServeState(tmp_path)
    plan_context = plans.create_context(root=root, hostname="local")
    session_context = sessions.create_context(hostname="local", claude_home=tmp_path / "claude", codex_home=tmp_path / "codex")
    for path in (session_context.claude_home / "projects", session_context.codex_home / "sessions"):
        path.mkdir(parents=True)

    async def start() -> None:
        if owner == "wi":
            await wi.start_async(asyncio.get_running_loop())
        elif owner == "plans":
            await plans.start_local_watchers_async(plan_context)
        else:
            await sessions.start_local_watch_async(session_context)

    async def stop() -> None:
        if owner == "wi":
            await wi.stop_async()
        elif owner == "plans":
            await plans.stop_local_watchers_async(plan_context)
        else:
            await sessions.stop_local_watch_async(session_context)

    if stage == "stop":
        await start()
    entered, release = asyncio.Event(), threading.Event()
    loop, loop_thread = asyncio.get_running_loop(), threading.get_ident()
    observer_class = watchdog.observers.api.BaseObserver
    method = "start" if stage == "start" else "join"
    original = getattr(observer_class, method)

    def block(observer: Any, *args: Any, **kwargs: Any) -> Any:
        assert threading.get_ident() != loop_thread
        loop.call_soon_threadsafe(entered.set)
        assert release.wait()
        return original(observer, *args, **kwargs)

    monkeypatch.setattr(observer_class, method, block)
    task = asyncio.create_task(start() if stage == "start" else stop())
    try:
        await entered.wait()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        await task
        await stop()
    if owner == "wi":
        assert not wi.is_watching()
    elif owner == "plans":
        assert plan_context.state.local_observer is None
    else:
        assert session_context.state.record_watch is None


@pytest.mark.asyncio
async def test_warm_index_preloads_entry_texts_outside_read_workers(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    operations = wi_operations.Operations(tmp_path)
    read_workers = runtime.BoundedWorkers(1)
    current_state = state.ServeState(tmp_path)
    preloading = threading.Event()
    release = threading.Event()
    calls: list[threading.Event | None] = []

    def preload(stop: threading.Event | None = None, **_kwargs: Any) -> None:
        calls.append(stop)
        preloading.set()
        release.wait()

    monkeypatch.setattr(operations, "preload_entry_texts", preload)
    current = runtime.ServeRuntime(operations, runtime.BoundedWorkers(1), current_state, read_workers=read_workers)
    task = asyncio.create_task(current.warm_index())
    try:
        assert await asyncio.to_thread(preloading.wait, 10)
        assert await read_workers.run(lambda: "空いている") == "空いている"
    finally:
        release.set()
        await task
    assert calls == [current_state.stop_requested]


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["warm_index", "preload_entry_texts"])
async def test_warm_index_failure_warning_keeps_traceback(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, step: str
) -> None:
    operations = wi_operations.Operations(tmp_path)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("想定外の失敗")

    monkeypatch.setattr(operations, step, fail)
    current = runtime.ServeRuntime(operations, runtime.BoundedWorkers(1), state.ServeState(tmp_path))
    with caplog.at_level("WARNING", logger=runtime.logger.name):
        await current.warm_index()
    [record] = [record for record in caplog.records if record.levelname == "WARNING"]
    assert "想定外の失敗" in record.getMessage()
    assert record.exc_info is not None


@pytest.mark.asyncio
async def test_shutdown_interrupts_before_decryption() -> None:
    shutdown = asyncio.Event()
    receiving = asyncio.Event()
    sent = []

    async def receive() -> None:
        receiving.set()
        await asyncio.Event().wait()

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def read_body(_scope: Any, incoming: Any, _send: Any) -> None:
        await incoming()

    outer = runtime.ShutdownAwareAsgi(read_body, shutdown)
    request = asyncio.create_task(outer({"type": "http"}, receive, send))
    await receiving.wait()
    shutdown.set()
    await request
    start, body = sent
    assert start["status"] == 503
    assert body["more_body"] is False
    answer = json.loads(body["body"])
    assert answer["code"] == "shutdown"
    assert "終わっている場合があります" in answer["error"]
    assert "最新の内容を確かめ" in answer["error"]


@pytest.mark.asyncio
async def test_shutdown_during_response_start_ends_the_body_after_the_start_is_sent() -> None:
    shutdown, starting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sent: list[str] = []

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            starting.set()
            await release.wait()
        else:
            # Hypercornは、開始の送信が終わる前の本文を例外にする。  pyfltr: allow-comment
            assert sent, "開始を送り終える前に本文を送った"
        sent.append(message["type"])

    async def respond(_scope: Any, _receive: Any, inner_send: Any) -> None:
        await inner_send({"type": "http.response.start", "status": 200, "headers": []})
        await asyncio.Event().wait()

    request = asyncio.create_task(runtime.ShutdownAwareAsgi(respond, shutdown)({"type": "http"}, None, send))
    await starting.wait()
    shutdown.set()
    for _ in range(10):
        await asyncio.sleep(0)
    release.set()
    await request
    assert sent == ["http.response.start", "http.response.body"]


def test_archive_only_after_success_until_daily_pass_completes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    operations = wi_operations.Operations(tmp_path)
    current = runtime.ServeRuntime(operations, runtime.BoundedWorkers(1), state.ServeState(tmp_path))
    outcomes = iter([None, False, True, True, True])
    calls: list[pathlib.Path] = []

    def archive(notes: pathlib.Path, _now: object) -> bool:
        calls.append(notes)
        return len(calls) == 2

    monkeypatch.setattr(operations, "background_sync", lambda _begin: next(outcomes))
    monkeypatch.setattr(runtime.archive_writer, "run", archive)
    for count in (0, 0, 1, 2, 2):
        current._periodic_sync(lambda: True)
        assert calls == [tmp_path] * count
