from __future__ import annotations

import asyncio
import collections
import pathlib
import threading
import typing

import watchdog.events
import watchdog.observers
import watchdog.observers.api

from agent_toolkit._atk.serve import remote as _atk_serve_remote
from agent_toolkit._atk.serve.plans.roots import (
    _PYGMENTS_CSS_CLASS,
    _PYGMENTS_FORMATTER,
    _WATCHED_EVENT_TYPES,
    BroadcastState,
    FileEntry,
    make_file_entry,
    schedule_broadcast,
)
from agent_toolkit._plan import viewer_files as _viewer_files

_STATIC_DIR = pathlib.Path(__file__).with_name("static")

# リモート側で実行する短いPython bootstrap。組み立ての制約は`_atk_serve_remote`が定める。
REMOTE_BOOTSTRAP = _atk_serve_remote.remote_bootstrap("atk_serve_plans_remote_helper.py")


class LocalScans:
    """監視している計画の置き場所の走査結果を、次の変更まで使い回す。

    監視していない置き場所は毎回走査する。変更の印は監視のスレッドが付けるため、排他して扱う。
    pyfltr: allow-comment
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._watched: dict[pathlib.Path, tuple[int, int]] = {}
        self._changes: collections.Counter[pathlib.Path] = collections.Counter()
        self._results: dict[pathlib.Path, tuple[int, list[FileEntry], str | None]] = {}

    def watch(self, roots: typing.Iterable[pathlib.Path]) -> None:
        with self._lock:
            self._results.clear()
            self._watched = {root: identity for root in roots if (identity := _directory_identity(root)) is not None}

    def unwatch(self, root: pathlib.Path) -> None:
        with self._lock:
            self._watched.pop(root, None)

    def mark_changed(self, root: pathlib.Path) -> None:
        with self._lock:
            self._changes[root] += 1

    def get(
        self,
        root: pathlib.Path,
        scan: typing.Callable[[typing.Callable[[], None]], tuple[list[FileEntry], str | None]],
    ) -> tuple[list[FileEntry], str | None]:
        """`scan`には、配下のディレクトリを読めない時に呼ぶ関数を渡す。  pyfltr: allow-comment"""
        unreadable = threading.Event()
        with self._lock:
            watched, changes, kept = self._watched.get(root), self._changes[root], self._results.get(root)
        # 監視は作り直した置き場所を追わないため、監視を始めた時と同じディレクトリかを確かめる。  pyfltr: allow-comment
        if watched is None or _directory_identity(root) != watched:
            return scan(unreadable.set)
        if kept is not None and kept[0] == changes:
            return kept[1], kept[2]
        entries, warning = scan(unreadable.set)
        # 一部を読めなかった結果は、読めるようになっても変更の通知が来ないことがあるため使い回さない。  pyfltr: allow-comment
        if warning is None and not unreadable.is_set():
            with self._lock:
                self._results[root] = (changes, entries, warning)
        return entries, warning


def _directory_identity(root: pathlib.Path) -> tuple[int, int] | None:
    try:
        found = root.stat()
    except OSError:
        return None
    return found.st_dev, found.st_ino


class PlansEventHandler(watchdog.events.FileSystemEventHandler):
    def __init__(
        self,
        root: pathlib.Path,
        state: BroadcastState,
        source_id: str = "",
        scans: LocalScans | None = None,
    ) -> None:
        super().__init__()
        self.scans = scans if scans is not None else LocalScans()
        self.root = root
        self.state = state
        self.source_id = source_id

    @typing.override
    def on_any_event(self, event: watchdog.events.FileSystemEvent) -> None:
        # 走査の結果に響く変更をここで選び分けず、どの通知でも次の取得で走査する。  pyfltr: allow-comment
        self.scans.mark_changed(self.root)
        if isinstance(event, watchdog.events.DirDeletedEvent) and pathlib.Path(str(event.src_path)) == self.root:
            self.scans.unwatch(self.root)
        if not isinstance(event, _WATCHED_EVENT_TYPES):
            return
        if event.is_directory:
            return
        # src_pathはwatchdog型定義上bytes|strだが実行時はstr。str変換でPath型エラーを回避する。
        src = pathlib.Path(str(event.src_path))
        # atomic-write保存では`FileMovedEvent(src_path="plan.md.tmp", dest_path="plan.md")`となるため、
        # src_pathとdest_pathの両方を確認する。
        if isinstance(event, watchdog.events.FileMovedEvent):
            dest = pathlib.Path(str(event.dest_path))
            if not (
                _viewer_files.is_target_path(src, self.root, self.source_id)
                or _viewer_files.is_target_path(dest, self.root, self.source_id)
            ):
                return
        elif not _viewer_files.is_target_path(src, self.root, self.source_id):
            return
        self._schedule_change()

    @typing.override
    def on_events_lost(self, event: watchdog.events.EventsLostEvent) -> None:
        self._schedule_change()

    def _schedule_change(self) -> None:
        loop = self.state.loop
        if loop is None or self.state.stop_requested.is_set():
            return
        asyncio.run_coroutine_threadsafe(schedule_broadcast(self.state), loop)


def scan_files(
    root: pathlib.Path,
    host: str,
    source_id: str = "",
    *,
    migrate_legacy_ctime: bool | None = None,
    stop: threading.Event | None = None,
    on_unreadable: typing.Callable[[], None] | None = None,
) -> tuple[list[FileEntry], str | None]:
    items, warning = _viewer_files.scan_root(
        root,
        host,
        source_id,
        migrate_legacy_ctime=migrate_legacy_ctime,
        check_stop=lambda: _atk_serve_remote.raise_if_stopping(stop),
        on_unreadable=on_unreadable,
    )
    collected = [make_file_entry(host, {**item, "source_id": source_id}) for item in items]
    collected.sort(key=lambda entry: (entry.ctime_epoch, entry.path), reverse=True)
    return collected, warning


def list_files(root: pathlib.Path, host: str, source_id: str = "") -> list[FileEntry]:
    entries, _ = scan_files(root, host, source_id)
    return entries


def search_files(root: pathlib.Path, query: str, source_id: str = "", *, stop: threading.Event | None = None) -> set[str]:
    return _viewer_files.search_root(root, query, source_id, check_stop=lambda: _atk_serve_remote.raise_if_stopping(stop))


def read_pygments_css() -> str:
    raw = _PYGMENTS_FORMATTER.get_style_defs(f".{_PYGMENTS_CSS_CLASS}")
    base_selector = f".{_PYGMENTS_CSS_CLASS}"
    kept: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith(f"{base_selector} {{") or stripped.startswith(f"{base_selector}{{"):
            continue
        kept.append(line)
    return "\n".join(kept)
