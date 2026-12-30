from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import math
import os
import secrets
import socket
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Literal, NamedTuple, TypedDict

import pydantic

from agent_toolkit._common import delivery_class as delivery_classes
from agent_toolkit._common import (
    model_pricing,
    payg_budget,
    payg_ledgers,
    process_identity,
    session_registry,
    state_paths,
    usage_observation,
)
from agent_toolkit._common.rejection import Check

MICRO_USD = 1_000_000
HISTORY_SAMPLES = 10
MIN_HISTORY_SAMPLES = 3
LATE_RESPONSE_SECONDS = 1800.0
COUNTED_AFTER_END_SECONDS = 24 * 3600.0
CLAUDE_INIT_GRACE_SECONDS = 24 * 3600.0
CLAIM_SECONDS = 90.0
ASSUMED_TURN_TOKENS = {
    "input_tokens": 50_000,
    "cache_creation_input_tokens": 200_000,
    "cache_read_input_tokens": 3_000_000,
    "output_tokens": 60_000,
}

type Outcome = Literal["finished", "failed", "launch_failed"]

# `actual`は見込みを外した時に書く。空の間だけ見込みを足し、負の値は実績を見積もりの材料にしない印とする。
# pyfltr: allow-comment(判断の理由)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS payg_turn(
    request TEXT PRIMARY KEY NOT NULL,
    engine TEXT NOT NULL,
    account TEXT NOT NULL,
    launch TEXT NOT NULL,
    turn TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    model TEXT NOT NULL,
    role TEXT NOT NULL,
    session_id TEXT,
    started_at REAL NOT NULL,
    ended_at REAL,
    outcome TEXT,
    actual INTEGER,
    estimate INTEGER,
    closed_at REAL,
    launcher TEXT,
    priority INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS payg_recorded(
    request TEXT NOT NULL,
    week TEXT NOT NULL,
    amount INTEGER NOT NULL,
    measured_at INTEGER NOT NULL,
    PRIMARY KEY(request, week)
);
CREATE TABLE IF NOT EXISTS payg_claim(
    nonce TEXT PRIMARY KEY NOT NULL,
    engine TEXT NOT NULL,
    members TEXT NOT NULL,
    amount INTEGER NOT NULL,
    margin INTEGER NOT NULL,
    expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS payg_issued(nonce TEXT PRIMARY KEY NOT NULL, expires REAL NOT NULL);
CREATE INDEX IF NOT EXISTS payg_turn_launch ON payg_turn(engine, launch, turn);
CREATE INDEX IF NOT EXISTS payg_turn_history ON payg_turn(engine, model, role, actual);
CREATE INDEX IF NOT EXISTS payg_turn_session ON payg_turn(session_id, started_at);
"""


class Refused(ValueError):
    delivery_class = delivery_classes.RESENDABLE


@dataclasses.dataclass(frozen=True)
class Turn:
    engine: str
    request: str
    priority: bool = False


class Balance(NamedTuple):
    used: int
    held: int

    @property
    def used_usd(self) -> float:
        return self.used / MICRO_USD

    @property
    def held_usd(self) -> float:
        return self.held / MICRO_USD


class Claim(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(frozen=True, extra="forbid", strict=True)
    nonce: str
    members: tuple[str, ...]
    amount: pydantic.NonNegativeInt
    margin: pydantic.NonNegativeInt


class Observation(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(frozen=True, extra="ignore", strict=True)
    host: str
    members: tuple[str, ...]
    week: datetime.date
    budget: pydantic.NonNegativeInt | None
    used: pydantic.NonNegativeInt
    held: pydantic.NonNegativeInt
    claims: tuple[Claim, ...]


@dataclasses.dataclass
class _Row:
    request: str
    turn: str
    session_id: str | None
    started_at: float
    ended_at: float | None
    closed_at: float | None
    outcome: str | None
    actual: int | None
    estimate: int | None
    model: str
    role: str
    following: float | None
    earlier: int
    launcher: str | None
    priority: bool

    @property
    def until(self) -> float:
        """見込み額の記録がない更新前の仕事は、別の接続へ移った時刻も残っていないため、早く区切る。
        pyfltr: allow-comment(判断の理由)
        """
        return self._limited(LATE_RESPONSE_SECONDS if self.estimate is None else COUNTED_AFTER_END_SECONDS)

    def _limited(self, seconds: float) -> float:
        late = None if self.ended_at is None else self.ended_at + seconds
        return min((end for end in (self.following, self.closed_at, late) if end is not None), default=math.inf)

    @property
    def state(self) -> tuple[float | None, float | None, int | None, int | None]:
        return self.ended_at, self.closed_at, self.estimate, self.actual

    def counted_after(self, start: float) -> bool:
        return self.outcome != "launch_failed" and self.until > start

    def settled(self, total: int, *, charges: payg_ledgers.Charges | None, now: float, week_start: float) -> int | None:
        """今週の明細だけでは前週分の支出が分からないため、前週までに終わった未集計の仕事は見積もりから外す。
        pyfltr: allow-comment(判断の理由)
        """
        if self.outcome == "launch_failed":
            return -1
        if self.ended_at is None:
            return None
        previous_week = self.ended_at <= week_start
        unknown = -1 if previous_week else None
        if charges and any(self.started_at <= at < self.until for at in charges.unpriced):
            return unknown
        measured = charges is not None and charges.complete
        if total > 0:
            if not measured and self.actual is None:
                return unknown
            return max(total, self.actual or 0)
        if self.actual is not None:
            return self.actual
        if not previous_week and now >= self._limited(LATE_RESPONSE_SECONDS) and (measured or self.outcome == "failed"):
            return 0
        return unknown


def _micro(amount_usd: float) -> int:
    return math.ceil(round(amount_usd * MICRO_USD, 6))


_FAMILIES = {"claude": "claude-", "codex": "gpt-"}


def _assumed_price(engine: str, model: str | None) -> float | None:
    exact = model_pricing.response_price(model, ASSUMED_TURN_TOKENS) if model else None
    if exact is not None:
        return exact
    prefix = _FAMILIES.get(engine)
    if prefix is None:
        return None
    alias = (model or "").removesuffix("[1m]").lower()
    names = [
        name
        for name in model_pricing.MODEL_PRICES
        if name.startswith(prefix) and (not alias or alias in name.removeprefix(prefix).split("-"))
    ]
    prices = [price for name in names if (price := model_pricing.response_price(name, ASSUMED_TURN_TOKENS)) is not None]
    return max(prices, default=None)


class _Homes(TypedDict):
    claude_home: Path | None
    codex_home: Path | None


class Spending:
    def __init__(
        self,
        root: Path | None = None,
        host: str | None = None,
        *,
        clock: Callable[[], datetime.datetime] | None = None,
        claude_home: Path | None = None,
        codex_home: Path | None = None,
        state_root: Path | None = None,
    ) -> None:
        self._fixed_root = root
        self._host = socket.gethostname() if host is None else host
        self._clock = clock or (lambda: datetime.datetime.now(datetime.UTC))
        self._homes: _Homes = {"claude_home": claude_home, "codex_home": codex_home}
        self._state_root = state_root

    @property
    def _root(self) -> Path:
        return state_paths.state_dir() if self._fixed_root is None else self._fixed_root

    def _write(self) -> contextlib.AbstractContextManager[sqlite3.Connection | None]:
        return usage_observation.allocation_database(self._root, write=True)

    def _read(self) -> contextlib.AbstractContextManager[sqlite3.Connection | None]:
        return usage_observation.allocation_database(self._root, write=False)

    @staticmethod
    def _execute_schema(db: sqlite3.Connection) -> None:
        if _current_schema(db):
            return
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                db.execute(statement)
        columns = {row[1] for row in db.execute("PRAGMA table_info(payg_turn)")}
        for name, kind in (
            ("estimate", "INTEGER"),
            ("closed_at", "REAL"),
            ("launcher", "TEXT"),
            ("priority", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in columns:
                db.execute(f"ALTER TABLE payg_turn ADD COLUMN {name} {kind}")

    def estimate_usd(self, engine: str, model: str | None, role: str) -> float | None:
        all_models = model is None and role == "orchestrate" and engine == "claude"
        samples: list[int] = []
        with usage_observation.allocation_database(self._root, write=False) as db:
            if db is not None and db.execute("SELECT 1 FROM sqlite_schema WHERE name='payg_turn'").fetchone():
                samples = [
                    row[0]
                    for row in db.execute(
                        "SELECT actual FROM payg_turn WHERE engine=? AND (model=? OR ?) AND role=? AND actual>=0"
                        " AND (outcome IS NULL OR outcome<>'failed') ORDER BY ended_at DESC LIMIT ?",
                        (engine, model or "", all_models, role, HISTORY_SAMPLES),
                    )
                ]
        if len(samples) >= MIN_HISTORY_SAMPLES:
            return max(samples) / MICRO_USD
        priced = _assumed_price(engine, model)
        if priced is None:
            return None
        return max([priced, *(sample / MICRO_USD for sample in samples)])

    def _rows(self, db: sqlite3.Connection, engine: str, start: float) -> list[_Row]:
        """見込みを足している仕事と、今週の応答を持ちうる仕事だけを返す。 pyfltr: allow-comment(判断の理由)"""
        rows = [
            _Row(**dict(row))
            for row in db.execute(
                "SELECT request, turn, session_id, started_at, ended_at, closed_at, outcome, actual, estimate, model, role, launcher, priority,"
                " (SELECT MIN(later.started_at) FROM payg_turn later WHERE later.session_id=payg_turn.session_id"
                "   AND later.started_at>payg_turn.started_at) AS following,"
                " (SELECT COALESCE(SUM(amount), 0) FROM payg_recorded WHERE payg_recorded.request=payg_turn.request"
                "   AND week<?) AS earlier"
                " FROM payg_turn WHERE engine=? AND (actual IS NULL OR ended_at IS NULL OR ended_at>=?) ORDER BY started_at",
                (_week(start), engine, start - COUNTED_AFTER_END_SECONDS),
            )
        ]
        return [row for row in rows if row.actual is None or row.counted_after(start)]

    def refresh(self, engine: str, *, now: datetime.datetime | None = None, held_only: bool = False) -> bool:
        """セッション記録から仕事ごとの今週の額を求め直し、全部の記録を読めたかを返す。
        記録を読めない間は前に読めた額より下げず、先に測り始めた側の結果で後の結果を上書きしない。
        pyfltr: allow-comment(判断の理由)
        """
        measured_at = time.time_ns()
        moment = self._clock() if now is None else now
        week = payg_budget.week_start_jst(moment)
        start = week.timestamp()
        with self._read() as db:
            if db is None or not _exists(db, "payg_turn"):
                return True
            ready = _current_schema(db)
        if not ready:
            with self._write() as db:
                assert db is not None
                self._execute_schema(db)
        with self._read() as db:
            assert db is not None
            rows = self._rows(db, engine, start)
            stored: dict[str, int] = {
                request: amount
                for request, amount in db.execute("SELECT request, amount FROM payg_recorded WHERE week=?", (_week(start),))
            }
            sessions_read = {row.session_id for row in rows if row.session_id is not None}
            boundaries = _boundaries(db, sessions_read)
        if held_only and all(row.actual is not None for row in rows):
            return True
        saved = {row.request: row.state for row in rows}
        for row in rows:
            self._confirm_end(engine, row, moment.timestamp())
        weekly = [row for row in rows if row.counted_after(start)]
        sessions = {row.session_id for row in weekly if row.session_id is not None}
        charges = (
            payg_ledgers.session_charges(
                engine, sessions, week, week + datetime.timedelta(days=7), state_root=self._state_root, **self._homes
            )
            if sessions
            else {}
        )
        measured = {session_id for session_id, found in charges.items() if found.complete}
        amounts = _attributed(weekly, charges)
        for row in weekly:
            if row.session_id not in measured:
                amounts[row.request] = max(amounts[row.request], stored.get(row.request, 0))
        for row in rows:
            row.actual = row.settled(
                row.earlier + amounts.get(row.request, 0),
                charges=charges.get(row.session_id or ""),
                now=moment.timestamp(),
                week_start=start,
            )
        recorded = [
            (request, _week(start), amount, measured_at)
            for request, amount in amounts.items()
            if amount != stored.get(request, 0)
        ]
        states = [row for row in rows if row.state != saved[row.request]]
        if recorded or states:
            with self._write() as db:
                assert db is not None
                # 記録を読む間に会話の次の仕事が始まると、その応答を前の仕事に含めてしまうため、次の照会に任せる。
                # pyfltr: allow-comment(判断の理由)
                current = _boundaries(db, sessions_read)
                moved = {
                    row.request for row in rows if row.session_id and current[row.session_id] != boundaries[row.session_id]
                }
                recorded = [entry for entry in recorded if entry[0] not in moved]
                db.executemany(
                    "INSERT INTO payg_recorded VALUES (?, ?, ?, ?) ON CONFLICT(request, week) DO UPDATE"
                    " SET amount=excluded.amount, measured_at=excluded.measured_at WHERE excluded.measured_at>measured_at",
                    recorded,
                )
                db.executemany(
                    "UPDATE payg_turn SET ended_at=COALESCE(ended_at, ?), closed_at=COALESCE(closed_at, ?),"
                    " estimate=COALESCE(estimate, ?), actual=? WHERE request=?"
                    " AND session_id IS ? AND ended_at IS ? AND closed_at IS ? AND estimate IS ? AND actual IS ?",
                    (
                        (*row.state, row.request, row.session_id, *saved[row.request])
                        for row in states
                        if row.request not in moved
                    ),
                )
        return sessions == measured and all(row.session_id is not None for row in weekly)

    def _confirm_end(self, engine: str, row: _Row, now: float) -> None:
        if row.estimate is None and row.actual is None and row.ended_at is None:
            # 更新の前に始まった仕事には見込み額の記録がない。終わりを確かめられなくても、始まった週の中だけ残す。
            # pyfltr: allow-comment(判断の理由)
            row.estimate = _micro(self.estimate_usd(engine, row.model or None, row.role) or 0.0)
            if row.closed_at is None:
                begun = payg_budget.week_start_jst(datetime.datetime.fromtimestamp(row.started_at, datetime.UTC))
                row.closed_at = (begun + datetime.timedelta(days=7)).timestamp()
        if row.ended_at is None and row.session_id is not None:
            ends = (self._completion(row.session_id, engine, row.started_at), row.following, row.closed_at)
            row.ended_at = min((end for end in ends if end is not None and end <= now), default=None)
        elif row.ended_at is None and row.closed_at is not None and row.closed_at <= now:
            row.ended_at = row.closed_at
        elif engine == "claude" and row.turn == "1" and row.ended_at is None and row.closed_at is None:
            # Claude担当は初期化時に紐付く。終了まで未紐付けの run-skill はターン名に UUID を使う。
            # pyfltr: allow-comment(判断の理由)
            deadline = row.started_at + CLAUDE_INIT_GRACE_SECONDS
            if deadline <= now:
                row.ended_at = deadline

        elif row.ended_at is None and row.session_id is None and row.launcher is not None:
            launcher = json.loads(row.launcher)
            if launcher["host"] == self._host and not process_identity.ProcessIdentity.parse(launcher["process"]).exists():
                row.ended_at = now

    def _completion(self, session_id: str, engine: str, started_at: float) -> float | None:
        """異常終了と追送の仕事は、担当のDBに残るターンの名前が起動時と違う。会話は1つずつ仕事をするため、時刻だけで決める。
        pyfltr: allow-comment(判断の理由)
        """
        try:
            resolution = session_registry.resolve_conversation(
                session_id, state_root=self._state_root, include_recorded_at=True
            )
            info = resolution.resume_info
            if resolution.phase in session_registry.RELEASED_PHASES:
                timestamp = resolution.released_at or resolution.recorded_at
            elif (
                resolution.phase is session_registry.Phase.ENDED
                and info is not None
                and info.engine == ("agy" if engine == "gemini" else engine)
            ):
                timestamp = info.session_updated_at or resolution.recorded_at
            else:
                return None
            end = datetime.datetime.fromisoformat(timestamp or "")
            if end.tzinfo is not None and end.timestamp() >= started_at:
                return end.timestamp()
        except ValueError, OverflowError, OSError:
            return None
        return None

    def balance(self, engine: str, *, now: datetime.datetime | None = None) -> Balance:
        with self._read() as db:
            if db is None or not _ready(db):
                return Balance(0, 0)
            return _balance(db, engine, payg_budget.week_start_jst(self._clock() if now is None else now).timestamp())

    def inactive_since(self, engine: str, account: str, week: datetime.datetime) -> bool:
        self.refresh(engine)
        with self._read() as db:
            if db is None or not _exists(db, "payg_turn"):
                return True
            return not db.execute(
                "SELECT 1 FROM payg_turn WHERE engine=? AND account=? AND (actual IS NULL OR ended_at IS NULL"
                " OR (outcome IS NOT 'launch_failed' AND ended_at>?))"
                " UNION ALL SELECT 1 FROM payg_claim WHERE engine=? AND expires>? LIMIT 1",
                (engine, account, week.timestamp() - COUNTED_AFTER_END_SECONDS, engine, self._clock().timestamp()),
            ).fetchone()

    def ended_sessions(self, engine: str) -> set[str]:
        with self._read() as db:
            if db is None or not _exists(db, "payg_turn"):
                return set()
            return {
                row[0]
                for row in db.execute(
                    "SELECT session_id FROM payg_turn WHERE engine=? AND session_id IS NOT NULL AND ended_at>=?"
                    " AND outcome IS NOT 'launch_failed'",
                    (engine, payg_budget.week_start_jst(self._clock()).timestamp()),
                )
            }

    def open(
        self,
        status: payg_budget.PaygBudgetStatus,
        *,
        launch: str,
        turn: str,
        model: str | None,
        role: str,
        session_id: str | None = None,
        priority: bool = False,
        reserve_shared: Callable[[payg_budget.PaygBudgetStatus, int, int], str] | None = None,
    ) -> Turn:
        engine = status.engine
        shared = status.requires_shared_authority
        self.refresh(engine)
        if shared and (not status.wallet_protocol or reserve_shared is None):
            raise Refused(Check.AUTHORITY.explain(f"{engine}の共有財布の参加端末を相互確認できない"))
        if not status.allowed:
            raise Refused(Check.AUTHORITY.explain(f"{engine}の週予算が無効か上限に達している"))
        estimate = self.estimate_usd(engine, model, role)
        if estimate is None and status.unlimited:
            estimate = _assumed_price(engine, None)
        if estimate is None:
            raise Refused(
                Check.AUTHORITY.explain(
                    f"{engine}の{model or '既定のモデル'}（{role}）の見込み額を実績からも単価からも出せない"
                )
            )
        reserve = 0.0
        if engine == "claude" and role == "delegate" and not status.unlimited and status.budget_usd is not None:
            reserve = self.estimate_usd("claude", None, "orchestrate")
            if reserve is None:
                raise Refused(Check.AUTHORITY.explain("Claudeのオーケストレーターの取り置き額を見積もれない"))
        margin = _micro(status.margin_usd) + _micro(reserve)
        with self._write() as db:
            assert db is not None
            self._execute_schema(db)
            judged, _ = _attempt(db, engine, launch, turn)
        nonce = ""
        if shared:
            assert reserve_shared is not None
            nonce = reserve_shared(status, 0 if judged else _micro(estimate), margin)
        now = self._clock().timestamp()
        week = payg_budget.week_start_jst(self._clock()).timestamp()
        with self._write() as db:
            assert db is not None
            running, attempt = _attempt(db, engine, launch, turn)
            if shared:
                if not db.execute("DELETE FROM payg_claim WHERE nonce=? AND expires>?", (nonce, now)).rowcount:
                    raise Refused(Check.AUTHORITY.explain("共有財布で起動の確認の期限が切れた"))
                if judged and not running:
                    raise Refused(Check.AUTHORITY.explain("共有財布で起動を確認する間に、続けるはずの仕事が終わった"))
            elif (
                status.account
                and _exists(db, "payg_members")
                and db.execute("SELECT 1 FROM payg_members WHERE engine=? AND account=?", (engine, status.account)).fetchone()
            ):
                raise Refused(Check.AUTHORITY.explain("起動の確認中に共有財布の参加端末が変わった"))
            elif not status.unlimited and status.budget_usd is not None:
                balance = _balance(db, engine, week)
                used = max(balance.used, _micro(status.used_usd))
                needed = used + balance.held + (0 if running else _micro(estimate)) + margin
                if needed > _micro(status.budget_usd):
                    raise Refused(Check.AUTHORITY.explain(_refusal(status, balance._replace(used=used), estimate, reserve)))
            request = running or f"{launch}/{turn}#{attempt}"
            if not running:
                launcher = None
                if session_id is None and (process := process_identity.ProcessIdentity.of(os.getpid())) is not None:
                    launcher = json.dumps({"host": self._host, "process": process.payload()})
                db.execute(
                    "INSERT INTO payg_turn(request, engine, account, launch, turn, attempt, model, role, session_id,"
                    " started_at, estimate, launcher, priority) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        request,
                        engine,
                        status.account,
                        launch,
                        turn,
                        attempt,
                        model or "",
                        role,
                        session_id,
                        now,
                        _micro(estimate),
                        launcher,
                        priority,
                    ),
                )
        return Turn(engine, request, priority)

    def fits(self, status: payg_budget.PaygBudgetStatus, model: str | None, role: str) -> bool:
        status = self.with_reservations(status)
        if not status.allowed:
            return False
        if status.unlimited or status.budget_usd is None:
            return True
        required = self._required(status.engine, model, role)
        if required is None:
            return False
        needed = _micro(status.used_usd) + _micro(status.reserved_usd) + _micro(status.margin_usd)
        return needed + required <= _micro(status.budget_usd)

    def _required(self, engine: str, model: str | None, role: str) -> int | None:
        estimate = self.estimate_usd(engine, model, role)
        reserve = self.estimate_usd("claude", None, "orchestrate") if engine == "claude" and role == "delegate" else 0.0
        return None if estimate is None or reserve is None else _micro(estimate) + _micro(reserve)

    def exhausted(self, status: payg_budget.PaygBudgetStatus) -> bool:
        """仮計上は起動と終了のたびに増減するため含めない。 pyfltr: allow-comment(判断の理由)"""
        if status.unlimited or status.budget_usd is None:
            return False
        spent = _micro(status.used_usd) + _micro(status.margin_usd)
        budget = _micro(status.budget_usd)
        return spent >= budget or spent + (self._required(status.engine, None, "delegate") or 0) > budget

    def bind(self, turn: Turn, session_id: str) -> None:
        with self._write() as db:
            assert db is not None
            db.execute(
                "UPDATE payg_turn SET session_id=?,"
                " ended_at=CASE WHEN outcome IS NULL AND closed_at IS NULL THEN NULL ELSE ended_at END,"
                " actual=CASE WHEN outcome IS NULL AND closed_at IS NULL THEN NULL ELSE actual END"
                " WHERE request=? AND session_id IS NULL",
                (session_id, turn.request),
            )

    def end(self, turn: Turn, outcome: Outcome, *, session_id: str | None = None) -> None:
        with self._write() as db:
            assert db is not None
            db.execute(
                "UPDATE payg_turn SET ended_at=COALESCE("
                " CASE WHEN session_id IS NOT NULL OR closed_at IS NOT NULL THEN ended_at END, ?),"
                " actual=CASE WHEN session_id IS NULL AND closed_at IS NULL THEN NULL ELSE actual END,"
                " outcome=?, session_id=COALESCE(session_id, ?), priority=?"
                " WHERE request=? AND outcome IS NULL",
                (self._clock().timestamp(), outcome, session_id, turn.priority, turn.request),
            )

    def leave(self, session_id: str | None) -> None:
        """応答は接続の区別を持たないため、会話が従量課金でない接続の仕事を始めた時刻を残し、その後の応答を数えない。
        pyfltr: allow-comment(判断の理由)
        """
        query = "FROM payg_turn WHERE session_id=? AND closed_at IS NULL"
        with self._read() as db:
            if db is None or not _ready(db) or not db.execute(f"SELECT 1 {query} LIMIT 1", (session_id,)).fetchone():
                return
        with self._write() as db:
            assert db is not None
            db.execute(
                "UPDATE payg_turn SET closed_at=? WHERE session_id=? AND closed_at IS NULL",
                (self._clock().timestamp(), session_id),
            )

    @property
    def host(self) -> str:
        return self._host

    def reserved_usd(self, engine: str) -> float:
        return self.balance(engine).held_usd

    def with_reservations(self, status: payg_budget.PaygBudgetStatus, *, refresh: bool = True) -> payg_budget.PaygBudgetStatus:
        status = dataclasses.replace(
            status, allowed=status.allowed and (status.wallet_protocol or not status.requires_shared_authority)
        )
        if not status.allowed or status.unlimited or status.budget_usd is None:
            return status
        if refresh:
            self.refresh(status.engine, held_only=True)
        balance = self.balance(status.engine)
        own = status.used_usd if status.own_used_usd is None else status.own_used_usd
        used = status.used_usd + max(0.0, balance.used_usd - own)
        reserved = balance.held_usd + status.peer_reserved_usd
        return dataclasses.replace(
            status,
            used_usd=used,
            reserved_usd=reserved,
            allowed=_micro(used) + _micro(reserved) + _micro(status.margin_usd) < _micro(status.budget_usd),
        )

    def claim(self, engine: str, members: tuple[str, ...], amount: int, margin: int) -> str:
        nonce = secrets.token_hex(32)
        now = self._clock().timestamp()
        with self._write() as db:
            assert db is not None
            self._execute_schema(db)
            db.execute("DELETE FROM payg_claim WHERE expires<=?", (now,))
            db.execute(
                "INSERT INTO payg_claim VALUES (?, ?, ?, ?, ?, ?)",
                (nonce, engine, "\n".join(members), amount, margin, now + CLAIM_SECONDS),
            )
        return nonce

    def withdraw(self, nonce: str) -> None:
        with self._write() as db:
            assert db is not None
            db.execute("DELETE FROM payg_claim WHERE nonce=?", (nonce,))

    def observe(self, status: payg_budget.PaygBudgetStatus, host: str, members: tuple[str, ...]) -> Observation:
        self.refresh(status.engine)
        balance, claims = Balance(0, 0), ()
        now = self._clock()
        with self._read() as db:
            if db is not None and _ready(db):
                balance = _balance(db, status.engine, payg_budget.week_start_jst(now).timestamp())
                claims = tuple(
                    Claim(nonce=nonce, members=tuple(names.split("\n")), amount=amount, margin=margin)
                    for nonce, names, amount, margin in db.execute(
                        "SELECT nonce, members, amount, margin FROM payg_claim WHERE engine=? AND expires>?",
                        (status.engine, now.timestamp()),
                    )
                )
        return Observation(
            host=host,
            members=members,
            week=payg_budget.week_start_jst(now).date(),
            budget=None if status.unlimited or status.budget_usd is None else _micro(status.budget_usd),
            used=max(balance.used, _micro(status.used_usd)),
            held=balance.held,
            claims=claims,
        )

    def issue(self, nonce: str, members: tuple[str, ...], observations: tuple[Observation, ...]) -> bool:
        """代表が、観測と判定を1件ずつ行う前提で呼ぶ（観測の後に別の起動を認めると、その額が漏れる）。
        認めた額は、起動側の記録に仕事が載るまで、起動側が申し出た要求として観測に現れる。
        代表が認めていない要求は足さない。
        参加端末の構成が違う要求は、別の代表が認めたかを確かめられないため、足す。 pyfltr: allow-comment(判断の理由)
        """
        now = self._clock().timestamp()
        claims = [claim for item in observations for claim in item.claims]
        mine = [claim for claim in claims if claim.nonce == nonce and claim.members == members]
        if len(mine) != 1:
            return False
        budgets = [item.budget for item in observations if item.budget is not None]
        with self._write() as db:
            assert db is not None
            self._execute_schema(db)
            db.execute("DELETE FROM payg_issued WHERE expires<=?", (now,))
            issued = {row[0] for row in db.execute("SELECT nonce FROM payg_issued")}
            pending = sum(
                claim.amount for claim in claims if claim.nonce != nonce and (claim.nonce in issued or claim.members != members)
            )
            total = sum(item.used + item.held for item in observations) + pending + mine[0].amount + mine[0].margin
            if budgets and total > min(budgets):
                return False
            db.execute("INSERT OR REPLACE INTO payg_issued VALUES (?, ?)", (nonce, now + 2 * CLAIM_SECONDS))
            return True


def _week(start: float) -> str:
    return datetime.datetime.fromtimestamp(start, payg_budget.JST).date().isoformat()


def _exists(db: sqlite3.Connection, table: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (table,)).fetchone() is not None


def _ready(db: sqlite3.Connection) -> bool:
    return _exists(db, "payg_recorded")


def _current_schema(db: sqlite3.Connection) -> bool:
    return _ready(db) and any(row[1] == "priority" for row in db.execute("PRAGMA table_info(payg_turn)"))


def _balance(db: sqlite3.Connection, engine: str, start: float) -> Balance:
    (used,) = db.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM payg_recorded JOIN payg_turn USING(request) WHERE engine=? AND week=?",
        (engine, _week(start)),
    ).fetchone()
    (held,) = db.execute(
        "SELECT COALESCE(SUM(MAX(0, COALESCE(estimate, 0) - (SELECT COALESCE(SUM(amount), 0) FROM payg_recorded"
        " WHERE payg_recorded.request=payg_turn.request))), 0) FROM payg_turn WHERE engine=? AND actual IS NULL",
        (engine,),
    ).fetchone()
    return Balance(used, held)


def _attempt(db: sqlite3.Connection, engine: str, launch: str, turn: str) -> tuple[str | None, int]:
    latest = db.execute(
        "SELECT request, attempt, actual IS NULL AND ended_at IS NULL AND closed_at IS NULL FROM payg_turn"
        " WHERE engine=? AND launch=? AND turn=? ORDER BY attempt DESC LIMIT 1",
        (engine, launch, turn),
    ).fetchone()
    if latest is None:
        return None, 1
    return (latest[0], latest[1]) if latest[2] else (None, latest[1] + 1)


def _boundaries(db: sqlite3.Connection, sessions: set[str]) -> dict[str, list[tuple[str, float | None]]]:
    return {
        session: [
            tuple(row)
            for row in db.execute("SELECT request, closed_at FROM payg_turn WHERE session_id=? ORDER BY request", (session,))
        ]
        for session in sessions
    }


def _attributed(rows: list[_Row], charges: dict[str, payg_ledgers.Charges]) -> dict[str, int]:
    """複製や引き継ぎで別の会話のセッション記録にも載る同じ応答は1回だけ数える。 pyfltr: allow-comment(判断の理由)"""
    amounts = {row.request: 0.0 for row in rows}
    counted: set[str] = set()
    for row in sorted(rows, key=lambda row: -row.started_at):
        found = charges.get(row.session_id or "")
        if found is None:
            continue
        for key, (moment, usd) in found.amounts.items():
            if key not in counted and row.started_at <= moment < row.until:
                counted.add(key)
                if row.priority and key not in found.tier_recorded:
                    usd *= model_pricing.CODEX_PRIORITY_MULTIPLIER
                amounts[row.request] += usd
    return {request: _micro(amount) for request, amount in amounts.items()}


def _refusal(status: payg_budget.PaygBudgetStatus, balance: Balance, estimate: float, reserve: float) -> str:
    budget = "無制限" if status.unlimited or status.budget_usd is None else f"${status.budget_usd:.2f}"
    reserved = f"オーケストレーターの取り置き${reserve:.2f}、" if reserve else ""
    return (
        f"{status.engine}の使用額・動いている仕事の見込み・今回の見込みと余裕の合計が週予算を超える"
        f"（使用額${balance.used_usd:.2f}、未計上の見込み${balance.held_usd:.2f}、"
        f"今回の見込み${estimate:.2f}、反映遅れの余裕${status.margin_usd:.2f}、{reserved}週予算{budget}）"
    )


_default: Spending | None = None
_default_lock = threading.Lock()


def default() -> Spending:
    global _default  # noqa: PLW0603
    with _default_lock:
        if _default is None:
            _default = Spending()
        return _default


def launch_id() -> str:
    return f"launch-{uuid.uuid4().hex}"
