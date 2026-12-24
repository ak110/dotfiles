"""従量課金の新しいturnの見込み額を財布へ仮計上し、終了後に使用記録の実績で精算する。

代表の確定と相互認証ができない共有財布では、新たに発行しない。
仮計上したturnの期間内の明細は確定額から除き、実績と見込みの未計上差額で数える。
終了を観測できなかったturnは時間で解放せず、見込み額のまま未確定として数え続ける。
pyfltr: allow-comment
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import functools
import math
import socket
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Literal, TypedDict

from agent_toolkit._common import delivery_class as delivery_classes
from agent_toolkit._common import (
    model_pricing,
    payg_budget,
    payg_ledgers,
    payg_wallet,
    session_registry,
    state_paths,
    usage_observation,
)
from agent_toolkit._common.rejection import Check

MICRO_USD = 1_000_000
HISTORY_SAMPLES = 10
MIN_HISTORY_SAMPLES = 3
POLICY_SECONDS = 60.0
LATE_RESPONSE_SECONDS = 1800.0
"""終了の記録の後に同じ会話へ届く応答を、そのturnの実績として待つ時間。次のturnが始まればそこで区切る。 pyfltr: allow-comment

起動直後に失敗と記録したturnへ、記録の後に応答が届いた事例（2026-12-16）による。
"""
ASSUMED_TURN_TOKENS = {
    "input_tokens": 50_000,
    "cache_creation_input_tokens": 200_000,
    "cache_read_input_tokens": 3_000_000,
    "output_tokens": 60_000,
}
"""履歴不足時の仮定。入力5万、20万の文脈を書き込み、15回再読し、各回4千を出力する作業。 pyfltr: allow-comment"""

type Outcome = Literal["finished", "failed", "launch_failed"]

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
    actual INTEGER
);
CREATE TABLE IF NOT EXISTS payg_confirmed(
    engine TEXT NOT NULL,
    account TEXT NOT NULL,
    week TEXT NOT NULL,
    session_id TEXT NOT NULL,
    amount INTEGER NOT NULL,
    measured_at INTEGER NOT NULL,
    PRIMARY KEY(engine, account, week, session_id)
);
CREATE INDEX IF NOT EXISTS payg_turn_launch ON payg_turn(engine, launch, turn);
CREATE INDEX IF NOT EXISTS payg_turn_history ON payg_turn(engine, model, role, actual);
"""


class Refused(ValueError):
    """従量課金の新しいturnを開始しない判定。本文を渡す前に確定するため、追送では未配送になる。 pyfltr: allow-comment"""

    delivery_class = delivery_classes.RESENDABLE


@dataclasses.dataclass(frozen=True)
class Turn:
    engine: str
    topology: payg_wallet.Topology
    receipt: payg_wallet.Receipt
    started_at: datetime.datetime

    @property
    def request(self) -> str:
        return self.receipt.request.key


def _micro(amount_usd: float) -> int:
    return math.ceil(round(amount_usd * MICRO_USD, 6))


_FAMILIES = {"claude": "claude-", "codex": "gpt-"}


def _assumed_price(engine: str, model: str | None) -> float | None:
    """想定量の見込み額を返す。別名（sonnetなど）と既定のモデル（None）は、該当しうるモデルの最も高い単価で見積もる。

    pyfltr: allow-comment
    """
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


def topology(engine: str, account: str, host: str) -> payg_wallet.Topology:
    return payg_wallet.Topology.model_validate(
        {"wallet": {"environment": host, "engine": engine, "account": account}, "generation": 1, "members": (host,)}
    )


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

    def _ledger(self) -> payg_wallet.Ledger:
        return payg_wallet.Ledger(self._root, self._host, clock=self._clock)

    def _write(self) -> contextlib.AbstractContextManager[sqlite3.Connection | None]:
        return usage_observation.allocation_database(self._root, write=True)

    def _execute_schema(self, db: sqlite3.Connection) -> None:
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                db.execute(statement)
        if not _has_settled_until(db):
            db.execute("ALTER TABLE payg_turn ADD COLUMN settled_until REAL")

    def estimate_usd(self, engine: str, model: str | None, role: str) -> float | None:
        """直近の同じ製品・モデル・工程の実績の最大値か、単価と想定量から見込み額を返す。

        オーケストレーターの取り置き（モデル指定なし）は委譲先のモデルによらずオーケストレーターの履歴を使う。出せなければNoneを返す。
        pyfltr: allow-comment
        """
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

    def _tracked(
        self, wallet_topology: payg_wallet.Topology, week: datetime.datetime, reported: dict[str, float]
    ) -> dict[str, payg_budget.Tracked]:
        """実績を財布へ計上したturnの期間と額を、sessionごとに返す。  pyfltr: allow-comment

        計上していないturnは含めない。その使用額は確定額の側に残り、どこにも数えない時間が生じない。
        `reported`は、実行中のturnの実績をこの判定で計上した時刻である。
        """
        posted = self._ledger().posted(wallet_topology, week.date())
        windows: dict[str, list[payg_ledgers.Window]] = {}
        amounts: dict[str, int] = {}
        with usage_observation.allocation_database(self._root, write=False) as db:
            if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='payg_turn'").fetchone():
                return {}
            rows = db.execute(
                "SELECT request, session_id, started_at, COALESCE(settled_until, ended_at), actual FROM payg_turn"
                " WHERE engine=? AND account=? AND session_id IS NOT NULL",
                (wallet_topology.wallet.engine, wallet_topology.wallet.account),
            ).fetchall()
        for request, session_id, started_at, end, actual in rows:
            if request not in posted:
                continue
            amounts[session_id] = amounts.get(session_id, 0) + posted[request]
            until = reported.get(request) if actual is None else end
            if until is not None:
                windows.setdefault(session_id, []).append(
                    (
                        datetime.datetime.fromtimestamp(started_at, datetime.UTC),
                        datetime.datetime.fromtimestamp(until, datetime.UTC),
                    )
                )
        return {
            session_id: payg_budget.Tracked(tuple(items), amounts[session_id] / MICRO_USD)
            for session_id, items in windows.items()
        }

    def _confirmed(
        self, wallet_topology: payg_wallet.Topology, week: datetime.datetime, provider: str, now: datetime.datetime
    ) -> tuple[int, int]:
        """財布の実績と重ならない今週の使用額（確定額）と、その版を返す。  pyfltr: allow-comment

        額はsessionごとに残し、下げるのは、残した額より後に測り始めた実測で、そのsessionの全ての記録を読めた時だけにする。
        登録簿や記録を読めないsession、週の途中で別の接続へ移って対象から外れたsessionは、残した額を保つ。
        """
        measured_at = time.time_ns()
        reported = self._refresh_charges(wallet_topology, now)
        spend = payg_budget.UntrackedSpend(self._tracked(wallet_topology, week, reported))
        payg_budget.weekly_payg_spend_usd(
            wallet_topology.wallet.engine,
            codex_payg_provider=provider,
            now=now,
            state_root=self._state_root,
            untracked=spend,
            **self._homes,
        )
        engine, account = wallet_topology.wallet.engine, wallet_topology.wallet.account
        previous = self._ledger().current_policy(wallet_topology, week.date())
        key = (engine, account, week.date().isoformat())
        with self._write() as db:
            assert db is not None
            self._execute_schema(db)
            db.execute("DELETE FROM payg_confirmed WHERE week<?", ((week - datetime.timedelta(days=7)).date().isoformat(),))
            kept = {
                session_id: (amount, measured)
                for session_id, amount, measured in db.execute(
                    "SELECT session_id, amount, measured_at FROM payg_confirmed WHERE engine=? AND account=? AND week=?", key
                )
            }
            # 内訳を残す前の版の確定額は、全てを読めた実測で置き換えるまで、空の会話IDの行で下限にする。  pyfltr: allow-comment
            floor = kept.pop("", None)
            if floor is None:
                old = previous.other_confirmed if previous is not None else None
                floor = (0 if old is None else old, 0)
            if spend.complete:
                floor = (0, measured_at)
            rows = {"": floor}
            for group in spend.groups:
                known = [kept.pop(session_id) for session_id in group.sessions if session_id in kept]
                amount = _micro(group.usd)
                stamp = max([measured_at, *(measured for _, measured in known)])
                if not group.readable or any(measured > measured_at for _, measured in known):
                    amount = max(amount, sum(value for value, _ in known))
                rows |= {session_id: (0, stamp) for session_id in group.sessions}
                rows[group.sessions[0]] = (amount, stamp)
            db.executemany(
                "INSERT OR REPLACE INTO payg_confirmed VALUES (?, ?, ?, ?, ?, ?)",
                [(*key, session_id, amount, measured) for session_id, (amount, measured) in rows.items()],
            )
            confirmed = sum(amount for name, (amount, _) in rows.items() if name) + sum(amount for amount, _ in kept.values())
            # 版は書き込みの順に決め、先に求めた額が後から求めた額を上書きしないようにする。  pyfltr: allow-comment
            return max(confirmed, floor[0]), time.time_ns()

    def open(
        self,
        status: payg_budget.PaygBudgetStatus,
        *,
        codex_payg_provider: str = "",
        launch: str,
        turn: str,
        model: str | None,
        role: str,
        session_id: str | None = None,
        reserve_shared: Callable[[payg_budget.PaygBudgetStatus, payg_wallet.Request], payg_wallet.Receipt] | None = None,
    ) -> Turn:
        """新しいturnの見込み額を仮計上する。同じ起動要求の未確定の仮計上があればそれを返す。

        確定額（仮計上していない今週の使用額と他端末の使用額）、未確定の見込み、今回の見込みの合計が上限を超えるなら`Refused`を送出する。
        pyfltr: allow-comment
        """
        engine = status.engine
        self.settle()
        if status.requires_shared_authority and (not status.wallet_protocol or reserve_shared is None):
            raise Refused(Check.AUTHORITY.explain(f"{engine}の共有財布の代表・構成世代を相互確認できない"))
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
        wallet_topology = topology(engine, status.account, self._host)
        ledger = self._ledger()
        if not ledger.register(wallet_topology, approved=True):
            raise Refused(Check.AUTHORITY.explain(f"{engine}の財布をこの端末で管理できない"))
        now = self._clock()
        week = payg_budget.week_start_jst(now)
        with self._write() as db:
            assert db is not None
            self._execute_schema(db)
            latest = db.execute(
                "SELECT request, attempt FROM payg_turn WHERE engine=? AND launch=? AND turn=? ORDER BY attempt DESC LIMIT 1",
                (engine, launch, turn),
            ).fetchone()
        attempt = 1
        if latest is not None:
            active = {receipt.request.key for receipt in ledger.unsettled(wallet_topology) or ()}
            attempt = latest[1] if latest[0] in active else latest[1] + 1
        request = payg_wallet.Request(
            host=self._host.casefold() if status.requires_shared_authority else self._host,
            session=launch,
            turn=f"{turn}#{attempt}",
            estimate=_micro(estimate),
            margin=_micro(status.margin_usd) + _micro(reserve),
        )
        if status.requires_shared_authority:
            assert reserve_shared is not None
            remote = reserve_shared(status, request)
            receipt = ledger.mirror(wallet_topology, remote)
        else:
            own, revision = self._confirmed(wallet_topology, week, codex_payg_provider, now)
            peers = status.used_usd - (status.used_usd if status.own_used_usd is None else status.own_used_usd)
            confirmed = own + _micro(max(0.0, peers))
            ledger.record_policy(
                wallet_topology,
                payg_wallet.Policy(
                    week=week.date(),
                    revision=revision,
                    budget=None if status.unlimited or status.budget_usd is None else _micro(status.budget_usd),
                    other_confirmed=confirmed,
                    valid_until=now.timestamp() + POLICY_SECONDS,
                ),
                measured=True,
            )
            policy = ledger.current_policy(wallet_topology, week.date())
            if policy is None or now.timestamp() >= policy.valid_until:
                raise Refused(Check.AUTHORITY.explain(f"{engine}の今週の確定額を記録できない"))
            receipt = ledger.reserve(
                wallet_topology,
                request,
                approved=True,
                reachable=frozenset(wallet_topology.members),
                policy_revision=policy.revision,
                observed=_micro(status.used_usd),
            )
        if receipt is None:
            raise Refused(Check.AUTHORITY.explain(self._refusal(status, wallet_topology, week, estimate, reserve)))
        with self._write() as db:
            assert db is not None
            self._execute_schema(db)
            db.execute(
                "INSERT OR IGNORE INTO payg_turn(request, engine, account, launch, turn, attempt, model, role, session_id,"
                " started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    request.key,
                    engine,
                    status.account,
                    launch,
                    turn,
                    attempt,
                    model or "",
                    role,
                    session_id,
                    now.timestamp(),
                ),
            )
        return Turn(engine, wallet_topology, receipt, now)

    def _refusal(
        self,
        status: payg_budget.PaygBudgetStatus,
        wallet_topology: payg_wallet.Topology,
        week: datetime.datetime,
        estimate: float,
        reserve: float,
    ) -> str:
        """週予算で拒否した理由を、判定に使った内訳とともに返す。 pyfltr: allow-comment"""
        ledger = self._ledger()
        posted, unposted = ledger.totals(wallet_topology, week.date())
        policy = ledger.current_policy(wallet_topology, week.date())
        confirmed = (policy.other_confirmed or 0) if policy is not None else 0
        budget = "無制限" if status.unlimited or status.budget_usd is None else f"${status.budget_usd:.2f}"
        reserved = f"オーケストレーターの取り置き${reserve:.2f}、" if reserve else ""
        return (
            f"{status.engine}の実績・未計上の見込み・今回の見込みと余裕の合計が週予算を超える"
            f"（確定額${(confirmed + posted) / MICRO_USD:.2f}、仮計上${unposted / MICRO_USD:.2f}、"
            f"今回の見込み${estimate:.2f}、反映遅れの余裕${status.margin_usd:.2f}、{reserved}週予算{budget}）"
        )

    def fits(self, status: payg_budget.PaygBudgetStatus, model: str | None, role: str) -> bool:
        """仮計上せずに、新しいturnの見込み額が今の週予算に収まるかを返す。確定の判定は`open`が行う。 pyfltr: allow-comment"""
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
        """次のturnの見込みと、Claudeの委譲で残すオーケストレーターの取り置きの合計を返す。 pyfltr: allow-comment"""
        estimate = self.estimate_usd(engine, model, role)
        reserve = self.estimate_usd("claude", None, "orchestrate") if engine == "claude" and role == "delegate" else 0.0
        return None if estimate is None or reserve is None else _micro(estimate) + _micro(reserve)

    def exhausted(self, status: payg_budget.PaygBudgetStatus) -> bool:
        """確定した使用額だけで、週予算に次のturnが収まらなくなったかを返す。 pyfltr: allow-comment

        仮計上は起動と終了のたびに増減するため含めない。
        """
        if status.unlimited or status.budget_usd is None:
            return False
        spent = _micro(status.used_usd) + _micro(status.margin_usd)
        budget = _micro(status.budget_usd)
        return spent >= budget or spent + (self._required(status.engine, None, "delegate") or 0) > budget

    def bind(self, turn: Turn, session_id: str) -> None:
        """起動後に分かったsession IDを結び付け、そのturnの明細を確定額から外す。 pyfltr: allow-comment"""
        with self._write() as db:
            assert db is not None
            self._execute_schema(db)
            db.execute("UPDATE payg_turn SET session_id=? WHERE request=? AND session_id IS NULL", (session_id, turn.request))

    def end(self, turn: Turn, outcome: Outcome, *, session_id: str | None = None) -> None:
        """再起動に備えて終了を永続化し、使用明細の読み取りは次の判定まで延ばす。 pyfltr: allow-comment"""
        with self._write() as db:
            assert db is not None
            db.execute(
                "UPDATE payg_turn SET ended_at=?, outcome=?, session_id=COALESCE(session_id, ?)"
                " WHERE request=? AND ended_at IS NULL",
                (self._clock().timestamp(), outcome, session_id, turn.request),
            )

    def _refresh_charges(self, wallet_topology: payg_wallet.Topology, now: datetime.datetime) -> dict[str, float]:
        """実行中のturnの実績を計上し、計上できたturnの、実績に含めた終わりの時刻を返す。  pyfltr: allow-comment"""
        reported: dict[str, float] = {}
        ledger = self._ledger()
        receipts = ledger.legacy_finished(wallet_topology, payg_budget.week_start_jst(now).date())
        active = ledger.unsettled(wallet_topology) or frozenset()
        if not (receipts or active):
            return reported
        wallet = wallet_topology.wallet
        with usage_observation.allocation_database(self._root, write=False) as db:
            assert db is not None
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='payg_turn'").fetchone():
                return reported
            starts = _session_starts(db)
            query = (
                "SELECT session_id, started_at, COALESCE(settled_until, ended_at), actual FROM payg_turn WHERE request=?"
                if _has_settled_until(db)
                else "SELECT session_id, started_at, ended_at, actual FROM payg_turn WHERE request=?"
            )
            turns = [
                (receipt, row) for receipt in receipts | active if (row := db.execute(query, (receipt.request.key,)).fetchone())
            ]
        for receipt, (session_id, started_at, ended_at, actual) in turns:
            if receipt in active:
                if ended_at is not None or started_at >= now.timestamp():
                    continue
                following = _following_start(starts, session_id, started_at)
                ended_at = now.timestamp() if following is None else min(following, now.timestamp())
            elif ended_at is None or actual is None:
                continue
            started = datetime.datetime.fromtimestamp(started_at, datetime.UTC)
            charges = self._charges(wallet.engine, session_id, started, ended_at)
            if charges:
                items = tuple(payg_wallet.Charge(week=week, amount=_micro(amount)) for week, amount in charges.items())
                if actual is None or sum(item.amount for item in items) >= actual:
                    phase = "running" if receipt in active else "finished"
                    if ledger.report(wallet_topology, receipt, payg_wallet.Report(phase=phase, charges=items)):
                        reported[receipt.request.key] = ended_at
        return reported

    def _completion(self, session_id: str, engine: str, turn: str, started_at: float) -> float | None:
        try:
            resolution = session_registry.resolve_conversation(
                session_id, state_root=self._state_root, include_recorded_at=True
            )
            info = resolution.resume_info
            if (
                resolution.phase is not session_registry.Phase.ENDED
                or info is None
                or info.status != "completed"
                or info.engine != ("agy" if engine == "gemini" else engine)
                or turn not in {str(info.turn_seq), f"turn-{info.turn_seq}", info.turn_id}
            ):
                return None
            timestamp = info.session_updated_at or resolution.recorded_at
            if not timestamp:
                return None
            end = datetime.datetime.fromisoformat(timestamp)
            if end.tzinfo is not None and end.timestamp() >= started_at:
                return end.timestamp()
        except ValueError, OverflowError, OSError:
            return None
        return None

    def settle(self) -> None:
        """終了を記録したturnを、実績が使用記録から分かるものから精算する。 pyfltr: allow-comment"""
        with usage_observation.allocation_database(self._root, write=False) as db:
            if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='payg_turn'").fetchone():
                return
            pending = db.execute(
                "SELECT request, engine, account, session_id, started_at, ended_at, outcome, turn FROM payg_turn"
                " WHERE actual IS NULL AND (outcome IS NOT NULL OR session_id IS NOT NULL)"
            ).fetchall()
            starts = _session_starts(db)
        ledger = self._ledger()
        now = self._clock().timestamp()
        for request, engine, account, session_id, started_at, ended_at, outcome, turn in pending:
            recovered = ended_at is None
            if recovered:
                # 同じ会話の次のturnが始まっていれば、終了を記録できなかったturnも終わっている。  pyfltr: allow-comment
                ended_at = self._completion(session_id, engine, turn, started_at) or _following_start(
                    starts, session_id, started_at
                )
                if ended_at is None:
                    continue
            wallet_topology = topology(engine, account, self._host)
            receipt = next(
                (item for item in ledger.unsettled(wallet_topology) or () if item.request.key == request),
                None,
            )
            if receipt is None:
                continue
            if outcome == "launch_failed":
                ledger.report(
                    wallet_topology,
                    receipt,
                    payg_wallet.Report(phase="launch_failed"),
                    also=functools.partial(self._record_actual, request, None, None),
                )
                continue
            started = datetime.datetime.fromtimestamp(started_at, datetime.UTC)
            settled_until = ended_at
            charges = self._charges(engine, session_id, started, settled_until)
            if charges == {}:
                # 期間内に応答が無いturnは、終了の記録の後に届く応答を待ってから、届いた分で精算する。  pyfltr: allow-comment
                settled_until = _settlement_end(starts, session_id, started_at, ended_at)
                if settled_until > now:
                    continue
                charges = self._charges(engine, session_id, started, settled_until)
            if charges is None:
                continue
            # 記録を読めて課金される応答が無いturnは0ドルで精算する。金額の分からないものはNoneで残る。  pyfltr: allow-comment
            items = tuple(payg_wallet.Charge(week=week, amount=_micro(amount)) for week, amount in charges.items()) or (
                payg_wallet.Charge(week=payg_budget.week_start_jst(started).date(), amount=0),
            )
            if recovered:
                with self._write() as db:
                    assert db is not None
                    if not db.execute(
                        "UPDATE payg_turn SET ended_at=?, outcome='finished' WHERE request=? AND ended_at IS NULL",
                        (ended_at, request),
                    ).rowcount:
                        continue
            ledger.report(
                wallet_topology,
                receipt,
                payg_wallet.Report(phase="finished", charges=items),
                also=functools.partial(self._record_actual, request, sum(item.amount for item in items), settled_until),
            )

    def _charges(
        self, engine: str, session_id: str | None, start: datetime.datetime, end: float
    ) -> dict[datetime.date, float] | None:
        if not session_id:
            return None
        return payg_budget.session_charges_usd(
            engine, session_id, start, datetime.datetime.fromtimestamp(end, datetime.UTC), **self._homes
        )

    def _record_actual(self, request: str, actual: int | None, settled_until: float | None, db: sqlite3.Connection) -> None:
        self._execute_schema(db)
        db.execute(
            "UPDATE payg_turn SET actual=?, settled_until=? WHERE request=?",
            (-1 if actual is None else actual, settled_until, request),
        )

    @property
    def host(self) -> str:
        return self._host

    def member_observation(
        self, status: payg_budget.PaygBudgetStatus, provider: str, requests: tuple[payg_wallet.Request, ...]
    ) -> tuple[int, int, int, dict[str, payg_wallet.Report]]:
        self.settle()
        local = topology(status.engine, status.account, self._host)
        now = self._clock()
        other, _ = self._confirmed(local, status.week_start, provider, now)
        ledger = self._ledger()
        posted, unposted = ledger.totals(local, status.week_start.date(), standalone=True)
        confirmed = other + posted
        return max(_micro(status.used_usd), confirmed), confirmed, unposted, ledger.reports(local, requests)

    def reserved_usd(self, engine: str, account: str) -> float:
        _, unposted = self._ledger().totals(
            topology(engine, account, self._host), payg_budget.week_start_jst(self._clock()).date()
        )
        return unposted / MICRO_USD

    def with_reservations(self, status: payg_budget.PaygBudgetStatus, *, refresh: bool = True) -> payg_budget.PaygBudgetStatus:
        """未確定の仮計上を含めて、上限に達したかを判定し直す。 pyfltr: allow-comment"""
        if refresh:
            self.settle()
        if status.requires_shared_authority:
            return dataclasses.replace(status, allowed=status.allowed and status.wallet_protocol)
        if not status.allowed or status.unlimited or status.budget_usd is None:
            return status
        wallet = topology(status.engine, status.account, self._host)
        if refresh:
            self._refresh_charges(wallet, self._clock())
        ledger = self._ledger()
        week = status.week_start.date()
        posted, unposted = ledger.totals(wallet, week)
        policy = ledger.current_policy(wallet, week)
        confirmed = policy.other_confirmed if policy is not None else None
        used = max(status.used_usd, ((confirmed or 0) + posted) / MICRO_USD)
        return dataclasses.replace(
            status,
            used_usd=used,
            reserved_usd=unposted / MICRO_USD,
            allowed=_micro(used) + unposted + _micro(status.margin_usd) < _micro(status.budget_usd),
        )


_default: Spending | None = None
_default_lock = threading.Lock()


def _has_settled_until(db: sqlite3.Connection) -> bool:
    return any(row[1] == "settled_until" for row in db.execute("PRAGMA table_info(payg_turn)"))


def _session_starts(db: sqlite3.Connection) -> dict[str, list[float]]:
    starts: dict[str, list[float]] = {}
    for session_id, started_at in db.execute(
        "SELECT session_id, started_at FROM payg_turn WHERE session_id IS NOT NULL ORDER BY started_at"
    ):
        starts.setdefault(session_id, []).append(started_at)
    return starts


def _following_start(starts: dict[str, list[float]], session_id: str | None, started_at: float) -> float | None:
    return next((start for start in starts.get(session_id or "", ()) if start > started_at), None)


def _settlement_end(starts: dict[str, list[float]], session_id: str | None, started_at: float, ended_at: float) -> float:
    """turnの実績に数える応答の終わり。同じ会話の次のturnの開始か、終了の記録から待つ時間の後。 pyfltr: allow-comment"""
    following = _following_start(starts, session_id, started_at)
    if following is not None:
        return max(ended_at, following)
    return ended_at + LATE_RESPONSE_SECONDS


def default() -> Spending:
    global _default  # noqa: PLW0603
    with _default_lock:
        if _default is None:
            _default = Spending()
        return _default


def launch_id() -> str:
    return f"launch-{uuid.uuid4().hex}"
