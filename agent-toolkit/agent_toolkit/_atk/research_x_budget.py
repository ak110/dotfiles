from __future__ import annotations

import contextlib
import datetime
import hashlib
import os
import re
import socket
import sqlite3
import urllib.parse
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any, Literal, NamedTuple

from agent_toolkit._atk import weekly_schedule
from agent_toolkit._common import private_directory
from agent_toolkit._common.rejection import Check

_RESUME = (
    "週次調査の設定担当がDeveloper Consoleの現行請求周期・上限・累計消費と"
    "週次の実行ホスト・配分・未確定分・最大単価を照合し、--preview-x-approvalで残額を確認して登録する"
)
_WHOLE_SLOT = "*"
_BALANCE_CHANGED = "事前照合した週次Xの残額と一致しない。登録せず再度--preview-x-approvalで確かめる"


class BudgetError(Exception):
    pass


class Balance(NamedTuple):
    remaining: int
    has_previous_approval: bool


@contextlib.contextmanager
def _transaction(path: Path, *, mode: Literal["ro", "rw", "rwc"] = "rw") -> Generator[sqlite3.Connection]:
    with contextlib.closing(sqlite3.connect(path.absolute().as_uri() + f"?mode={mode}", uri=True)) as db, db:
        db.execute("BEGIN" if mode == "ro" else "BEGIN IMMEDIATE")
        yield db


def _time(value: str) -> float:
    result = datetime.datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError(Check.MISTAKE.explain("時差を指定する"))
    return result.timestamp()


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _create_approval_schema(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS approval (id INTEGER PRIMARY KEY CHECK (id = 1), "
        "host TEXT NOT NULL, key_hash TEXT NOT NULL, expires REAL NOT NULL, "
        "billing_start REAL NOT NULL, billing_end REAL NOT NULL, "
        "remaining INTEGER NOT NULL CHECK (remaining >= 0), post_price INTEGER NOT NULL, "
        "user_price INTEGER NOT NULL, accounted_weekly INTEGER NOT NULL, accounted_billing INTEGER NOT NULL)"
    )
    db.execute("CREATE TABLE IF NOT EXISTS uncertain (slot TEXT, source TEXT, PRIMARY KEY (slot, source))")
    db.execute("CREATE TABLE IF NOT EXISTS used_approvals (approval_id TEXT PRIMARY KEY)")


def _publish_initial_schema(path: Path) -> None:
    if path.exists():
        return
    with private_directory.temporary(path.parent, f".{path.name}.") as directory:
        temporary = directory / path.name
        with _transaction(temporary, mode="rwc") as db:
            _create_approval_schema(db)
        with contextlib.suppress(FileExistsError):
            os.link(temporary, path)


@contextlib.contextmanager
def _approval_db(path: Path, *, preview: bool) -> Generator[sqlite3.Connection | None]:
    if preview:
        try:
            path.stat()
        except FileNotFoundError:
            yield None
            return
        with _transaction(path, mode="ro") as db:
            yield db
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    _publish_initial_schema(path)
    with _transaction(path) as db:
        _create_approval_schema(db)
        yield db


def preview(path: Path, values: dict[str, Any], token: str, *, now: datetime.datetime) -> Balance:
    return _configure(path, values, token, now=now, preview=True)


def install(path: Path, values: dict[str, Any], token: str, *, now: datetime.datetime, expected: int | None = None) -> int:
    if expected is not None and preview(path, values, token, now=now).remaining != expected:
        raise BudgetError(Check.AUTHORITY.explain(_BALANCE_CHANGED))
    return _configure(path, values, token, now=now, preview=False, expected=expected).remaining


def _configure(
    path: Path,
    values: dict[str, Any],
    token: str,
    *,
    now: datetime.datetime,
    preview: bool,
    expected: int | None = None,
) -> Balance:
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
        approval_id = values["approval_id"]
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", approval_id):
            raise ValueError
        prior_slot = values["uncertain_slot"]
        if prior_slot is not None and weekly_schedule.parse_slot_id(prior_slot)[0] != "research":
            raise ValueError
    except (KeyError, TypeError, ValueError) as error:
        raise BudgetError(Check.AUTHORITY.explain(f"週次Xの登録値が不足または不正。{_RESUME}")) from error
    accounted_weekly = spent + unconfirmed
    accounted_billing = billing_spent + unconfirmed
    try:
        with _approval_db(path, preview=preview) as db:
            if db is not None and db.execute("SELECT 1 FROM used_approvals WHERE approval_id = ?", (approval_id,)).fetchone():
                raise BudgetError(Check.AUTHORITY.explain("同じ承認の枠は上書きできない。残額が足りなければ次の承認を待つ"))
            previous = None
            if db is not None:
                previous = db.execute(
                    "SELECT billing_start, billing_end, expires, accounted_weekly, accounted_billing FROM approval WHERE id = 1"
                ).fetchone()
            if previous is not None:
                old_start, old_end, old_expires, old_weekly, old_billing = previous
                if now.timestamp() < old_expires:
                    raise BudgetError(
                        Check.AUTHORITY.explain("有効な週次Xの枠が残っている。既存枠の期限が過ぎてから新しい承認を登録する")
                    )
                if (start, end) == (old_start, old_end):
                    accounted_weekly = max(accounted_weekly, old_weekly)
                    accounted_billing = max(accounted_billing, old_billing)
                elif start < old_end:
                    raise BudgetError(
                        Check.AUTHORITY.explain("請求周期が以前の登録と重なる。Developer Consoleで開始・終了を確かめ直す")
                    )
            remaining = min(cap - accounted_weekly, billing_cap - accounted_billing)
            if remaining <= 0:
                raise BudgetError(
                    Check.AUTHORITY.explain(
                        "週次Xに追加で使える残額がない。請求と承認の範囲を確かめ、残額がなければ次の承認を待つ"
                    )
                )
            balance = Balance(remaining, previous is not None)
            if preview or db is None:
                return balance
            if expected is not None and expected != remaining:
                raise BudgetError(Check.AUTHORITY.explain(_BALANCE_CHANGED))
            db.execute(
                "INSERT OR REPLACE INTO approval VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    values["host"],
                    _fingerprint(token),
                    expires,
                    start,
                    end,
                    remaining,
                    post_price,
                    user_price,
                    accounted_weekly,
                    accounted_billing,
                ),
            )
            db.execute("INSERT INTO used_approvals VALUES (?)", (approval_id,))
            if prior_slot is not None:
                db.execute("INSERT OR IGNORE INTO uncertain VALUES (?, ?)", (prior_slot, _WHOLE_SLOT))
    except (OSError, sqlite3.Error) as error:
        raise BudgetError(
            f"週次Xの既存枠を確認または更新できない。有料送信を止めたまま状態の所在を確かめる。{_RESUME}"
        ) from error
    return balance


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
    raise BudgetError(Check.AUTHORITY.explain("週次Xの送信先か最大費用を確認できない。有料送信は行わない"))


class Approval:
    def __init__(self, path: Path, slot: str, token: str, clock: Callable[[], datetime.datetime]) -> None:
        self._path, self._slot, self._clock = path, slot, clock
        self._key_hash = _fingerprint(token)
        self._host = socket.gethostname()

    def _current(self, db: sqlite3.Connection) -> tuple[int, int, int]:
        row = db.execute("SELECT host, key_hash, expires, remaining, post_price, user_price FROM approval").fetchone()
        if row is None or row[:2] != (self._host, self._key_hash) or self._clock().timestamp() >= row[2]:
            raise BudgetError(Check.AUTHORITY.explain(f"週次Xの有効な承認・担当ホスト・認証の組を確認できない。{_RESUME}"))
        if db.execute("SELECT 1 FROM uncertain WHERE slot = ? AND source = ?", (self._slot, _WHOLE_SLOT)).fetchone():
            raise BudgetError(Check.AUTHORITY.explain("移行時に課金の有無が不明だった回のため、週次Xを自動再送しない"))
        return row[3], row[4], row[5]

    def require_current(self) -> None:
        try:
            with _transaction(self._path) as db:
                self._current(db)
        except sqlite3.Error as error:
            raise BudgetError(Check.AUTHORITY.explain(f"週次Xの承認残額を確認できない。{_RESUME}")) from error

    def reserve(self, url: str) -> str:
        source, user_lookup, count = _request(url)
        source = _fingerprint(source)
        try:
            with _transaction(self._path) as db:
                remaining, post_price, user_price = self._current(db)
                if db.execute("SELECT 1 FROM uncertain WHERE slot = ? AND source = ?", (self._slot, source)).fetchone():
                    raise BudgetError(
                        Check.AUTHORITY.explain("同じ回に課金の有無が不明な送信があるため、週次Xを自動再送しない")
                    )
                maximum = count * (user_price if user_lookup else post_price)
                if maximum > remaining:
                    raise BudgetError(
                        Check.AUTHORITY.explain("週次Xの承認残額では今回の最大費用を確保できない。有料送信は行わない")
                    )
                db.execute(
                    "UPDATE approval SET remaining = remaining - ?, accounted_weekly = accounted_weekly + ?, "
                    "accounted_billing = accounted_billing + ? WHERE id = 1",
                    (maximum, maximum, maximum),
                )
                db.execute("INSERT INTO uncertain VALUES (?, ?)", (self._slot, source))
        except sqlite3.Error as error:
            raise BudgetError(Check.AUTHORITY.explain(f"週次Xの承認残額を確保できない。{_RESUME}")) from error
        return source

    def received(self, source: str) -> None:
        try:
            with _transaction(self._path) as db:
                db.execute("DELETE FROM uncertain WHERE slot = ? AND source = ?", (self._slot, source))
        except sqlite3.Error:
            # 応答は利用できる。記録を消せなければ、同じ回の再送を止めたままにする。  pyfltr: allow-comment
            pass
