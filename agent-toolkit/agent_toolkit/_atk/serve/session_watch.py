import dataclasses
import functools
import json
import logging
import math
import os
import pathlib
import threading
import time
import typing

from agent_toolkit._atk import session_record_format, session_scan
from agent_toolkit._atk.session_record_format import CODEX_ROLLOUT_PREFIX, RECORD_SUFFIX
from agent_toolkit._common import file_times, session_parents
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.session_record_paths import codex_record_roots
lazy from agent_toolkit._common import root_watches, watch_observer

logger = logging.getLogger(__name__)

_CLAUDE_META_SUFFIX = ".meta.json"

DEFAULT_DEBOUNCE_SEC = 0.5


REFRESH_TYPE = "refresh"
RECORD_TYPE = "record"


@dataclasses.dataclass(frozen=True)
class _IndexedRecord:
    mtime_ns: int
    size: int
    trusted: bool
    fields: session_scan.SummaryFields
    labels: dict[str, str]
    delegated_ids: frozenset[str]


@dataclasses.dataclass(frozen=True)
class CollectedRecord:
    path: str
    engine: str
    session_id: str
    subagent_parent_path: str | None
    fields: session_scan.SummaryFields
    stat: os.stat_result | OSError

    @functools.cached_property
    def parent_source(self) -> session_parents.ParentSource:
        return session_parents.ParentSource(self.path, self.engine, self.session_id, self.subagent_parent_path, self.fields[3])


class _Record(typing.Protocol):
    @property
    def path(self) -> str: ...


class RecordGroups[T: _Record]:
    """記録の一覧を、変更の通知のあった会話だけを読み直して保つ。

    ひとまとまりは、親の会話とその下のサブエージェントか、Codexの記録（保管と解除で移るため、鍵はファイル名）。
    全件の列挙は、通知の取りこぼしを直す間隔と、変わった記録を限れない時だけ行う。`refresh`の呼び出しは1つずつ行う。
    pyfltr: allow-comment(判断の理由)
    """

    def __init__(
        self,
        read_claude: typing.Callable[[pathlib.Path], list[T]],
        read_codex: typing.Callable[[pathlib.Path], T],
        *,
        before_full: typing.Callable[[], None] = lambda: None,
    ) -> None:
        self._read_claude = read_claude
        self._read_codex = read_codex
        self._before_full = before_full
        self._groups: dict[str, list[T]] = {}
        self._source: tuple[RecordChangeTracker | None, pathlib.Path, pathlib.Path] | None = None
        self.listed_at = -math.inf

    def records(self) -> typing.Iterator[T]:
        return (record for group in self._groups.values() for record in group)

    def refresh(
        self,
        claude_home: pathlib.Path,
        codex_home: pathlib.Path,
        tracker: RecordChangeTracker | None,
        *,
        full_every: float,
        check: typing.Callable[[], None] = lambda: None,
    ) -> list[T]:
        """読み直した記録を返す。 pyfltr: allow-comment(判断の理由)"""
        # 途中で失敗した次の回は、全件を列挙する。 pyfltr: allow-comment(判断の理由)
        previous, self._source = self._source, None
        # 読んでいる間の変更を次の回へ残すため、記録を読む前に取り出す。 pyfltr: allow-comment(判断の理由)
        changed = tracker.take_changed_paths(self) if tracker is not None else None
        now = time.monotonic()
        source = (tracker, claude_home, codex_home)
        read: list[T] = []
        if previous != source or changed is None or now - self.listed_at >= full_every:
            self._before_full()
            groups: dict[str, list[T]] = {}
            for path in session_record_format.claude_session_records(claude_home):
                check()
                groups[str(path)] = self._read_claude(path)
            for path in session_record_format.codex_session_records(codex_home):
                check()
                groups.setdefault(path.name, []).append(self._read_codex(path))
            self._groups, self.listed_at = groups, now
            read.extend(self.records())
        else:
            for key, paths in self._changed_groups(claude_home, codex_home, changed).items():
                check()
                group = (
                    [self._read_codex(path) for path in paths]
                    if key.startswith(CODEX_ROLLOUT_PREFIX)
                    else [record for path in paths for record in self._read_claude(path)]
                )
                if group:
                    self._groups[key] = group
                    read.extend(group)
                else:
                    self._groups.pop(key, None)
        self._source = source
        return read

    def _changed_groups(
        self, claude_home: pathlib.Path, codex_home: pathlib.Path, changed: frozenset[pathlib.Path]
    ) -> dict[str, list[pathlib.Path]]:
        """対象にする置き場所は、全件を列挙する`claude_session_records`と`codex_session_records`にそろえる。
        pyfltr: allow-comment(連動先)
        """
        projects = claude_home / "projects"
        sessions, archive = codex_record_roots(codex_home)
        groups: dict[str, set[pathlib.Path]] = {}
        for path in changed:
            if path.is_relative_to(projects):
                project, *below = path.relative_to(projects).parts
                if below:
                    main = projects / project / (below[0] if len(below) == 1 else f"{below[0]}{RECORD_SUFFIX}")
                    if main.name.endswith(RECORD_SUFFIX):
                        groups[str(main)] = {main}
            elif path.parent == archive or path.is_relative_to(sessions) and len(path.relative_to(sessions).parts) == 4:
                # 保管と解除の移動元と移動先の通知は、別々に届く。 pyfltr: allow-comment(外部制約)
                known = (pathlib.Path(record.path) for record in self._groups.get(path.name, []))
                groups.setdefault(path.name, set(known)).add(path)
        return {key: sorted(path for path in paths if path.is_file()) for key, paths in groups.items()}


class RecordSummaryIndex:
    """固定の上限を置くと、巡回する記録数が上限を超えた時点でLRUが全件を順に破棄し、再利用が止まる。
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
        self._groups = RecordGroups(self._claude_group, self._codex_record, before_full=self.begin_scan)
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

    @property
    def listed_at(self) -> float:
        return self._groups.listed_at

    def collect(
        self,
        claude_home: pathlib.Path,
        codex_home: pathlib.Path,
        tracker: RecordChangeTracker | None = None,
        *,
        full_every: float,
        check: typing.Callable[[], None] = lambda: None,
    ) -> list[CollectedRecord]:
        prime = tracker.begin_listing() if tracker is not None else None
        read = self._groups.refresh(claude_home, codex_home, tracker, full_every=full_every, check=check)
        if prime is not None:
            for record in read:
                if record.fields[2] is not None:
                    prime(record.path, record.fields[2])
        # 列挙の順はOS次第なので、部分の読み直しでも全件の列挙でも、同じ開始時刻の並びと親の選び方をそろえる。
        # pyfltr: allow-comment(判断の理由)
        return sorted(self._groups.records(), key=lambda record: record.path)

    def _claude_group(self, path: pathlib.Path) -> list[CollectedRecord]:
        group = [CollectedRecord(str(path), "claude", path.stem, None, *self.summary(path, "claude"))]
        for agent_id, child, parent in session_record_format.claude_subagent_records(path):
            group.append(CollectedRecord(str(child), "claude", agent_id, parent, *self.summary(child, "claude")))
        return group

    def _codex_record(self, path: pathlib.Path) -> CollectedRecord:
        session_id = session_record_format.codex_session_id(path)
        return CollectedRecord(str(path), "codex", session_id, None, *self.summary(path, "codex"))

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
            trusted=file_times.settled(st.st_mtime_ns, read_started_ns=analysis_started_ns),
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

    def delegated_ids(self, path: str, engine: str) -> frozenset[str]:
        with self._lock:
            cached = self._records.get(path)
        if cached is not None:
            return cached.delegated_ids
        return session_scan.scan_record(pathlib.Path(path), engine).delegated_ids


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
        self._changed_paths: dict[RecordGroups[typing.Any], set[pathlib.Path] | None] = {}

    def take_list_changes(self) -> tuple[bool, frozenset[str]]:
        with self._lock:
            invalid = self._list_invalid
            appended = frozenset(self._list_appended)
            self._list_invalid = False
            self._list_appended = set()
        return invalid, appended

    def take_changed_paths(self, reader: RecordGroups[typing.Any]) -> frozenset[pathlib.Path] | None:
        """`None`は、どの記録が変わったかを限れないことを示す。読み手ごとに、前に取り出した後の分を返す。
        pyfltr: allow-comment(判断の理由)
        """
        with self._lock:
            changed = self._changed_paths.get(reader)
            self._changed_paths[reader] = set()
        return None if changed is None else frozenset(changed)

    def _note_changed_path(self, path: pathlib.Path) -> None:
        with self._lock:
            for changed in self._changed_paths.values():
                if changed is not None:
                    changed.add(path)

    def directory_removed(self) -> None:
        """監視の外へ移したディレクトリの下の記録には、削除の通知が来ない。 pyfltr: allow-comment(外部制約)"""
        with self._lock:
            self._changed_paths = dict.fromkeys(self._changed_paths)

    def _note_list_change(self, appended: str | None = None) -> None:
        with self._lock:
            if appended is None:
                self._list_invalid = True
            else:
                self._list_appended.add(appended)

    def begin_listing(self) -> typing.Callable[[str, bool], None]:
        # 保存先の入れ替えをまたぐ走査の結果は、入れ替え前の表だけに反映する。 pyfltr: allow-comment(判断の理由)
        with self._lock:
            table = self._listed

        def prime(path: str, listed: bool) -> None:
            with self._lock:
                table[path] = listed

        return prime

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
        self._note_changed_path(path)
        if not path.name.endswith(RECORD_SUFFIX):
            self._note_list_change()
            self._schedule(refresh=True)
            return
        key = str(path)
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
            # Windowsでは、ディレクトリの削除もファイルの削除として届く。 pyfltr: allow-comment(外部制約)
            if not path.suffix:
                self.directory_removed()
            return
        self._note_changed_path(path)
        key = str(path)
        with self._lock:
            known = self._listed.pop(key, None)
        if known is False:
            return
        self._note_list_change()
        self._schedule(refresh=True)

    def structure_changed(self) -> None:
        with self._lock:
            self._listed = {}
            self._list_invalid = True
            self._list_appended.clear()
            self._changed_paths = dict.fromkeys(self._changed_paths)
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
        self._watches: root_watches.RootWatches | None = None

    def start(self) -> None:
        import watchdog.events

        tracker = self.tracker

        class Handler(watchdog.events.FileSystemEventHandler):
            @typing.override
            def on_any_event(self, event: watchdog.events.FileSystemEvent) -> None:
                if event.is_directory:
                    if isinstance(event, watchdog.events.DirDeletedEvent | watchdog.events.DirMovedEvent):
                        tracker.directory_removed()
                    return
                src = pathlib.Path(str(event.src_path))
                if isinstance(event, watchdog.events.FileMovedEvent):
                    tracker.record_removed(src)
                    tracker.record_changed(pathlib.Path(str(event.dest_path)))
                elif isinstance(event, watchdog.events.FileDeletedEvent):
                    tracker.record_removed(src)
                else:
                    tracker.record_changed(src)

        def changed() -> None:
            for path, error in watches.failures().items():
                logger.warning("セッション記録の監視を次の保存先の確認時に再試行します: %s: %s", path, error)
            tracker.structure_changed()

        watches = root_watches.RootWatches({root: Handler() for root, _ in tracker.roots}, changed)
        polling: list[OSError] = []
        try:
            watch_observer.start_observer(watches.attach, on_fallback=polling.append)
            self._watches = watches
            if polling:
                logger.warning("%s", watch_observer.fallback_message(polling[0], restart="`atk serve`"))
            watches.recheck()
        except BaseException:
            self.stop()
            raise

    def stop(self) -> None:
        errors: list[BaseException] = []
        try:
            self.tracker.stop()
        except BaseException as error:  # noqa: BLE001  # 停止の失敗を集めてまとめて再送出する
            errors.append(error)
        if self._watches is not None:
            observer_errors = self._watches.stop()
            if not observer_errors:
                self._watches = None
            errors.extend(observer_errors)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("セッション記録の監視資源の回収に失敗した", errors)
