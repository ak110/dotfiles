import asyncio
import contextlib
import json
import logging
import typing

from agent_toolkit._atk.serve import session_costs as _session_costs
from agent_toolkit._atk.serve import session_watch
from agent_toolkit._atk.serve.notice_queue import NoticeQueue
from agent_toolkit._atk.serve.sessions_models import PENDING_RECORDS_LIMIT, SessionsContext, SessionsState
from agent_toolkit._common.async_operations import run_sync_operation
from agent_toolkit._common.session_record_paths import codex_record_roots

logger = logging.getLogger("agent_toolkit._atk.serve.sessions")


def schedule_delivery(
    state: SessionsState,
    loop: asyncio.AbstractEventLoop,
    factory: typing.Callable[[], typing.Coroutine[typing.Any, typing.Any, None]],
) -> None:

    def accepted() -> None:
        if not state.local_rescan_stopping:
            _ = asyncio.create_task(factory())

    with contextlib.suppress(RuntimeError):
        loop.call_soon_threadsafe(accepted)


async def subscribe(state: SessionsState) -> NoticeQueue:
    queue = NoticeQueue()
    async with state.lock:
        state.subscribers.add(queue)
    return queue


async def unsubscribe(state: SessionsState, queue: NoticeQueue) -> None:
    async with state.lock:
        state.subscribers.discard(queue)


def _notify_refresh(queue: NoticeQueue) -> None:
    queue.discard("record:")
    queue.notify("refresh", json.dumps({"type": "refresh"}, ensure_ascii=False))


def mark_remote_changed(state: SessionsState, host: str) -> None:
    if (kept := state.remote_lists.get(host)) is not None:
        kept.changed = True


async def deliver_refresh(state: SessionsState) -> None:
    state.list_task = None
    async with state.lock:
        targets = list(state.subscribers)
    for queue in targets:
        _notify_refresh(queue)


async def deliver_record(state: SessionsState, host: str, engine: str, path: str) -> None:
    state.list_task = None
    payload = json.dumps(
        {"type": session_watch.RECORD_TYPE, "host": host, "engine": engine, "path": path},
        ensure_ascii=False,
    )
    async with state.lock:
        targets = list(state.subscribers)
    for queue in targets:
        queue.notify(f"record:{host}:{engine}:{path}", payload)
        if queue.count("record:") > PENDING_RECORDS_LIMIT:
            _notify_refresh(queue)


async def _relay_remote_notification(state: SessionsState, host: str, event: dict[str, typing.Any]) -> None:
    kind = event.get("type")
    if kind == session_watch.REFRESH_TYPE:
        mark_remote_changed(state, host)
        # 新しい会話の最初の発話は、`refresh`だけで届くことがある。 pyfltr: allow-comment(連動先)
        if state.record_changed is not None:
            state.record_changed(host)
        await deliver_refresh(state)
        return
    if kind == session_watch.RECORD_TYPE:
        # 画面は追記では一覧を読み直さない。`changed`にすると、追記が続く間、取得が終わるたびに読み直させる。
        # pyfltr: allow-comment(判断の理由)
        if (kept := state.remote_lists.get(host)) is not None:
            kept.appended = True
        if state.record_changed is not None:
            state.record_changed(host)
        engine = event.get("engine")
        path = event.get("path")
        if isinstance(engine, str) and isinstance(path, str):
            await deliver_record(state, host, engine, path)


def _start_local_record_watch(context: SessionsContext, loop: asyncio.AbstractEventLoop) -> session_watch.RecordWatch | None:

    def on_flush(refresh: bool, records: list[tuple[str, str]]) -> None:
        async def deliver() -> None:
            if refresh:
                await deliver_refresh(context.state)
            for engine, path in records:
                await deliver_record(context.state, context.hostname, engine, path)

        schedule_delivery(context.state, loop, deliver)

    tracker = session_watch.RecordChangeTracker(
        [(context.claude_home / "projects", "claude"), *((root, "codex") for root in codex_record_roots(context.codex_home))],
        on_flush,
    )
    watch = session_watch.RecordWatch(tracker)
    try:
        watch.start()
    except OSError as error:
        logger.warning("セッション記録の監視を開始できません: %s", error)
        return None
    context.state.watch_loop = loop
    context.state.cost_warmer = _session_costs.FamilyCostWarmer(
        context.state.family_costs,
        claude_home=context.claude_home,
        codex_home=context.codex_home,
        state_dir=context.state_dir,
        slim_directory=context.state.slim_records.directory,
    )
    return watch


async def start_local_watch_async(context: SessionsContext) -> None:
    loop = asyncio.get_running_loop()
    await run_sync_operation(
        _start_local_record_watch,
        context,
        loop,
        on_success=lambda watch: setattr(context.state, "record_watch", watch),
    )


async def stop_local_watch_async(context: SessionsContext) -> None:
    with context.state.local_rescan_flag_lock:
        context.state.local_rescan_stopping = True
        thread = context.state.local_rescan_thread
    if thread is not None:
        await run_sync_operation(thread.join)
        context.state.local_rescan_thread = None
    watch = context.state.record_watch
    if watch is not None:
        await run_sync_operation(watch.stop, on_success=lambda _result: setattr(context.state, "record_watch", None))
    warmer = context.state.cost_warmer
    if warmer is not None:
        await run_sync_operation(warmer.stop, on_success=lambda _result: setattr(context.state, "cost_warmer", None))
