"""監視を始める時にない保存先と、消えて作り直される保存先の変更も知らせる。
SSH先の補助も使うため、依存は標準ライブラリと`watchdog`に限る。 pyfltr: allow-comment(外部制約)
"""

from __future__ import annotations

import pathlib
import threading
import typing
from collections.abc import Callable, Mapping

import watchdog.events
from watchdog.observers.api import BaseObserver, ObservedWatch

from agent_toolkit._common import watch_observer

_PLACE_EVENTS: list[type[watchdog.events.FileSystemEvent]] = [
    watchdog.events.DirCreatedEvent,
    watchdog.events.DirDeletedEvent,
    watchdog.events.DirMovedEvent,
    watchdog.events.FileDeletedEvent,
    watchdog.events.EventsLostEvent,
]
"""Windowsでは、ディレクトリの削除もファイルの削除として届く。 pyfltr: allow-comment(外部制約)"""

type _Key = tuple[bool, pathlib.Path]
"""保存先そのもの（配下も監視する）かと、監視するディレクトリ。 pyfltr: allow-comment(判断の理由)"""


class RootWatches:
    """保存先と、それを作る・消す通知が届く直近の親を監視する。

    `on_changed`は、保存先の監視を付けた・外した後に、監視のスレッドから呼ぶ。監視を付けるまでに置かれたファイルは
    通知が来ないため、呼ばれた側が保存先を読み直す。 pyfltr: allow-comment(判断の理由)
    """

    def __init__(
        self, handlers: Mapping[pathlib.Path, watchdog.events.FileSystemEventHandler], on_changed: Callable[[], None]
    ) -> None:
        self._handlers = dict(handlers)
        self._on_changed = on_changed
        self._lock = threading.Lock()
        self.observer: BaseObserver | None = None
        self._stopping = False
        self._watches: dict[_Key, ObservedWatch] = {}
        self._failures: dict[pathlib.Path, OSError] = {}

    def attach(self, observer: BaseObserver) -> None:
        with self._lock:
            self.observer = observer
            self._watches.clear()
            self._sync(observer)
            if self._failures:
                raise next(iter(self._failures.values()))

    def recheck(self) -> None:
        """監視の対象を決めてから監視が始まるまでの間の変化は通知されないため、始めた後に1回呼ぶ。
        pyfltr: allow-comment(判断の理由)
        """
        self._refresh(None)

    def stop(self) -> list[BaseException]:
        with self._lock:
            # 止めた監視へ対象を足すと、止まらないスレッドが残る。 pyfltr: allow-comment(判断の理由)
            self._stopping = True
        return watch_observer.stop_observer(self.observer) if self.observer is not None else []

    def watched(self) -> list[pathlib.Path]:
        with self._lock:
            return [path for is_root, path in self._watches if is_root]

    def failures(self) -> dict[pathlib.Path, OSError]:
        with self._lock:
            return dict(self._failures)

    def handle(self, event: watchdog.events.FileSystemEvent) -> None:
        if not isinstance(event, tuple(_PLACE_EVENTS)):
            return
        places = {pathlib.Path(str(path)) for path in (event.src_path, event.dest_path) if path}
        if any(root.is_relative_to(place) for root in self._handlers for place in places):
            self._refresh(places)

    def _refresh(self, replaced: set[pathlib.Path] | None) -> None:
        with self._lock:
            observer = self.observer
            if observer is None or self._stopping:
                return
            changed = False
            # 同じパスに作り直されたディレクトリへは、前の監視の通知が来ない。 pyfltr: allow-comment(外部制約)
            for key in [key for key in self._watches if any(key[1].is_relative_to(place) for place in replaced or ())]:
                changed |= key[0]
                observer.unschedule(self._watches.pop(key))
            changed |= self._sync(observer)
        if changed:
            self._on_changed()

    def _sync(self, observer: BaseObserver) -> bool:
        self._failures = {}
        failed: set[_Key] = set()
        changed = False
        while True:
            wanted = self._wanted() - failed
            for key in self._watches.keys() - wanted:
                changed |= key[0]
                observer.unschedule(self._watches.pop(key))
            # 親を先に監視し、保存先を確かめてから監視を付けるまでの間の作り直しも通知で受け取る。
            # pyfltr: allow-comment(判断の理由)
            added = sorted(wanted - self._watches.keys())
            if not added:
                return changed
            for key in added:
                is_root, path = key
                handler = _Handler(self, self._handlers[path] if is_root else None)
                options: dict[str, typing.Any] = {} if is_root else {"event_filter": _PLACE_EVENTS}
                changed |= is_root
                try:
                    self._watches[key] = observer.schedule(handler, str(path), recursive=is_root, **options)
                except FileNotFoundError:
                    # 消えた直後に作り直された場所も、次の周回で選び直して監視する。 pyfltr: allow-comment(判断の理由)
                    continue
                except OSError as error:
                    failed.add(key)
                    if path.is_dir():
                        self._failures[path] = error

    def _wanted(self) -> set[_Key]:
        wanted: set[_Key] = set()
        for root in self._handlers:
            if root.is_dir():
                wanted.add((True, root))
            if (parent := next((path for path in root.parents if path.is_dir()), None)) is not None:
                wanted.add((False, parent))
        return wanted


class _Handler(watchdog.events.FileSystemEventHandler):
    def __init__(self, watches: RootWatches, handler: watchdog.events.FileSystemEventHandler | None) -> None:
        super().__init__()
        self._watches = watches
        self._handler = handler

    @typing.override
    def dispatch(self, event: watchdog.events.FileSystemEvent) -> None:
        if self._handler is not None:
            self._handler.dispatch(event)
        self._watches.handle(event)
