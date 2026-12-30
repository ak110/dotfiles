import dataclasses
import datetime
import functools
import hashlib
import json
import os
import pathlib
import stat
import sys
import threading
import time
import typing
import zlib

from agent_toolkit._atk.wi import archive, entry_store, frontmatter
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi.layout import entry_state_from_metadata, iter_entry_paths
from agent_toolkit._common import file_times, wi_archive, wi_layout
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.next_action import ActionableError

_RESCAN_SECONDS = 30.0

CACHE_NAME = "wi-entry-index-v5.sqlite3"

_SAVE_INTERVAL_SEC = 60.0


def default_cache_path() -> pathlib.Path:
    return _state_paths.state_dir() / "serve" / CACHE_NAME


class _ParsedFile:
    __slots__ = (
        "_body_offset",
        "_lock",
        "_path",
        "_saved_text",
        "_stamp",
        "_text",
        "_text_folded",
        "derived",
        "frontmatter_broken",
        "kind",
        "metadata",
    )

    def __init__(
        self,
        path: str,
        stamp: tuple[int, int],
        *,
        metadata: dict[str, typing.Any],
        body_offset: int,
        kind: str | None,
        frontmatter_broken: bool,
        text: str | None = None,
        saved_text: typing.Callable[[], str | None] | None = None,
    ) -> None:
        self._path = path
        self._stamp = stamp
        self.metadata = metadata
        self._body_offset = body_offset
        self.kind = kind
        self.frontmatter_broken = frontmatter_broken
        self._saved_text = saved_text
        self._text = text
        self._text_folded: str | None = None
        self._lock = threading.Lock()
        self.derived: dict[str, typing.Any] = {}

    @property
    def text(self) -> str:
        if self._text is None:
            with self._lock:
                if self._text is None:
                    self._text = self._read()
        return self._text

    @property
    def text_folded(self) -> str:
        if self._text_folded is None:
            self._text_folded = self.text.casefold()
        return self._text_folded

    @property
    def body(self) -> str:
        return self.text[self._body_offset :]

    @property
    def body_offset(self) -> int:
        return self._body_offset

    def _read(self) -> str:
        if self._saved_text is not None and (saved := self._saved_text()) is not None:
            return saved
        try:
            text = pathlib.Path(self._path).read_text(encoding="utf-8")
            current = os.stat(self._path)
        except OSError, UnicodeDecodeError:
            return ""
        if (current.st_mtime_ns, current.st_size) != self._stamp:
            parsed = frontmatter.parse_frontmatter(text)
            body = parsed[1] if parsed is not None else text.removeprefix("\ufeff")
            self._body_offset = len(text) - len(body)
        return text


@dataclasses.dataclass(frozen=True)
class IndexedEntry:
    state: str
    path: pathlib.Path
    parsed: _ParsedFile
    updated_at: str

    @property
    def text(self) -> str:
        return self.parsed.text

    @property
    def text_folded(self) -> str:
        return self.parsed.text_folded

    @property
    def metadata(self) -> dict[str, typing.Any]:
        return self.parsed.metadata

    @property
    def body(self) -> str:
        return self.parsed.body

    @property
    def kind(self) -> str | None:
        return self.parsed.kind

    @property
    def derived(self) -> dict[str, typing.Any]:
        return self.parsed.derived


@dataclasses.dataclass(frozen=True)
class _CacheEntry:
    mtime_ns: int
    size: int
    parsed: _ParsedFile
    trusted: bool
    updated_at: str
    digest: str
    ctime_ns: int


def _entry_order(path: pathlib.Path) -> tuple[int, str]:
    parent = path.parent.name
    if parent in wi_constants.WI_STATES:
        return wi_constants.WI_STATES.index(parent) + 1, path.name
    return 0, os.path.normcase(os.fspath(path))


def _warning(path: pathlib.Path, state: str, reason: str, next_action: str) -> dict[str, str]:
    return {
        "state": state,
        "filename": path.name,
        "path": os.fspath(path),
        "reason": reason,
        "next_action": next_action,
    }


def _unreadable_next_action(path: pathlib.Path) -> str:
    return f"{path}が実在し、atk serveを実行するOSアカウントから読み取れる権限になっているかを確認する"


def _json_round_trips(metadata: dict[str, typing.Any]) -> bool:
    try:
        return json.loads(json.dumps(metadata, ensure_ascii=False)) == metadata
    except TypeError, ValueError:
        return False


@dataclasses.dataclass(frozen=True)
class CliScan:
    rows: list[IndexedEntry]
    warnings: list[dict[str, str]]
    paths: list[pathlib.Path]


def _file_info(path: pathlib.Path, real_directories: dict[str, str]) -> tuple[os.stat_result, str]:
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode):
        return path.stat(), str(path.resolve())
    directory, name = os.path.split(os.fspath(path))
    if directory not in real_directories:
        real_directories[directory] = os.path.realpath(directory)
    return info, os.path.join(real_directories[directory], name)


def _change_ns(path: pathlib.Path, info: os.stat_result) -> int | None:
    if sys.platform != "win32":
        return info.st_ctime_ns
    import ctypes  # noqa: PLC0415
    import msvcrt  # noqa: PLC0415

    # Windowsのctimeは作成時刻になりうるため、FILE_BASIC_INFOのChangeTimeでmtimeを戻した編集を見分ける。
    # pyfltr: allow-comment(外部制約)
    basic = (ctypes.c_int64 * 5)()
    try:
        with path.open("rb") as source:
            handle = ctypes.c_void_p(msvcrt.get_osfhandle(source.fileno()))
            if ctypes.windll.kernel32.GetFileInformationByHandleEx(handle, 0, basic, ctypes.sizeof(basic)) and basic[3]:
                return (basic[3] - 116444736000000000) * 100
    except OSError:
        return None
    return None


class EntryIndex:
    def __init__(
        self,
        private_notes: pathlib.Path,
        *,
        cache_path: pathlib.Path | None = None,
        use_saved_text: bool = False,
        save: bool = True,
    ) -> None:
        self._cli_paths: list[pathlib.Path] | None = None
        self._save = save
        self._use_saved_text = use_saved_text
        self._private_notes = private_notes
        self._store = entry_store.EntryStore(cache_path) if cache_path is not None else None
        self._saved = self._store.load() if self._store is not None else {}
        self._unsaved: dict[str, tuple[entry_store.SavedEntry, bytes | None]] = {}
        self._removed: set[str] = set()
        self._saved_at: float | None = None

        self._cache: dict[str, _CacheEntry] = {}
        self._lock = threading.Lock()
        self._tracking = False
        self._changed = True
        self._last_full: tuple[float, list[IndexedEntry], list[dict[str, str]]] | None = None

        self._pending: set[pathlib.Path] = set()

    @classmethod
    def scan_cli(cls, notes: pathlib.Path) -> CliScan:
        return cls(notes, cache_path=default_cache_path(), use_saved_text=True).scan_with_paths()

    def scan_with_paths(self) -> CliScan:
        paths: list[pathlib.Path] = []
        self._cli_paths = paths
        rows, warnings = self.scan(wi_constants.WI_STATES)
        return CliScan(rows, warnings, paths)

    def unchanged_metadata(self, path: pathlib.Path, real_directories: dict[str, str]) -> dict[str, typing.Any] | None:
        try:
            info, real_path = _file_info(path, real_directories)
        except OSError:
            return None
        saved = self._saved.get(real_path)
        if saved is None or not saved.has_text or saved.change_ns is None:
            return None
        if (info.st_mtime_ns, info.st_size, info.st_ctime_ns, _change_ns(path, info)) != (
            saved.mtime_ns,
            saved.size,
            saved.ctime_ns,
            saved.change_ns,
        ):
            return None
        return saved.metadata

    def enable_change_tracking(self) -> None:
        self._tracking = True

    def mark_changed(self, paths: tuple[pathlib.Path, ...] = ()) -> None:
        with self._lock:
            if paths:
                # Windowsの大小文字だけの改名では両方が等しい。後から届いた移動先の表記を残す。 pyfltr: allow-comment(外部制約)
                for path in paths:
                    self._pending.discard(path)
                    self._pending.add(path)
            else:
                self._changed = True

    def scan(
        self, states: typing.Iterable[str], *, stop: threading.Event | None = None
    ) -> tuple[list[IndexedEntry], list[dict[str, str]]]:
        selected = set(states)
        with self._lock:
            reusable = self._last_full
            if (
                self._tracking
                and not self._changed
                and reusable is not None
                and time.monotonic() - reusable[0] < _RESCAN_SECONDS
            ):
                if self._pending:
                    try:
                        reusable = self._refresh_pending_locked(reusable)
                    except ActionableError:
                        # 移動先の通知だけが先に届くと、既に消えた移動元と重複する。 pyfltr: allow-comment(判断の理由)
                        reusable = None
                    self._last_full = reusable
                if reusable is not None:
                    return [entry for entry in reusable[1] if entry.state in selected], list(reusable[2])

            self._changed = False
            started = time.monotonic()
            entries, warnings = self._scan_locked(stop)
            if stop is not None and stop.is_set():
                self._changed = True
                return [], []
            self._last_full = (started, entries, warnings)
            return [entry for entry in entries if entry.state in selected], list(warnings)

    def archived_records(self, states: set[str], live: typing.Iterable[IndexedEntry]) -> dict[str, wi_archive.Record]:
        if states.isdisjoint((wi_constants.WI_STATE_ADOPTED, wi_constants.WI_STATE_REJECTED)):
            return {}
        records = wi_archive.records(self._private_notes)
        for entry in live:
            if entry.path.name in records:
                if not entry.path.exists():
                    del records[entry.path.name]
                    continue
                raise ActionableError(
                    f"WIの現物と、Gitの履歴へ移したWIの台帳に同じ名前があります: {entry.path.name}",
                    next_action="private-notesを同期して現物と台帳の内容を確認してください",
                )
        return {name: record for name, record in records.items() if record.metadata["state"] in states}

    def archived_entries(self, records: dict[str, wi_archive.Record]) -> typing.Iterator[IndexedEntry]:
        if not records:
            return
        for name, text in archive.bodies(self._private_notes, records).items():
            record = records[name]
            path = self._private_notes / record.path
            parsed = frontmatter.parse_frontmatter(text)
            body = parsed[1] if parsed is not None else text.removeprefix("\ufeff")
            yield IndexedEntry(
                state=record.metadata["state"],
                path=path,
                parsed=_ParsedFile(
                    os.fspath(path),
                    (0, 0),
                    metadata=record.metadata,
                    body_offset=len(text) - len(body),
                    kind=record.metadata["type"],
                    frontmatter_broken=parsed is None,
                    text=text,
                ),
                updated_at=record.closed_at or "",
            )

    def _refresh_pending_locked(
        self, reusable: tuple[float, list[IndexedEntry], list[dict[str, str]]]
    ) -> tuple[float, list[IndexedEntry], list[dict[str, str]]]:
        pending = self._pending
        changed = {os.path.normcase(path) for path in pending}
        refreshed: dict[pathlib.Path, IndexedEntry] = {}
        warnings = [warning for warning in reusable[2] if os.path.normcase(warning["path"]) not in changed]
        scan_started_ns = time.time_ns()
        real_directories: dict[str, str] = {}
        still_pending: set[pathlib.Path] = set()
        for path in sorted(pending):
            indexed = self._index_path(path, self._cache, real_directories, scan_started_ns, warnings, still_pending)
            if indexed is None:
                continue
            real_path, cached, entry = indexed
            self._cache[real_path] = cached
            if entry is not None:
                refreshed[path] = entry

        entries = [
            refreshed.get(entry.path, entry) for entry in reusable[1] if entry.path not in pending or entry.path in refreshed
        ]
        listed = {entry.path for entry in entries}
        added = set(refreshed).difference(listed)
        if added or any(
            entry.path in refreshed and entry.path.name != refreshed[entry.path].path.name for entry in reusable[1]
        ):
            entries.extend(refreshed[path] for path in added)
            entries.sort(key=lambda entry: _entry_order(entry.path))
        fixed = {path for path in pending if path.parent.name not in wi_constants.WI_STATES}
        if fixed:
            names = {path.name for path in fixed}
            seen: set[str] = set()
            for entry in entries:
                if entry.path.name in names and entry.path.parent.name not in wi_constants.WI_STATES:
                    wi_layout.check_fixed_path(entry.path, seen)
            for warning in warnings:
                path = pathlib.Path(warning["path"])
                if path.name in names and path.parent.name not in wi_constants.WI_STATES:
                    wi_layout.check_fixed_path(path, seen)
        warnings.sort(key=lambda warning: _entry_order(pathlib.Path(warning["path"])))
        self._pending = still_pending
        return reusable[0], entries, warnings

    def _scan_locked(self, stop: threading.Event | None) -> tuple[list[IndexedEntry], list[dict[str, str]]]:
        result: list[IndexedEntry] = []
        warnings: list[dict[str, str]] = []

        scan_started_ns = time.time_ns()
        real_directories: dict[str, str] = {}
        previous_cache = self._cache
        next_cache: dict[str, _CacheEntry] = {}
        pending: set[pathlib.Path] = set()

        def unreadable(error: OSError) -> None:
            path = pathlib.Path(error.filename) if error.filename else self._private_notes
            warning = _warning(path, "unknown", "ディレクトリの項目を列挙できません", _unreadable_next_action(path))
            warning["unreadable_directory"] = path.relative_to(self._private_notes).as_posix()
            warnings.append(warning)

        for path in iter_entry_paths(self._private_notes, on_error=unreadable):
            if self._cli_paths is not None:
                self._cli_paths.append(path)
            if stop is not None and stop.is_set():
                return [], []
            indexed = self._index_path(path, previous_cache, real_directories, scan_started_ns, warnings, pending)
            if indexed is None and self._cli_paths is not None and path in pending:
                warnings.pop()
                pending.remove(path)
                indexed = self._index_path(path, previous_cache, real_directories, scan_started_ns, warnings, pending)
            if indexed is None:
                continue
            real_path, cached, entry = indexed
            next_cache[real_path] = cached
            if entry is not None:
                result.append(entry)
        self._cache = next_cache
        self._pending = pending
        if self._store is not None:
            for key in self._saved.keys() - next_cache.keys():
                del self._saved[key]
                self._unsaved.pop(key, None)
                self._removed.add(key)
            self._save_if_due()
        return result, warnings

    def _save_if_due(self) -> None:
        if self._store is None or not self._save or not (self._unsaved or self._removed):
            return
        if self._saved_at is not None and time.monotonic() - self._saved_at < _SAVE_INTERVAL_SEC:
            return
        self._saved_at = time.monotonic()
        if self._store.save(self._unsaved, self._removed):
            self._unsaved = {}
            self._removed = set()

    def _index_path(
        self,
        path: pathlib.Path,
        previous_cache: dict[str, _CacheEntry],
        real_directories: dict[str, str],
        scan_started_ns: int,
        warnings: list[dict[str, str]],
        pending: set[pathlib.Path],
    ) -> tuple[str, _CacheEntry, IndexedEntry | None] | None:
        state = "unknown"
        try:
            file_stat, real_path = _file_info(path, real_directories)
        except FileNotFoundError:
            return None
        except OSError:
            warnings.append(_warning(path, state, "ファイル情報を読み取れません", _unreadable_next_action(path)))
            return None
        cached = previous_cache.get(real_path)
        stamp = file_stat.st_mtime_ns, file_stat.st_size, file_stat.st_ctime_ns
        reusable = cached is not None and cached.trusted and (cached.mtime_ns, cached.size, cached.ctime_ns) == stamp
        saved = self._saved.get(real_path)
        if saved is not None and (
            (saved.frontmatter_broken and self._cli_paths is None) or (saved.mtime_ns, saved.size, saved.ctime_ns) != stamp
        ):
            saved = None
        text = None
        digest = None
        needs_change = self._use_saved_text or (not reusable and saved is None)
        change_ns = _change_ns(path, file_stat) if self._store is not None and needs_change else None
        verify = self._use_saved_text and (
            saved is None or change_ns is None or saved.change_ns != change_ns or not saved.has_text
        )
        if verify:
            reusable = False
            if self._cli_paths is not None:
                saved = None
        if not reusable and (saved is None or verify):
            try:
                text = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                return None
            except UnicodeDecodeError:
                warnings.append(
                    _warning(
                        path,
                        state,
                        "UTF-8として読み取れません",
                        f"{path}を別名で複製して元の内容を保全し、内容をUTF-8として保存し直す",
                    )
                )
                return None
            except OSError:
                warnings.append(_warning(path, state, "ファイルを読み取れません", _unreadable_next_action(path)))
                return None
            digest = hashlib.sha256(text.encode()).hexdigest()
        if not reusable and saved is not None and (digest is None or saved.digest == digest):
            cached = _CacheEntry(
                mtime_ns=file_stat.st_mtime_ns,
                size=file_stat.st_size,
                parsed=_ParsedFile(
                    os.fspath(path),
                    (file_stat.st_mtime_ns, file_stat.st_size),
                    metadata=saved.metadata,
                    body_offset=saved.body_offset,
                    kind=saved.kind,
                    frontmatter_broken=saved.frontmatter_broken,
                    text=text,
                    saved_text=functools.partial(self._store.text, real_path, saved.digest)
                    if self._store is not None and self._use_saved_text
                    else None,
                ),
                trusted=True,
                updated_at=datetime.datetime.fromtimestamp(file_stat.st_mtime).astimezone().isoformat(),
                digest=saved.digest,
                ctime_ns=file_stat.st_ctime_ns,
            )
        elif not reusable:
            assert text is not None and digest is not None
            parsed_frontmatter = frontmatter.parse_frontmatter(text)
            metadata = parsed_frontmatter[0] if parsed_frontmatter is not None else {}
            body = parsed_frontmatter[1] if parsed_frontmatter is not None else text.removeprefix("\ufeff")
            kind = wi_constants.normalized_wi_type(metadata.get("type"))
            parsed = _ParsedFile(
                os.fspath(path),
                (file_stat.st_mtime_ns, file_stat.st_size),
                metadata=metadata,
                body_offset=len(text) - len(body),
                kind=kind,
                frontmatter_broken=parsed_frontmatter is None,
                text=text,
            )
            cached = _CacheEntry(
                mtime_ns=file_stat.st_mtime_ns,
                size=file_stat.st_size,
                parsed=parsed,
                trusted=file_times.settled(file_stat.st_mtime_ns, read_started_ns=scan_started_ns),
                updated_at=datetime.datetime.fromtimestamp(file_stat.st_mtime).astimezone().isoformat(),
                digest=digest,
                ctime_ns=file_stat.st_ctime_ns,
            )

        if text is not None:
            assert cached is not None and digest is not None
            try:
                current_stat = path.stat()
            except FileNotFoundError:
                return None
            except OSError:
                warnings.append(_warning(path, state, "ファイル情報を読み取れません", _unreadable_next_action(path)))
                return None
            if (current_stat.st_mtime_ns, current_stat.st_size, current_stat.st_ctime_ns) != stamp or (
                change_ns is not None and _change_ns(path, current_stat) != change_ns
            ):
                warnings.append(_warning(path, state, "読み取り中にWIが更新されました", "一覧を再読み込みする"))
                pending.add(path)
                return None
            parsed = cached.parsed
            metadata = parsed.metadata
            if cached.trusted and self._save and self._store is not None and _json_round_trips(metadata):
                has_text = change_ns is not None and file_times.settled(change_ns, read_started_ns=scan_started_ns)
                entry = entry_store.SavedEntry(
                    mtime_ns=file_stat.st_mtime_ns,
                    size=file_stat.st_size,
                    metadata=metadata,
                    body_offset=parsed.body_offset,
                    kind=parsed.kind,
                    frontmatter_broken=parsed.frontmatter_broken,
                    digest=digest,
                    ctime_ns=file_stat.st_ctime_ns,
                    change_ns=change_ns,
                    has_text=has_text,
                )
                self._saved[real_path] = entry
                self._unsaved[real_path] = entry, zlib.compress(text.encode(), 1) if has_text else None
                self._removed.discard(real_path)
        assert cached is not None
        if not cached.trusted:
            pending.add(path)
        try:
            state = "inbox" if cached.parsed.frontmatter_broken else entry_state_from_metadata(path, cached.parsed.metadata)
        except ActionableError as error:
            warnings.append(_warning(path, state, str(error), error.next_action))
            return real_path, cached, None
        return (
            real_path,
            cached,
            IndexedEntry(state=state, path=path, parsed=cached.parsed, updated_at=cached.updated_at),
        )
