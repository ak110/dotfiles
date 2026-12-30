from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import sqlite3
import threading
import typing
import weakref
import zlib

from agent_toolkit._common import sqlite_sync
from agent_toolkit._common.atomic_file import atomic_write

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS entries(path TEXT PRIMARY KEY, record TEXT NOT NULL, checksum TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS texts(path TEXT PRIMARY KEY, digest TEXT NOT NULL, content BLOB NOT NULL)",
)
_LOCK_WAIT_SECONDS = 3.0


class SavedEntry(typing.NamedTuple):
    mtime_ns: int
    size: int
    metadata: dict[str, typing.Any]
    body_offset: int
    kind: str | None
    frontmatter_broken: bool
    digest: str
    ctime_ns: int
    change_ns: int | None
    has_text: bool


def _checksum(path: str, record: str) -> str:
    return hashlib.sha256(json.dumps([path, record]).encode()).hexdigest()


def _is_damaged(error: sqlite3.Error) -> bool:
    return (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}


class EntryStore:
    """読めない・書けない時は、保存がないものとして扱う。呼び出し側はWIのファイルを読むため、結果は変わらない。

    形を変える時は、古いバージョンのプロセスと同じファイルを奪い合わないよう、ファイル名の番号を上げる。
    pyfltr: allow-comment(判断の理由)
    """

    def __init__(self, path: pathlib.Path) -> None:
        self._path = path
        self._reader: sqlite3.Connection | None = None
        self._reader_lock = threading.Lock()
        self._unreadable = False

    def load(self) -> dict[str, SavedEntry]:
        try:
            with contextlib.closing(self._connect(create=False)) as connection:
                rows = connection.execute(
                    "SELECT path, record, checksum, path IN (SELECT path FROM texts) FROM entries"
                ).fetchall()
        except OSError, sqlite3.Error:
            return {}
        entries = {}
        for path, record, checksum, has_text in rows:
            # 一部が壊れたDBは、エラーを出さずに、列の型と違う値を返すことがある。 pyfltr: allow-comment(外部制約)
            if isinstance(path, str) and isinstance(record, str) and _checksum(path, record) == checksum:
                entry = SavedEntry(*json.loads(record))
                entries[path] = entry._replace(has_text=entry.has_text and bool(has_text))
        return entries

    def text(self, path: str, digest: str) -> str | None:
        try:
            with self._reader_lock:
                if self._unreadable:
                    return None
                if self._reader is None:
                    self._reader = self._connect(create=False)
                    weakref.finalize(self, self._reader.close)
                rows = self._reader.execute(
                    "SELECT content FROM texts WHERE path = ? AND digest = ?", (path, digest)
                ).fetchall()
            return zlib.decompress(rows[0][0]).decode() if rows and isinstance(rows[0][0], bytes) else None
        except zlib.error, UnicodeDecodeError:
            return None
        except OSError, sqlite3.Error:
            # 書く側が止まっていると、本文1件ごとに上限まで待つため、1度失敗したら後はWIのファイルから読む。
            # pyfltr: allow-comment(判断の理由)
            self._unreadable = True
            return None

    def save(self, changed: typing.Mapping[str, tuple[SavedEntry, bytes | None]], removed: typing.Iterable[str]) -> bool:
        records = []
        for path, (entry, _) in changed.items():
            record = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
            records.append((path, record, _checksum(path, record)))
        texts = [(path, entry.digest, content) for path, (entry, content) in changed.items() if content is not None]
        stale = [(path,) for path in (*removed, *(path for path, (_, content) in changed.items() if content is None))]
        gone = [(path,) for path in removed]
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600))
            try:
                self._write(records, texts, gone, stale)
            except sqlite3.DatabaseError as error:
                if not _is_damaged(error):
                    raise
                atomic_write(self._path, b"")
                self._write(records, texts, gone, stale)
        except OSError, sqlite3.Error:
            return False
        return True

    def _write(
        self,
        records: list[tuple[str, str, str]],
        texts: list[tuple[str, str, bytes]],
        gone: list[tuple[str]],
        stale: list[tuple[str]],
    ) -> None:
        with contextlib.closing(self._connect(create=True)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA:
                connection.execute(statement)
            connection.executemany("DELETE FROM entries WHERE path = ?", gone)
            connection.executemany("DELETE FROM texts WHERE path = ?", stale)
            connection.executemany("INSERT OR REPLACE INTO entries VALUES(?, ?, ?)", records)
            connection.executemany("INSERT OR REPLACE INTO texts VALUES(?, ?, ?)", texts)

    def _connect(self, *, create: bool) -> sqlite3.Connection:
        if not create and not self._path.exists():
            raise FileNotFoundError(self._path)
        connection = sqlite3.connect(self._path, timeout=_LOCK_WAIT_SECONDS, check_same_thread=False)
        try:
            sqlite_sync.configure_rebuildable(connection)
        except BaseException:
            connection.close()
            raise
        return connection
