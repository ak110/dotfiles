from __future__ import annotations

import contextlib
import os
import pathlib
import sqlite3
import time
from collections.abc import Generator

from agent_toolkit._common import file_times, json_file, sqlite_sync
from agent_toolkit._common.session_ids import valid_session_id


def _identity(info: os.stat_result) -> str:
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def _host(path: pathlib.Path) -> str | None:
    payload = json_file.read_object(path) or {}
    host = payload.get("host_session_id")
    return host if payload.get("version") == 1 and isinstance(host, str) and valid_session_id(host) else None


@contextlib.contextmanager
def _index(directory: pathlib.Path) -> Generator[sqlite3.Connection]:
    with contextlib.closing(sqlite3.connect(directory.with_name("host-writers.sqlite3"), timeout=0.1)) as db:
        sqlite_sync.configure(db)
        db.execute("CREATE TABLE IF NOT EXISTS writers(writer TEXT PRIMARY KEY, host TEXT, stamp TEXT)")
        db.execute("CREATE INDEX IF NOT EXISTS by_host ON writers(host)")
        db.execute("CREATE TABLE IF NOT EXISTS snapshot(stamp TEXT)")
        with db:
            yield db


def remember(path: pathlib.Path) -> None:
    """別のプロセスによるhosts内のJSONの置換を見落とさないよう、ディレクトリの更新時刻は一覧を確かめた時だけ記録する。
    pyfltr: allow-comment(判断の理由)
    """
    with contextlib.suppress(sqlite3.Error, OSError), _index(path.parent) as db:
        db.execute("BEGIN IMMEDIATE")
        stamp = _identity(path.stat())
        if host := _host(path):
            db.execute("INSERT OR REPLACE INTO writers VALUES(?, ?, ?)", (path.stem, host, stamp))


def _refresh(db: sqlite3.Connection, directory: pathlib.Path) -> None:
    db.execute("BEGIN IMMEDIATE")
    started = time.time_ns()
    before = directory.stat()
    saved = dict(db.execute("SELECT writer, stamp FROM writers"))
    db.execute("DELETE FROM snapshot")
    complete = True
    with os.scandir(directory) as entries:
        for entry in entries:
            writer, suffix = os.path.splitext(entry.name)
            if suffix != ".json" or not valid_session_id(writer):
                continue
            try:
                info = os.stat(entry.path)
            except FileNotFoundError:
                continue
            stamp = _identity(info)
            if saved.pop(writer, None) == stamp and file_times.settled(info.st_mtime_ns, read_started_ns=started):
                continue
            host = _host(pathlib.Path(entry.path))
            if host is None:
                complete = False
                db.execute("DELETE FROM writers WHERE writer=?", (writer,))
                continue
            db.execute("INSERT OR REPLACE INTO writers VALUES(?, ?, ?)", (writer, host, stamp))
    db.executemany("DELETE FROM writers WHERE writer=?", ((writer,) for writer in saved))
    if (
        complete
        and file_times.settled(before.st_mtime_ns, read_started_ns=started)
        and _identity(before) == _identity(directory.stat())
    ):
        db.execute("INSERT INTO snapshot VALUES(?)", (_identity(before),))


def writers(directory: pathlib.Path, host: str) -> list[str]:
    try:
        directory.stat()
    except FileNotFoundError:
        return []
    try:
        with _index(directory) as db:
            db.execute("BEGIN")
            if db.execute("SELECT stamp FROM snapshot").fetchone() != (_identity(directory.stat()),):
                db.rollback()
                _refresh(db, directory)
            candidates = [row[0] for row in db.execute("SELECT writer FROM writers WHERE host=?", (host,))]
    except sqlite3.Error:
        candidates = [path.stem for path in directory.iterdir() if path.suffix == ".json"]
    return [writer for writer in candidates if valid_session_id(writer) and _host(directory / f"{writer}.json") == host]
