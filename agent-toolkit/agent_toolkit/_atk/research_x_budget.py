from __future__ import annotations

import contextlib
import datetime
import hashlib
import re
import socket
import sqlite3
import urllib.parse
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

_RESUME = (
    "週次調査の設定担当がDeveloper Consoleの現行請求周期・上限・累計消費と"
    "週次の実行ホスト・配分・未確定分・最大単価を照合し、--install-x-approvalで確かめた残額を登録する"
)


class BudgetError(Exception):
    pass


@contextlib.contextmanager
def _transaction(path: Path, *, install: bool = False) -> Generator[sqlite3.Connection]:
    mode = "rwc" if install else "rw"
    with contextlib.closing(sqlite3.connect(path.absolute().as_uri() + f"?mode={mode}", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def _time(value: str) -> float:
    result = datetime.datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("時差を指定する")
    return result.timestamp()


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def install(path: Path, values: dict[str, Any], token: str, *, now: datetime.datetime) -> int:
    try:
        start, end, expires = (_time(values[key]) for key in ("billing_start", "billing_end", "expires_at"))
        if values["host"] != socket.gethostname() or not start <= now.timestamp() < expires <= end:
            raise ValueError
        numbers = [
            values[key]
            for key in ("weekly_cap", "weekly_spent", "billing_cap", "billing_spent", "unconfirmed", "post_price", "user_price")
        ]
        if any(type(number) is not int or not 0 <= number <= 10**12 for number in numbers):
            raise ValueError
        cap, spent, billing_cap, billing_spent, unconfirmed, post_price, user_price = numbers
        if not post_price or not user_price or not token:
            raise ValueError
        prior_slot = values["uncertain_slot"]
        if prior_slot is not None and not re.fullmatch(r"research@\d{4}-\d{2}-\d{2}", prior_slot):
            raise ValueError
    except (KeyError, TypeError, ValueError) as error:
        raise BudgetError(f"週次Xの登録値が不足または不正。{_RESUME}") from error
    remaining = min(cap - spent, billing_cap - billing_spent) - unconfirmed
    if remaining <= 0:
        raise BudgetError("週次Xに追加で使える残額がない")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _transaction(path, install=True) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS approval (id INTEGER PRIMARY KEY CHECK (id = 1), "
                "host TEXT NOT NULL, key_hash TEXT NOT NULL, expires REAL NOT NULL, billing_end REAL NOT NULL, "
                "remaining INTEGER NOT NULL CHECK (remaining >= 0), post_price INTEGER NOT NULL, "
                "user_price INTEGER NOT NULL, prior_slot TEXT)"
            )
            db.execute("CREATE TABLE IF NOT EXISTS uncertain (slot TEXT, source TEXT, PRIMARY KEY (slot, source))")
            previous = db.execute("SELECT billing_end FROM approval WHERE id = 1").fetchone()
            if previous and start < previous[0]:
                raise BudgetError("同じ請求周期には週次Xの枠を上書きできない。既存の確保を維持する")
            db.execute(
                "INSERT OR REPLACE INTO approval VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)",
                (values["host"], _fingerprint(token), expires, end, remaining, post_price, user_price, prior_slot),
            )
            db.execute("DELETE FROM uncertain WHERE slot < ?", (f"research@{now.date() - datetime.timedelta(days=14)}",))
    except (OSError, sqlite3.Error) as error:
        raise BudgetError(f"週次Xの状態を更新できない。{_RESUME}") from error
    return remaining


def _request(url: str) -> tuple[str, bool, int]:
    parsed = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qs(parsed.query)
    allowed = {"query", "tweet.fields", "since_id", "start_time", "until_id", "max_results"}
    if parsed.scheme == "https" and parsed.netloc == "api.x.com" and not parsed.fragment:
        if re.fullmatch(r"/2/users/by/username/[A-Za-z0-9_]+", parsed.path) and not parsed.query:
            return parsed.path, True, 1
        if parsed.path == "/2/tweets/search/recent" or re.fullmatch(r"/2/users/\d+/tweets", parsed.path):
            limit = query.get("max_results", [""])[0]
            if (
                query.keys() <= allowed
                and all(len(values) == 1 for values in query.values())
                and re.fullmatch(r"[1-9][0-9]{0,2}", limit)
                and int(limit) <= 100
            ):
                return parsed.path + "?" + query.get("query", [""])[0], False, int(limit)
    raise BudgetError("週次Xの送信先か最大費用を確認できない。有料送信は行わない")


class Approval:
    def __init__(self, path: Path, slot: str, token: str, clock: Callable[[], datetime.datetime]) -> None:
        self._path, self._slot, self._clock = path, slot, clock
        self._key_hash = _fingerprint(token)
        self._host = socket.gethostname()

    def _current(self, db: sqlite3.Connection) -> tuple[int, int, int]:
        row = db.execute(
            "SELECT host, key_hash, expires, remaining, post_price, user_price, prior_slot FROM approval"
        ).fetchone()
        if row is None or row[:2] != (self._host, self._key_hash) or self._clock().timestamp() >= row[2]:
            raise BudgetError(f"週次Xの有効な承認・担当ホスト・認証の組を確認できない。{_RESUME}")
        if self._slot == row[6]:
            raise BudgetError("移行時に課金の有無が不明だった回のため、週次Xを自動再送しない")
        return row[3], row[4], row[5]

    def require_current(self) -> None:
        try:
            with _transaction(self._path) as db:
                self._current(db)
        except sqlite3.Error as error:
            raise BudgetError(f"週次Xの承認残額を確認できない。{_RESUME}") from error

    def reserve(self, url: str) -> str:
        source, user_lookup, count = _request(url)
        source = _fingerprint(source)
        try:
            with _transaction(self._path) as db:
                remaining, post_price, user_price = self._current(db)
                if db.execute("SELECT 1 FROM uncertain WHERE slot = ? AND source = ?", (self._slot, source)).fetchone():
                    raise BudgetError("同じ回に課金の有無が不明な送信があるため、週次Xを自動再送しない")
                maximum = count * (user_price if user_lookup else post_price)
                if maximum > remaining:
                    raise BudgetError("週次Xの承認残額では今回の最大費用を確保できない。有料送信は行わない")
                db.execute("UPDATE approval SET remaining = remaining - ? WHERE id = 1", (maximum,))
                db.execute("INSERT INTO uncertain VALUES (?, ?)", (self._slot, source))
        except sqlite3.Error as error:
            raise BudgetError(f"週次Xの承認残額を確保できない。{_RESUME}") from error
        return source

    def received(self, source: str) -> None:
        try:
            with _transaction(self._path) as db:
                db.execute("DELETE FROM uncertain WHERE slot = ? AND source = ?", (self._slot, source))
        except sqlite3.Error:
            # 応答は利用できる。記録を消せなければ、同じ回の再送を止めたままにする。  pyfltr: allow-comment
            pass
