from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import sqlite3
import typing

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


def _failed_with(error: sqlite3.Error, *codes: int) -> bool:
    return (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF in codes


class EntryStore:
    """読めない・書けない時は、保存がないものとして扱う。呼び出し側はWIのファイルを読むため、結果は変わらない。

    形を変える時は、古いバージョンのプロセスと同じファイルを奪い合わないよう、ファイル名の番号を上げる。
    pyfltr: allow-comment(判断の理由)
    """

    def __init__(self, path: pathlib.Path) -> None:
        self._path = path
        self._damaged = False

    def load(
        self, *, with_texts: bool = False, textless_states: tuple[str, ...] = ()
    ) -> tuple[dict[str, SavedEntry], dict[str, bytes]]:
        """圧縮した本文も、使う側では同じ読み取りで取る。後から読むと、間の更新で、古い状態と新しい本文を組にする。
        pyfltr: allow-comment(判断の理由)
        """
        content = "content" if with_texts else "NULL"
        if with_texts and textless_states:
            marks = ", ".join("?" * len(textless_states))
            content = f"CASE WHEN json_extract(record, '$[2].state') IN ({marks}) THEN NULL ELSE content END"
        try:
            with contextlib.closing(self._connect(create=False)) as connection:
                rows = connection.execute(
                    f"SELECT path, record, checksum, digest, {content} FROM entries LEFT JOIN texts USING(path)",  # noqa: S608
                    textless_states if with_texts else (),
                ).fetchall()
        except (OSError, sqlite3.Error) as error:
            # 壊れた値の読み取りは、破損の番号が付かないエラーにもなる。 pyfltr: allow-comment(外部制約)
            self._damaged = isinstance(error, sqlite3.Error) and not _failed_with(
                error, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED
            )
            return {}, {}
        entries = {}
        texts = {}
        for path, record, checksum, digest, text in rows:
            # 一部が壊れたDBは、エラーを出さずに違う値を返すことも、その後の書き込みを受け付けることもある。
            # 書き足しても直らないため、1か所でも合わなければ、次の保存で全体を作り直す。 pyfltr: allow-comment(外部制約)
            if not (isinstance(path, str) and isinstance(record, str) and _checksum(path, record) == checksum):
                self._damaged = True
                return {}, {}
            entry = SavedEntry(*json.loads(record))
            loads_text = with_texts and entry.metadata.get("state") not in textless_states
            if entry.has_text and (digest != entry.digest or (loads_text and not isinstance(text, bytes))):
                self._damaged = True
                return {}, {}
            entries[path] = entry
            if entry.has_text and loads_text:
                texts[path] = text
        return entries, texts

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
            if self._damaged:
                atomic_write(self._path, b"")
            try:
                self._write(records, texts, gone, stale)
            except sqlite3.DatabaseError as error:
                if not _failed_with(error, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                    raise
                atomic_write(self._path, b"")
                self._write(records, texts, gone, stale)
        except OSError, sqlite3.Error:
            return False
        self._damaged = False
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
        connection = sqlite3.connect(self._path, timeout=_LOCK_WAIT_SECONDS)
        try:
            sqlite_sync.configure_rebuildable(connection)
        except BaseException:
            connection.close()
            raise
        return connection
