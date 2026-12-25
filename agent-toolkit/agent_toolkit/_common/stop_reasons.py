"""表に残すのは、起動してみて初めて分かった停止（候補・モデル・接続の拒否）と、Claudeの週次枠の保護で断った期間
だけとする。
上限への到達・週次枠の保護・Codexの取り置きは、同じDBの観測と今の設定から`launch_admission.judge`が毎回計算する。
計算の結果も残すと、枠が戻った後も止まり続けるためである。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import datetime
import logging
import pathlib
import sqlite3
from collections.abc import Callable, Iterable
from typing import NamedTuple, TypedDict

from agent_toolkit._common import model_catalog, usage_observation

type Candidate = tuple[str, str | None, str | None]

RETENTION_SECONDS = 1800.0
_REJECTION_SECONDS = 86400.0
_BLOCK_KEPT_SECONDS = 7 * 86400.0

_CANDIDATE, _MODEL, _GUARD = "candidate", "model", "weekly_guard"
_CONNECTION, _WAIT = "connection", "connection_wait"
SUBSCRIPTION, PAYG = "subscription", "payg"
USAGE_LIMIT, CREDIT_SHORTAGE = "usage_limit", "api_credits"
_TABLE = """CREATE TABLE IF NOT EXISTS stop_reasons(
    kind TEXT NOT NULL,
    engine TEXT NOT NULL,
    model TEXT,
    effort TEXT,
    model_type TEXT,
    launch_kind TEXT,
    scope TEXT,
    reason TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    until REAL NOT NULL
)"""
_LOG = logging.getLogger("agent-toolkit.agents-server.status-file")


class Stop(NamedTuple):
    reason: str
    until: datetime.datetime
    recorded_at: datetime.datetime


class ConnectionStop(NamedTuple):
    """接続の区別は`scope`に、上限の種類は`reason`（`usage_limit:five_hour`）に置く。

    列を足すと、更新の前から動くプロセスが、列名を書かないINSERTで候補の拒否を記録できなくなるためである。
    pyfltr: allow-comment(判断の理由)
    """

    engine: str
    connection: str
    reason: str
    until: float
    recorded_at: float
    model: str | None = None
    effort: str | None = None
    waits: bool = False

    @property
    def usage_limited(self) -> bool:
        return self.reason.partition(":")[0] == USAGE_LIMIT

    @property
    def limit_type(self) -> str | None:
        return self.reason.partition(":")[2] or None if self.usage_limited else None

    def describe(self) -> str:
        kind = self.reason.partition(":")[0]
        payment = "従量課金の" if self.connection == PAYG else ""
        if kind == USAGE_LIMIT:
            return f"{payment}利用上限" + (f"（{self.limit_type}）" if self.limit_type else "")
        return f"{payment}残高不足" if kind == CREDIT_SHORTAGE else payment + self.reason

    def stops(self, candidate: Candidate, connection: str) -> bool:
        return self.waits or (
            self.engine == candidate[0]
            and self.connection == connection
            and (self.model is None or (self.model, self.effort) == candidate[1:])
        )


class Block(TypedDict):
    start: float
    end: float
    cause: str


def _rows(query: str, values: tuple[object, ...], state_root: pathlib.Path | None = None) -> list[sqlite3.Row]:
    try:
        with usage_observation.allocation_database(state_root or usage_observation.state_dir(), write=False) as db:
            if db is None or db.execute("SELECT 1 FROM sqlite_schema WHERE name='stop_reasons'").fetchone() is None:
                return []
            return db.execute(query, values).fetchall()
    except (OSError, ValueError) as error:
        _LOG.warning("停止理由を読めません: %s", error)
        return []


def _write(now: float, change: Callable[[sqlite3.Connection], None], state_root: pathlib.Path | None = None) -> None:
    try:
        with usage_observation.allocation_database(state_root or usage_observation.state_dir(), write=True) as db:
            assert db is not None
            db.execute(_TABLE)
            db.execute(
                "DELETE FROM stop_reasons WHERE until + CASE kind WHEN ? THEN ? ELSE 0 END <= ?",
                (_GUARD, _BLOCK_KEPT_SECONDS, now),
            )
            change(db)
    except (OSError, ValueError) as error:
        _LOG.warning("停止理由を記録できません: %s", error)


def load(
    model_type: str,
    launch_kind: str,
    *,
    now: datetime.datetime,
    state_root: pathlib.Path | None = None,
    include_scoped: bool = True,
) -> dict[Candidate, str]:
    stops = load_stops(model_type, launch_kind, now=now, state_root=state_root, include_scoped=include_scoped)
    return {candidate: stop.reason for candidate, stop in stops.items()}


def load_stops(
    model_type: str,
    launch_kind: str,
    *,
    now: datetime.datetime,
    state_root: pathlib.Path | None = None,
    include_scoped: bool = True,
) -> dict[Candidate, Stop]:
    rows = _rows(
        "SELECT * FROM stop_reasons WHERE kind IN (?, ?) AND model_type=? AND launch_kind=? AND until>? ORDER BY rowid",
        (_CANDIDATE, _MODEL, model_type, launch_kind, now.timestamp()),
        state_root,
    )
    return {
        (row["engine"], row["model"], row["effort"]): Stop(
            row["reason"],
            datetime.datetime.fromtimestamp(row["until"], datetime.UTC),
            datetime.datetime.fromtimestamp(row["recorded_at"], datetime.UTC),
        )
        for row in rows
        if row["kind"] == _CANDIDATE or include_scoped and row["scope"] == model_catalog.scope(row["engine"])
    }


def record(
    model_type: str,
    launch_kind: str,
    candidate: Candidate,
    reason: str,
    *,
    now: datetime.datetime,
    retain_until: datetime.datetime | None = None,
    scope: str | None = None,
    state_root: pathlib.Path | None = None,
) -> None:
    at = now.timestamp()
    until = at + (RETENTION_SECONDS if scope is None else _REJECTION_SECONDS)
    if scope is None and retain_until is not None and retain_until > now:
        until = retain_until.timestamp()

    def replace(db: sqlite3.Connection) -> None:
        if scope is None:
            _delete_candidate(db, model_type, launch_kind, candidate)
        else:
            db.execute("DELETE FROM stop_reasons WHERE kind=? AND scope=? AND model IS ?", (_MODEL, scope, candidate[1]))
        db.execute(
            "INSERT INTO stop_reasons VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (_CANDIDATE if scope is None else _MODEL, *candidate, model_type, launch_kind, scope, reason, at, until),
        )

    _write(at, replace, state_root)


def _delete_candidate(db: sqlite3.Connection, model_type: str, launch_kind: str, candidate: Candidate) -> None:
    db.execute(
        "DELETE FROM stop_reasons WHERE kind=? AND engine=? AND model IS ? AND effort IS ? AND model_type=? AND launch_kind=?",
        (_CANDIDATE, *candidate, model_type, launch_kind),
    )


def clear(
    model_type: str,
    launch_kind: str,
    candidate: Candidate,
    *,
    now: datetime.datetime,
    state_root: pathlib.Path | None = None,
) -> None:
    if candidate not in load(model_type, launch_kind, now=now, state_root=state_root):
        return
    _write(now.timestamp(), lambda db: _delete_candidate(db, model_type, launch_kind, candidate), state_root)


def connection_stops(model_type: str, *, now: float, state_root: pathlib.Path | None = None) -> list[ConnectionStop]:
    rows = _rows(
        "SELECT * FROM stop_reasons WHERE kind IN (?, ?) AND model_type=? AND until>? ORDER BY rowid",
        (_CONNECTION, _WAIT, model_type, now),
        state_root,
    )
    return [
        ConnectionStop(
            row["engine"],
            row["scope"],
            row["reason"],
            row["until"],
            row["recorded_at"],
            row["model"],
            row["effort"],
            row["kind"] == _WAIT,
        )
        for row in rows
    ]


def record_connection(model_type: str, stop: ConnectionStop, *, state_root: pathlib.Path | None = None) -> None:
    kind = _WAIT if stop.waits else _CONNECTION
    key = (kind, stop.engine, stop.connection, stop.model, stop.effort, model_type)

    def replace(db: sqlite3.Connection) -> None:
        replaced = db.execute(
            "DELETE FROM stop_reasons WHERE kind=? AND engine=? AND scope=? AND model IS ? AND effort IS ? AND model_type=?"
            " RETURNING until",
            key,
        ).fetchall()
        db.execute(
            "INSERT INTO stop_reasons(kind, engine, scope, model, effort, model_type, reason, recorded_at, until)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*key, stop.reason, stop.recorded_at, max([stop.until, *(row["until"] for row in replaced)])),
        )

    _write(stop.recorded_at, replace, state_root)


def clear_connections(
    model_type: str, engine: str | None, connections: Iterable[str], *, now: float, state_root: pathlib.Path | None = None
) -> None:
    chosen = set(connections)
    rows = connection_stops(model_type, now=now, state_root=state_root)
    if not any(stop.connection in chosen and engine in (None, stop.engine) for stop in rows):
        return

    def delete(db: sqlite3.Connection) -> None:
        db.executemany(
            "DELETE FROM stop_reasons WHERE kind IN (?, ?) AND model_type=? AND scope=? AND engine=COALESCE(?, engine)",
            [(_CONNECTION, _WAIT, model_type, connection, engine) for connection in chosen],
        )

    _write(now, delete, state_root)


def rejected_models(scope: str) -> set[str]:
    now = datetime.datetime.now(datetime.UTC).timestamp()
    rows = _rows("SELECT model FROM stop_reasons WHERE kind=? AND scope=? AND until>?", (_MODEL, scope, now))
    return {row["model"] for row in rows if row["model"] is not None}


def confirm_models(scope: str, models: model_catalog.Catalog, started: float) -> None:
    confirmed = rejected_models(scope).intersection(models)
    if not confirmed:
        return

    def delete(db: sqlite3.Connection) -> None:
        db.executemany(
            "DELETE FROM stop_reasons WHERE kind=? AND scope=? AND model=? AND recorded_at<?",
            [(_MODEL, scope, model, started) for model in confirmed],
        )

    _write(datetime.datetime.now(datetime.UTC).timestamp(), delete)


def record_guard_block(now: float, end: float, cause: str, *, state_root: pathlib.Path | None = None) -> None:
    current = _rows("SELECT 1 FROM stop_reasons WHERE kind=? AND recorded_at<=? AND until>=?", (_GUARD, now, end), state_root)
    if current:
        return

    def extend(db: sqlite3.Connection) -> None:
        extended = db.execute(
            "UPDATE stop_reasons SET until=MAX(until, ?) WHERE kind=? AND recorded_at<=? AND until>=?", (end, _GUARD, now, now)
        )
        if not extended.rowcount:
            db.execute(
                "INSERT INTO stop_reasons(kind, engine, reason, recorded_at, until) VALUES (?, 'claude', ?, ?, ?)",
                (_GUARD, cause, now, end),
            )

    _write(now, extend, state_root)


def guard_blocks(since: float, until: float, *, state_root: pathlib.Path | None = None) -> list[Block]:
    rows = _rows(
        "SELECT * FROM stop_reasons WHERE kind=? AND recorded_at<? AND until>? ORDER BY recorded_at",
        (_GUARD, until, since),
        state_root,
    )
    return [{"start": max(row["recorded_at"], since), "end": min(row["until"], until), "cause": row["reason"]} for row in rows]
