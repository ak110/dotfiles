import asyncio
import collections.abc
import logging
import os
import pathlib
import threading
import time
import typing

import watchdog.events
import watchdog.observers
import watchdog.observers.api

from agent_toolkit._atk.serve.notice_queue import NoticeQueue
from agent_toolkit._atk.wi.constants import WI_STATES
from agent_toolkit._common import watch_observer as _watch_observer
from agent_toolkit._common.async_operations import run_sync_operation

_logger = logging.getLogger(__name__)

_TimerFactory = collections.abc.Callable[[float, collections.abc.Callable[..., None], tuple[typing.Any, ...]], threading.Timer]


class ServeState(watchdog.events.FileSystemEventHandler):
    _MAX_DEBOUNCE_FACTOR = 5

    def __init__(
        self,
        root: pathlib.Path,
        *,
        debounce_seconds: float = 0.1,
        monotonic: collections.abc.Callable[[], float] = time.monotonic,
        timer_factory: _TimerFactory = threading.Timer,
    ) -> None:
        self.root = root
        self.debounce_seconds = debounce_seconds
        self._monotonic = monotonic
        self._timer_factory = timer_factory

        self.observer: watchdog.observers.api.BaseObserver | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queues: set[NoticeQueue] = set()
        self._lock = threading.Lock()
        self._pending_notification: threading.Timer | None = None
        self._pending_started_at: float | None = None
        self._pending_generation = 0
        self._stopped = False

        self.shutdown_requested = asyncio.Event()

        self.open_streams = 0

        self.stop_requested = threading.Event()

        self.publish_listener: collections.abc.Callable[[str], None] | None = None

        self.change_listener: collections.abc.Callable[[tuple[pathlib.Path, ...]], None] | None = None

    async def __aenter__(self) -> ServeState:
        await self.start_async(asyncio.get_running_loop())
        return self

    async def __aexit__(self, *_exception: object) -> None:
        await self.stop_async()

    def request_shutdown(self) -> None:
        """hypercornは停止時に全接続の切断を待ってから`graceful_timeout`を適用し、`asyncio.run`の終了処理はイベントルー
        プが作成したexecutorのスレッドの終了を待つ。 pyfltr: allow-comment(外部制約)
        """
        self.shutdown_requested.set()
        self.stop_requested.set()

    def _start_observer(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.observer = _watch_observer.start_observer(
            lambda observer: observer.schedule(self, str(self.root), recursive=True),
            observer=self.observer,
            on_fallback=lambda error: _logger.warning("%s", _watch_observer.fallback_message(error, restart="`atk serve`")),
        )

    def is_watching(self) -> bool:
        return self.observer is not None and self.observer.is_alive()

    async def start_async(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._stopped = False
        try:
            await run_sync_operation(self._start_observer)
        except BaseException:
            await self.stop_async()
            raise

    async def stop_async(self) -> None:
        await run_sync_operation(self.stop)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            pending = self._pending_notification
            if self._pending_notification is not None:
                self._pending_notification.cancel()
                self._pending_notification = None
            self._pending_started_at = None
            self._pending_generation += 1
        try:
            if (
                isinstance(pending, threading.Thread)
                and pending.ident is not None
                and pending is not threading.current_thread()
            ):
                pending.join()
        finally:
            if self.observer is not None:
                self.observer.stop()
                if self.observer.ident is not None:
                    self.observer.join()

    def _publish_pending(self, generation: int) -> None:
        with self._lock:
            if generation != self._pending_generation:
                return
            self._pending_notification = None
            self._pending_started_at = None
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._publish_if_running)

    def _publish_if_running(self) -> None:
        with self._lock:
            if self._stopped or self.stop_requested.is_set():
                return
        self.publish()

    def _publish_markdown_change(self, event: watchdog.events.FileSystemEvent) -> None:
        if event.is_directory:
            return
        paths = []
        for value in (event.src_path, event.dest_path):
            path = pathlib.Path(os.fsdecode(value))
            if path.is_relative_to(self.root):
                relative = path.relative_to(self.root)
                if relative.full_match("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md") or (
                    relative.parent.name in WI_STATES and len(relative.parts) == 2 and relative.match("*.md")
                ):
                    paths.append(path)
        if len(paths) == 2 and paths[0] == paths[1] and paths[0].name != paths[1].name:
            self._schedule_change()
            return
        if paths:
            self._schedule_change(tuple(paths))

    @typing.override
    def on_events_lost(self, event: watchdog.events.EventsLostEvent) -> None:
        self._schedule_change()

    def _schedule_change(self, paths: tuple[pathlib.Path, ...] = ()) -> None:
        with self._lock:
            if self._stopped or self.stop_requested.is_set():
                return
            if self.change_listener is not None:
                self.change_listener(paths)
        if self.debounce_seconds <= 0:
            with self._lock:
                if self._stopped:
                    return
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self._publish_if_running)
            return
        publish_at_deadline = False
        with self._lock:
            if self._stopped:
                return
            now = self._monotonic()
            if self._pending_started_at is None:
                self._pending_started_at = now
            deadline = self._pending_started_at + self.debounce_seconds * self._MAX_DEBOUNCE_FACTOR
            if self._pending_notification is not None:
                self._pending_notification.cancel()
            self._pending_generation += 1
            if now >= deadline:
                self._pending_notification = None
                self._pending_started_at = None
                publish_at_deadline = True
            else:
                interval = min(self.debounce_seconds, deadline - now)
                self._pending_notification = self._timer_factory(
                    interval,
                    self._publish_pending,
                    (self._pending_generation,),
                )
                self._pending_notification.daemon = True
                self._pending_notification.start()
        if publish_at_deadline and self._loop is not None:
            self._loop.call_soon_threadsafe(self._publish_if_running)

    def on_created(self, event: watchdog.events.FileSystemEvent) -> None:
        self._publish_markdown_change(event)

    def on_modified(self, event: watchdog.events.FileSystemEvent) -> None:
        self._publish_markdown_change(event)

    def on_deleted(self, event: watchdog.events.FileSystemEvent) -> None:
        self._publish_markdown_change(event)

    def on_moved(self, event: watchdog.events.FileSystemEvent) -> None:
        self._publish_markdown_change(event)

    def publish(self, event: str = "changed") -> None:
        if self.publish_listener is not None:
            self.publish_listener(event)
        for queue in tuple(self._queues):
            queue.notify("sync" if event.startswith("sync-") else event, event)

    async def subscribe(self) -> NoticeQueue:
        queue = NoticeQueue()
        self._queues.add(queue)
        return queue

    async def unsubscribe(self, queue: NoticeQueue) -> None:
        self._queues.discard(queue)
