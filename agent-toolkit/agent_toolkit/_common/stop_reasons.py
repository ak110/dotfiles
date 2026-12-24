"""起動の候補を止めた理由と解除の期限を、利用枠のDBの表`stop_reasons`へ1件ずつ残す。  pyfltr: allow-comment

表に残すのは、起動してみて初めて分かった停止（候補の拒否・モデルの拒否）と、Claudeの週次枠の保護で断った期間だけとする。
上限への到達・週次枠の保護・Codexの取り置きは、同じDBの観測と今の設定から`launch_admission.judge`が毎回計算する。
計算の結果も残すと、枠が戻った後も止まり続けるためである。
起動して分かった上限到達の行も、後の観測が枠の回復を示せば止める理由にしない（`candidate_exclusions.current_stops`）。
候補の記録は起動の種類（`launch_kind`）ごとに分け、種類をまたいで共有しない。
"""

from __future__ import annotations

import datetime
import logging
import pathlib
import sqlite3
from collections.abc import Callable
from typing import NamedTuple, TypedDict

from agent_toolkit._common import model_catalog, usage_observation

type Candidate = tuple[str, str | None, str | None]

RETENTION_SECONDS = 1800.0
"""解除の時刻が分からない停止を保つ秒数。

上限の回復を検知する遅れと、枯渇した候補を先頭から試す待機の発生頻度との兼ね合いで選んだ値である。  pyfltr: allow-comment
"""
_REJECTION_SECONDS = 86400.0
_BLOCK_KEPT_SECONDS = 7 * 86400.0
"""週次枠の保護で断った期間を、効率の点検が読むために残す秒数。  pyfltr: allow-comment"""

_CANDIDATE, _MODEL, _GUARD = "candidate", "model", "weekly_guard"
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


class Block(TypedDict):
    start: float
    end: float
    cause: str


def _rows(query: str, values: tuple[object, ...], state_root: pathlib.Path | None = None) -> list[sqlite3.Row]:
    """読めない時は停止の記録がないものとして扱い、起動を止めない。  pyfltr: allow-comment"""
    try:
        with usage_observation.allocation_database(state_root or usage_observation.state_dir(), write=False) as db:
            if db is None or db.execute("SELECT 1 FROM sqlite_schema WHERE name='stop_reasons'").fetchone() is None:
                return []
            return db.execute(query, values).fetchall()
    except (OSError, ValueError) as error:
        _LOG.warning("停止理由を読めません: %s", error)
        return []


def _write(now: float, change: Callable[[sqlite3.Connection], None], state_root: pathlib.Path | None = None) -> None:
    """書けない時は記録をあきらめ、起動とモデル一覧の取得を失敗させない。  pyfltr: allow-comment"""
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
    """工程と起動の種類の候補のうち、今も止まっているものの理由を返す。  pyfltr: allow-comment"""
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
    """`load`の理由に、解除の期限と記録した時刻を添える。  pyfltr: allow-comment"""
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
    """候補の停止を残す。`scope`を渡すと、その接続でのモデルの拒否として残す。  pyfltr: allow-comment"""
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


def rejected_models(scope: str) -> set[str]:
    now = datetime.datetime.now(datetime.UTC).timestamp()
    rows = _rows("SELECT model FROM stop_reasons WHERE kind=? AND scope=? AND until>?", (_MODEL, scope, now))
    return {row["model"] for row in rows if row["model"] is not None}


def confirm_models(scope: str, models: model_catalog.Catalog, started: float) -> None:
    """`started`以後に取った一覧にあるモデルの、それより前の拒否を消す。  pyfltr: allow-comment"""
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
    """週次枠の保護でClaudeの起動を断った期間を残す。続く拒否は、同じ期間を延ばす。  pyfltr: allow-comment"""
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
    """指定期間と重なる、週次枠の保護で起動を断った期間を返す。  pyfltr: allow-comment"""
    rows = _rows(
        "SELECT * FROM stop_reasons WHERE kind=? AND recorded_at<? AND until>? ORDER BY recorded_at",
        (_GUARD, until, since),
        state_root,
    )
    return [{"start": max(row["recorded_at"], since), "end": min(row["until"], until), "cause": row["reason"]} for row in rows]
