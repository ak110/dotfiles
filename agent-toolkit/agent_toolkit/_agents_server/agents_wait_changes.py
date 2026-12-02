from __future__ import annotations

import logging
import os
import pathlib
import stat
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager

from watchdog import events
from watchdog.observers.api import BaseObserver, ObservedWatch
from watchdog.observers.polling import PollingObserver

from agent_toolkit._common import watch_observer

_LOG = logging.getLogger("agent-toolkit.agents-server.wait")
_CHANGES = frozenset({"created", "deleted", "modified", "moved"})
_EVENTS: list[type[events.FileSystemEvent]] = [
    events.FileCreatedEvent,
    events.FileDeletedEvent,
    events.FileModifiedEvent,
    events.FileMovedEvent,
    events.DirCreatedEvent,
    events.DirDeletedEvent,
    events.DirMovedEvent,
]


class _WakeOnChange(events.FileSystemEventHandler):
    def __init__(
        self, directories: set[pathlib.Path], files: set[pathlib.Path], accepts: Callable[[pathlib.Path], bool]
    ) -> None:
        self.event = threading.Event()
        self.directories = directories
        self.files = files
        self.accepts = accepts

    def on_any_event(self, event: events.FileSystemEvent) -> None:
        if event.event_type not in _CHANGES:
            return
        for value in (event.src_path, event.dest_path):
            if not value:
                continue
            path = pathlib.Path(os.fsdecode(value))
            if event.is_directory:
                if event.event_type != "modified" and path in self.directories:
                    self.event.set()
            elif path in self.files or path.parent in self.directories and path.suffix == ".json" and self.accepts(path):
                self.event.set()


class Changes:
    def __init__(self, paths: set[pathlib.Path], handler: _WakeOnChange) -> None:
        self._paths = paths
        self._handler = handler
        self._observer: BaseObserver | None = None
        self._watches: dict[pathlib.Path, tuple[tuple[int, int], ObservedWatch]] = {}

    def register(self, observer: BaseObserver) -> None:
        self._observer = observer
        self._watches.clear()
        self._refresh(observer, starting=True)

    def _refresh(self, observer: BaseObserver, *, starting: bool = False) -> None:
        for path in self._paths:
            try:
                info = path.stat()
                identity = (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None
            except OSError:
                identity = None
            existing = self._watches.get(path)
            if existing and existing[0] == identity:
                continue
            if existing:
                observer.unschedule(existing[1])
                del self._watches[path]
            if identity is not None:
                try:
                    watch = observer.schedule(self._handler, str(path), event_filter=_EVENTS)
                except OSError as error:
                    if starting:
                        raise
                    _LOG.debug("wait observer could not renew %s; timed recovery remains available: %s", path, error)
                else:
                    self._watches[path] = (identity, watch)

    def clear(self) -> None:
        self._handler.event.clear()
        if self._observer is not None:
            self._refresh(self._observer)

    def wait(self, timeout: float | None = None) -> bool:
        return self._handler.event.wait(timeout)


@contextmanager
def observe(
    directories: set[pathlib.Path], files: set[pathlib.Path], *, accepts: Callable[[pathlib.Path], bool]
) -> Generator[Changes | None]:
    sources = directories | {file.parent for file in files}
    paths = {path for source in sources for path in (source, source.parent)}
    changes = Changes(paths, _WakeOnChange(directories, files, accepts))

    def on_fallback(error: OSError) -> None:
        _LOG.info("wait observer unavailable; using timed recovery: %s", error)

    try:
        observer = watch_observer.start_observer(changes.register, on_fallback=on_fallback)
    except OSError as error:
        on_fallback(error)
        yield None
        return
    if isinstance(observer, PollingObserver):
        observer.stop()
        observer.join()
        yield None
        return
    try:
        yield changes
    finally:
        observer.stop()
        observer.join()
