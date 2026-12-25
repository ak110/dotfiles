import dataclasses
import json
import logging
import os
import pathlib
import threading
import time
import typing

from agent_toolkit._atk import session_scan
from agent_toolkit._atk.session_record_format import CODEX_ROLLOUT_PREFIX, RECORD_SUFFIX
from agent_toolkit._common.atomic_file import atomic_write
lazy from agent_toolkit._common import watch_observer

logger = logging.getLogger(__name__)

_CLAUDE_META_SUFFIX = ".meta.json"

DEFAULT_DEBOUNCE_SEC = 0.5


REFRESH_TYPE = "refresh"
RECORD_TYPE = "record"

_TRUSTED_AGE_NS = 2_000_000_000
"""更新時刻の精度が1秒または2秒（FAT）のファイルシステムでも書き換えを区別できる値とする。
pyfltr: allow-comment(判断の理由)
"""


@dataclasses.dataclass(frozen=True)
class _IndexedRecord:
    mtime_ns: int
    size: int
    trusted: bool
    fields: session_scan.SummaryFields
    labels: dict[str, str]
    delegated_ids: frozenset[str]


class RecordSummaryIndex:
    """再利用の条件はワークアイテム一覧の`EntryIndex`と同じく、更新時刻（ナノ秒）とサイズが一致し、解析を始めた時点が更
    新時刻より2秒以上後であることとする。
    秒精度のファイルシステムで同じ秒に同じサイズのまま追記された記録を、更新時刻とサイズだけでは区別できない
    ためである。
    固定の上限を置くと、巡回する記録数が上限を超えた時点でLRUが全件を順に破棄し、再利用が止まる。
    pyfltr: allow-comment(判断の理由)
    """

    _CACHE_VERSION = 1
    _SAVE_INTERVAL_SEC = 60.0

    def __init__(self, cache_path: pathlib.Path | None = None) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, _IndexedRecord] = {}
        self._seen: set[str] = set()
        self._messages: dict[str, tuple[_IndexedRecord, str | None]] = {}
        self._cache_path = cache_path
        self._dirty = False
        self._saved_at = time.monotonic()
        self._save_warned = False
        if cache_path is not None:
            self._load_cache(cache_path)

    def _load_cache(self, path: pathlib.Path) -> None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as error:
            logger.warning(
                "セッション一覧の索引を読めないため全件を読み直します（次の保存で作り直します）: %s: %s", path, error
            )
            return
        if not isinstance(payload, dict) or payload.get("version") != self._CACHE_VERSION:
            return
        items = payload.get("records")
        if not isinstance(items, dict):
            return
        for key, item in items.items():
            record = _cached_record(item)
            if record is None:
                continue
            self._records[key] = record
            if isinstance(item, dict) and "message" in item and (item["message"] is None or isinstance(item["message"], str)):
                self._messages[key] = (record, item["message"])

    def _save_cache(self) -> None:
        path = self._cache_path
        if path is None:
            return
        with self._lock:
            records = {
                key: {
                    "mtime_ns": record.mtime_ns,
                    "size": record.size,
                    "fields": list(record.fields),
                    "delegated_ids": sorted(record.delegated_ids),
                    "labels": record.labels,
                    **(
                        {"message": self._messages[key][1]}
                        if key in self._messages and self._messages[key][0] is record
                        else {}
                    ),
                }
                for key, record in self._records.items()
                if record.trusted
            }
            self._dirty = False
            self._saved_at = time.monotonic()
        content = json.dumps({"version": self._CACHE_VERSION, "records": records}, separators=(",", ":"))
        try:
            atomic_write(path, content)
        except OSError as error:
            if not self._save_warned:
                logger.warning(
                    "セッション一覧の索引を保存できません。次回の起動でも全件を読み直します。"
                    "原因を解消すると次の保存から再開します（同じ失敗は再表示しない）: %s: %s",
                    path,
                    error,
                )
                self._save_warned = True

    def begin_scan(self) -> None:
        with self._lock:
            self._seen = set()

    def finish_scan(self) -> None:
        with self._lock:
            kept = {key: value for key, value in self._records.items() if key in self._seen}
            if len(kept) != len(self._records):
                self._dirty = True
            self._records = kept
            self._messages = {key: value for key, value in self._messages.items() if key in self._seen}
            due = self._dirty and time.monotonic() - self._saved_at >= self._SAVE_INTERVAL_SEC
        if due:
            self._save_cache()

    def summary(self, path: pathlib.Path, engine: str) -> tuple[session_scan.SummaryFields, os.stat_result | OSError]:
        analysis_started_ns = time.time_ns()
        try:
            st = path.stat()
        except OSError as error:
            return session_scan.scan_record(path, engine, delegations=False).fields, error
        key = str(path)
        with self._lock:
            self._seen.add(key)
            cached = self._records.get(key)
        if cached is not None and cached.trusted and (cached.mtime_ns, cached.size) == (st.st_mtime_ns, st.st_size):
            return cached.fields, st
        scan = session_scan.scan_record(path, engine)
        record = _IndexedRecord(
            mtime_ns=st.st_mtime_ns,
            size=st.st_size,
            trusted=analysis_started_ns - st.st_mtime_ns >= _TRUSTED_AGE_NS,
            fields=scan.fields,
            delegated_ids=scan.delegated_ids,
            labels=scan.labels,
        )
        with self._lock:
            self._records[key] = record
            self._messages.pop(key, None)
            self._dirty = True
        return scan.fields, st

    def display_messages(self, records: typing.Iterable[tuple[pathlib.Path, str]]) -> dict[str, str | None]:
        messages: dict[str, str | None] = {}
        retained: dict[str, tuple[_IndexedRecord, str | None]] = {}
        for path, engine in records:
            key = str(path)
            with self._lock:
                record = self._records.get(key)
                cached = self._messages.get(key)
            if cached is not None and cached[0] is record:
                message = cached[1]
            else:
                message = session_scan.first_user_message(path, engine)
                self._dirty = True
            messages[key] = message
            if record is not None:
                retained[key] = (record, message)
        with self._lock:
            self._messages = retained
        return messages

    def delegation_labels(self, path: pathlib.Path) -> dict[str, str]:
        with self._lock:
            cached = self._records.get(str(path))
        return cached.labels if cached is not None else {}

    def delegated_ids(self, path: pathlib.Path, engine: str) -> frozenset[str]:
        with self._lock:
            cached = self._records.get(str(path))
        if cached is not None:
            return cached.delegated_ids
        return session_scan.scan_record(path, engine).delegated_ids


def _cached_record(item: typing.Any) -> _IndexedRecord | None:
    if not isinstance(item, dict):
        return None
    mtime_ns, size, fields, delegated = item.get("mtime_ns"), item.get("size"), item.get("fields"), item.get("delegated_ids")
    if not (isinstance(mtime_ns, int) and isinstance(size, int) and isinstance(fields, list) and len(fields) == 4):
        return None
    labels = item.get("labels")
    if not isinstance(labels, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in labels.items()):
        return None
    cwd, started_at, has_user, parent_thread_id = fields
    if not (
        (cwd is None or isinstance(cwd, str))
        and (started_at is None or isinstance(started_at, str))
        and (has_user is None or isinstance(has_user, bool))
        and (parent_thread_id is None or isinstance(parent_thread_id, str))
        and isinstance(delegated, list)
        and all(isinstance(value, str) for value in delegated)
    ):
        return None
    return _IndexedRecord(
        mtime_ns=mtime_ns,
        size=size,
        trusted=True,
        fields=(cwd, started_at, has_user, parent_thread_id),
        delegated_ids=frozenset(delegated),
        labels=labels,
    )


class RecordChangeTracker:
    """一覧に載っている記録への追記では記録1件の更新だけを通知する。
    一覧の応答は大きく、進行中のセッションの追記ごとに再取得させると転送量が増えるためである。
    pyfltr: allow-comment(判断の理由)
    """

    def __init__(
        self,
        roots: typing.Sequence[tuple[pathlib.Path, str]],
        on_flush: typing.Callable[[bool, list[tuple[str, str]]], None],
        *,
        debounce_sec: float = DEFAULT_DEBOUNCE_SEC,
    ) -> None:
        self.roots = list(roots)
        self._on_flush = on_flush
        self._debounce_sec = debounce_sec
        self._lock = threading.Lock()
        self._listed: dict[str, bool] = {}
        self._pending_refresh = False
        self._pending_records: dict[tuple[str, str], None] = {}
        self._timer: threading.Timer | None = None
        self._stopped = False

        self._list_invalid = True

        self._list_appended: set[str] = set()
        self._paths_generation = 0
        self._seen_paths: set[str] = set()

    def paths_generation(self) -> int:
        with self._lock:
            return self._paths_generation

    def _note_path(self, key: str | None) -> None:
        with self._lock:
            if key is None:
                self._paths_generation += 1
            elif key not in self._seen_paths:
                self._seen_paths.add(key)
                self._paths_generation += 1

    def take_list_changes(self) -> tuple[bool, frozenset[str]]:
        with self._lock:
            invalid = self._list_invalid
            appended = frozenset(self._list_appended)
            self._list_invalid = False
            self._list_appended = set()
        return invalid, appended

    def _note_list_change(self, appended: str | None = None) -> None:
        with self._lock:
            if appended is None:
                self._list_invalid = True
            else:
                self._list_appended.add(appended)

    def prime(self, path: str, listed: bool) -> None:
        with self._lock:
            self._listed[path] = listed

    def engine_of(self, path: pathlib.Path) -> str | None:
        for root, engine in self.roots:
            try:
                relative = path.relative_to(root)
            except ValueError:
                continue
            if engine == "claude":
                if path.name.endswith(RECORD_SUFFIX) or path.name.endswith(_CLAUDE_META_SUFFIX):
                    return engine
                return None
            if path.name.startswith(CODEX_ROLLOUT_PREFIX) and path.name.endswith(RECORD_SUFFIX) and relative.parts:
                return engine
            return None
        return None

    def record_changed(self, path: pathlib.Path) -> None:
        engine = self.engine_of(path)
        if engine is None:
            return
        if not path.name.endswith(RECORD_SUFFIX):
            self._note_path(None)
            self._note_list_change()
            self._schedule(refresh=True)
            return
        key = str(path)
        self._note_path(key)
        with self._lock:
            known = self._listed.get(key)
        if known:
            self._note_list_change(key)
            self._schedule(record=(engine, key))
            return
        listed = session_scan.has_user_message(path, engine)
        if listed is not False:
            self._note_list_change()
        if listed is None:
            return
        with self._lock:
            self._listed[key] = listed

        self._schedule(refresh=listed, record=(engine, key))

    def record_removed(self, path: pathlib.Path) -> None:
        engine = self.engine_of(path)
        if engine is None:
            return
        key = str(path)
        with self._lock:
            self._seen_paths.discard(key)
            self._paths_generation += 1
            known = self._listed.pop(key, None)
        if known is False:
            return
        self._note_list_change()
        self._schedule(refresh=True)

    def structure_changed(self) -> None:
        self._note_path(None)
        self._note_list_change()
        self._schedule(refresh=True)

    def _schedule(self, *, refresh: bool = False, record: tuple[str, str] | None = None) -> None:
        with self._lock:
            if self._stopped or (not refresh and record is None):
                return
            self._pending_refresh = self._pending_refresh or refresh
            if record is not None:
                self._pending_records[record] = None
            if self._timer is not None:
                return
            self._timer = threading.Timer(self._debounce_sec, self.flush)
            self._timer.daemon = True
            self._timer.start()

    def flush(self) -> None:
        with self._lock:
            self._timer = None
            if self._stopped:
                return
            refresh = self._pending_refresh
            records = list(self._pending_records)
            self._pending_refresh = False
            self._pending_records = {}
        if refresh or records:
            self._on_flush(refresh, records)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            pending = self._timer
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
        if pending is not None and pending.ident is not None and pending is not threading.current_thread():
            pending.join()


class RecordWatch:
    def __init__(self, tracker: RecordChangeTracker) -> None:
        self.tracker = tracker
        self._observer: typing.Any = None
        self._handler: typing.Any = None
        self._event_types: typing.Any = None
        self._lock = threading.Lock()
        self._watches: dict[str, typing.Any] = {}
        self._recursive: set[str] = set()
        self._stopping = False

    def start(self) -> None:
        import watchdog.events

        watch = self

        class Handler(watchdog.events.FileSystemEventHandler):
            @typing.override
            def on_any_event(self, event: typing.Any) -> None:
                watch.handle(event)

        self._handler = Handler()
        self._event_types = watchdog.events
        self._observer = watch_observer.new_observer()
        try:
            self._schedule_roots()
            self._observer.start()
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        with self._lock:
            self._stopping = True
            self._watches.clear()
            self._recursive.clear()
        errors: list[BaseException] = []
        try:
            self.tracker.stop()
        except BaseException as error:  # noqa: BLE001  # 停止の失敗を集めてまとめて再送出する
            errors.append(error)
        observer = self._observer
        if observer is not None:
            observer_errors = watch_observer.stop_observer(observer)
            if not observer_errors:
                self._observer = None
            errors.extend(observer_errors)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("セッション記録の監視資源の回収に失敗した", errors)

    def _schedule_roots(self) -> None:
        with self._lock:
            if self._stopping:
                return
            ancestors: set[str] = set()
            for root, _engine in self.tracker.roots:
                key = str(root)
                if key in self._recursive:
                    continue
                if root.is_dir():
                    self._add_watch(key, recursive=True)
                    self._recursive.add(key)
                    continue
                ancestor = root.parent
                while not ancestor.is_dir() and ancestor != ancestor.parent:
                    ancestor = ancestor.parent
                if ancestor.is_dir():
                    self._add_watch(str(ancestor), recursive=False)
                    ancestors.add(str(ancestor))
            for path, watch in list(self._watches.items()):
                if watch.is_recursive or path in self._recursive or path in ancestors:
                    continue
                self._observer.unschedule(watch)
                del self._watches[path]

    def _add_watch(self, path: str, *, recursive: bool) -> None:
        existing = self._watches.get(path)
        if existing is not None:
            if not recursive or existing.is_recursive:
                return
            self._observer.unschedule(existing)
        try:
            self._watches[path] = self._observer.schedule(self._handler, path, recursive=recursive)
        except OSError:
            self._watches.pop(path, None)

    def _in_watched_root(self, path: pathlib.Path) -> bool:
        with self._lock:
            recursive = list(self._recursive)
        return any(path.is_relative_to(root) for root in recursive)

    def handle(self, event: typing.Any) -> None:
        events = self._event_types
        if isinstance(event, (events.FileOpenedEvent, events.FileClosedNoWriteEvent)):
            return
        if isinstance(event, events.EventsLostEvent):
            self._schedule_roots()
            self.tracker.structure_changed()
            return
        if event.is_directory:
            if isinstance(event, (events.DirCreatedEvent, events.DirMovedEvent)) and not self._in_watched_root(
                pathlib.Path(str(event.src_path))
            ):
                self._schedule_roots()
                self.tracker.structure_changed()
            return
        src = pathlib.Path(str(event.src_path))
        if isinstance(event, events.FileMovedEvent):
            self.tracker.record_removed(src)
            self.tracker.record_changed(pathlib.Path(str(event.dest_path)))
            return
        if isinstance(event, events.FileDeletedEvent):
            self.tracker.record_removed(src)
            return
        self.tracker.record_changed(src)
