from __future__ import annotations

import datetime
import json
import sqlite3
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Literal

import pydantic

from agent_toolkit._common import payg_budget, usage_allocation, usage_observation

type Identifier = Annotated[str, pydantic.StringConstraints(strip_whitespace=True, min_length=1)]
type MicroUSD = pydantic.NonNegativeInt
type Phase = Literal["reserved", "running", "finished", "launch_failed"]


class _Record(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(frozen=True, extra="forbid", strict=True, revalidate_instances="always")


class Wallet(_Record):
    environment: Identifier
    engine: Literal["claude", "codex", "gemini"]
    account: str

    @pydantic.field_validator("account")
    @classmethod
    def _account(cls, account: str) -> str:
        return payg_budget.parse_account(account)


class Topology(_Record):
    wallet: Wallet
    generation: pydantic.PositiveInt
    members: tuple[Identifier, ...]

    @pydantic.field_validator("members")
    @classmethod
    def _members(cls, members: tuple[str, ...]) -> tuple[str, ...]:
        if not members or len(set(members)) != len(members):
            raise ValueError("財布の参加端末を重複なく指定する")
        return tuple(sorted(members))

    @pydantic.model_validator(mode="after")
    def _validate_wallet(self) -> Topology:
        if not self.wallet.account and len(self.members) != 1:
            raise ValueError("端末内の財布は共有できない")
        return self

    @property
    def representative(self) -> str:
        return self.members[0]


class Policy(_Record):
    week: datetime.date
    revision: pydantic.PositiveInt
    budget: MicroUSD | None
    other_confirmed: MicroUSD | None
    valid_until: pydantic.FiniteFloat


class Request(_Record):
    host: Identifier
    session: Identifier
    turn: Identifier
    estimate: MicroUSD
    margin: MicroUSD

    @property
    def key(self) -> str:
        return json.dumps((self.host, self.session, self.turn), ensure_ascii=False)


class Receipt(_Record):
    topology: Topology
    request: Request
    week: datetime.date


class Charge(_Record):
    week: datetime.date
    amount: MicroUSD


class Report(_Record):
    phase: Literal["running", "finished", "launch_failed"]
    charges: tuple[Charge, ...] = ()

    @pydantic.field_validator("charges")
    @classmethod
    def _charges(cls, charges: tuple[Charge, ...]) -> tuple[Charge, ...]:
        if len({charge.week for charge in charges}) != len(charges):
            raise ValueError("同じ週の従量実績を重複して指定できない")
        weekdays = {charge.week.weekday() for charge in charges}
        if not (weekdays <= {6} or weekdays <= {0}):
            raise ValueError("従量実績の週はJSTの日曜日を指定する（旧台帳は月曜日）")
        return tuple(sorted(charges, key=lambda charge: charge.week))


class _Entry(_Record):
    receipt: Receipt
    report: Report | None = None
    mirrored: bool = False

    @property
    def active(self) -> bool:
        return self.report is None or self.report.phase == "running"

    @property
    def charges(self) -> tuple[Charge, ...]:
        return self.report.charges if self.report is not None else ()

    @property
    def unposted(self) -> int:
        return max(0, self.receipt.request.estimate - sum(charge.amount for charge in self.charges)) if self.active else 0


class SharedDecision(_Record):
    basis: Identifier
    next_review_at: pydantic.FiniteFloat
    limit: usage_allocation.LimitPolicy | None = None


class Review(_Record):
    owner: Identifier
    action: Literal["claim", "commit", "release", "confirm"]
    decision: SharedDecision | None = None


class _Authority(_Record):
    topology: Topology
    successor: Topology | None = None
    sealed: bool = False
    reviewer: Identifier | None = None
    review_until: pydantic.FiniteFloat = 0
    review_basis: Identifier | None = None
    reviewed: SharedDecision | None = None


class _PolicyRecord(_Record):
    policy: Policy
    generation: int
    confirmed_floor: MicroUSD | None = None


class Transfer(_Record):
    source: Topology
    target: Topology
    policies: tuple[_PolicyRecord, ...]
    entries: tuple[_Entry, ...]


_SCHEMA = """
CREATE TABLE IF NOT EXISTS wallet_authority(
    wallet TEXT PRIMARY KEY NOT NULL,
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wallet_policy(
    wallet TEXT NOT NULL,
    week TEXT NOT NULL,
    state TEXT NOT NULL,
    PRIMARY KEY(wallet, week)
);
CREATE TABLE IF NOT EXISTS wallet_entry(
    wallet TEXT NOT NULL,
    request TEXT NOT NULL,
    active INTEGER NOT NULL,
    last_charge_week TEXT NOT NULL,
    state TEXT NOT NULL,
    PRIMARY KEY(wallet, request)
);
CREATE INDEX IF NOT EXISTS wallet_entry_period ON wallet_entry(wallet, last_charge_week);
CREATE INDEX IF NOT EXISTS wallet_entry_active ON wallet_entry(wallet) WHERE active=1;
"""


def _key(wallet: Wallet) -> str:
    return wallet.model_dump_json()


def _authority(db: sqlite3.Connection, topology: Topology) -> _Authority | None:
    row = db.execute("SELECT state FROM wallet_authority WHERE wallet=?", (_key(topology.wallet),)).fetchone()
    return None if row is None else _Authority.model_validate_json(row[0])


def _entry(db: sqlite3.Connection, topology: Topology, request: Request) -> _Entry | None:
    row = db.execute(
        "SELECT state FROM wallet_entry WHERE wallet=? AND request=?", (_key(topology.wallet), request.key)
    ).fetchone()
    return None if row is None else _Entry.model_validate_json(row[0])


def _save_entry(db: sqlite3.Connection, key: str, entry: _Entry) -> None:
    last_week = entry.charges[-1].week.isoformat() if entry.charges else ""
    db.execute(
        "INSERT OR REPLACE INTO wallet_entry VALUES (?, ?, ?, ?, ?)",
        (key, entry.receipt.request.key, entry.active, last_week, entry.model_dump_json()),
    )


def _policy(db: sqlite3.Connection, key: str, week: datetime.date) -> _PolicyRecord | None:
    row = db.execute("SELECT state FROM wallet_policy WHERE wallet=? AND week=?", (key, week.isoformat())).fetchone()
    return None if row is None else _PolicyRecord.model_validate_json(row[0])


def _save_policy(db: sqlite3.Connection, key: str, record: _PolicyRecord) -> None:
    db.execute(
        "INSERT OR REPLACE INTO wallet_policy VALUES (?, ?, ?)", (key, record.policy.week.isoformat(), record.model_dump_json())
    )


def _successor(source: Topology, target: Topology) -> bool:
    return (
        source.wallet == target.wallet
        and target.generation == source.generation + 1
        and (bool(source.wallet.account) or source.members == target.members)
    )


def _overlapping_mondays(week: datetime.date) -> tuple[datetime.date, datetime.date]:
    return week - datetime.timedelta(days=6), week + datetime.timedelta(days=1)


def _totals(db: sqlite3.Connection, key: str, week: datetime.date, *, standalone: bool = False) -> tuple[int, int]:
    posted = unposted = 0
    for _, posted_part, legacy, unposted_part in _entry_amounts(db, key, week, standalone=standalone):
        unposted += unposted_part + (legacy if standalone else 0)
        # pyfltr: allow-comment 明細不足の旧週は全額見込むが、共有先の確定額の下限には残さない。
        posted += posted_part + (0 if standalone else legacy)
    return posted, unposted


def _entry_amounts(
    db: sqlite3.Connection, key: str, week: datetime.date, *, standalone: bool = False
) -> Generator[tuple[str, int, int, int]]:
    """要求ごとの、今週の実績・週を分けられない旧週の実績・未計上の見込みを返す。  pyfltr: allow-comment"""
    earlier, later = _overlapping_mondays(week)
    for row in db.execute(
        """SELECT state FROM wallet_entry WHERE wallet=? AND active=1
        UNION ALL
        SELECT state FROM wallet_entry WHERE wallet=? AND active=0 AND last_charge_week>=?""",
        (key, key, earlier.isoformat()),
    ):
        entry = _Entry.model_validate_json(row[0])
        if standalone and entry.mirrored:
            continue
        yield (
            entry.receipt.request.key,
            sum(charge.amount for charge in entry.charges if charge.week == week),
            sum(charge.amount for charge in entry.charges if charge.week in (earlier, later)),
            entry.unposted,
        )


def _fits(db: sqlite3.Connection, key: str, policy: Policy, *, additional: int, margin: int, observed: int = 0) -> bool:
    if policy.other_confirmed is None or policy.budget == 0:
        return False
    if policy.budget is None:
        return True
    posted, unposted = _totals(db, key, policy.week)
    return max(observed, policy.other_confirmed + posted) + unposted + additional + margin <= policy.budget


class Ledger:
    def __init__(self, root: Path, host: str, *, clock: Callable[[], datetime.datetime] | None = None) -> None:
        self._root = root
        self._host = host
        self._clock = clock or (lambda: datetime.datetime.now(datetime.UTC))

    @contextmanager
    def _write(self) -> Generator[sqlite3.Connection]:
        with usage_observation.allocation_database(self._root, write=True) as db:
            assert db is not None
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
            yield db

    def _owner(self, db: sqlite3.Connection, topology: Topology) -> _Authority | None:
        current = _authority(db, topology)
        if current is not None and current.topology == topology and topology.representative == self._host:
            return current
        return None

    def register(self, topology: Topology, *, approved: bool | None) -> bool:
        if approved is not True or topology.generation != 1 or topology.representative != self._host:
            return False
        with usage_observation.allocation_database(self._root, write=False) as db:
            if db is not None and db.execute("SELECT 1 FROM sqlite_schema WHERE name='wallet_authority'").fetchone():
                current = _authority(db, topology)
                if current is not None:
                    return current.topology == topology and current.successor is None
        with self._write() as db:
            current = _authority(db, topology)
            if current is not None:
                return current.topology == topology and current.successor is None
            db.execute(
                "INSERT INTO wallet_authority VALUES (?, ?)",
                (_key(topology.wallet), _Authority(topology=topology).model_dump_json()),
            )
            return True

    def review(self, topology: Topology, request: Review, *, basis: str) -> bool | SharedDecision:
        with self._write() as db:
            current = self._owner(db, topology)
            if current is None or current.successor is not None:
                return False
            now = self._clock().timestamp()
            if request.action in ("claim", "confirm"):
                if current.reviewer and current.review_until > now:
                    return False
                saved = current.reviewed
                if saved and saved.next_review_at > now and saved.basis == basis:
                    return saved
                if request.action == "confirm":
                    return False
                updated = current.model_copy(
                    update={"reviewer": request.owner, "review_until": now + 300, "review_basis": basis}
                )
            else:
                if current.reviewer != request.owner or current.review_until <= now:
                    return False
                updated = current.model_copy(update={"reviewer": None, "review_until": 0})
                if request.action == "commit":
                    if current.review_basis != basis or request.decision is None or request.decision.next_review_at <= now:
                        return False
                    if request.decision.limit and request.decision.limit.engine != topology.wallet.engine:
                        return False
                    updated = updated.model_copy(update={"reviewed": request.decision.model_copy(update={"basis": basis})})
            db.execute(
                "UPDATE wallet_authority SET state=? WHERE wallet=?",
                (updated.model_dump_json(), _key(topology.wallet)),
            )
            return True

    def record_policy(self, topology: Topology, policy: Policy, *, measured: bool = False) -> bool:
        """供給側から、予約が追跡する費用を除いた確定額と上限を受け取る。pyfltr: allow-comment

        確定額は週内で下げない。`measured`は、供給側が欠けのない実測で置き換えてよいと確かめた時だけ指定する。
        """
        policy = Policy.model_validate(policy)
        if policy.week.weekday() != 6:
            return False
        with self._write() as db:
            current = self._owner(db, topology)
            if current is None or current.successor is not None:
                return False
            key = _key(topology.wallet)
            prior = _policy(db, key, policy.week)
            floor = prior.confirmed_floor if prior is not None else None
            if prior is not None:
                old = prior.policy
                if prior.generation == topology.generation and old == policy:
                    return True
                if policy.revision <= old.revision or (
                    not measured and policy.other_confirmed is not None and floor is not None and policy.other_confirmed < floor
                ):
                    return False
            _save_policy(
                db,
                key,
                _PolicyRecord(
                    policy=policy,
                    generation=topology.generation,
                    confirmed_floor=policy.other_confirmed if policy.other_confirmed is not None else floor,
                ),
            )
            return True

    def _active_receipts(self, db: sqlite3.Connection, topology: Topology) -> frozenset[Receipt]:
        return frozenset(
            _Entry.model_validate_json(row[0]).receipt
            for row in db.execute("SELECT state FROM wallet_entry WHERE wallet=? AND active=1", (_key(topology.wallet),))
        )

    def current_policy(self, topology: Topology, week: datetime.date) -> Policy | None:
        with usage_observation.allocation_database(self._root, write=False) as db:
            if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='wallet_policy'").fetchone():
                return None
            authority = self._owner(db, topology)
            record = _policy(db, _key(topology.wallet), week) if authority is not None else None
            return record.policy if record is not None and record.generation == topology.generation else None

    def totals(self, topology: Topology, week: datetime.date, *, standalone: bool = False) -> tuple[int, int]:
        with usage_observation.allocation_database(self._root, write=False) as db:
            if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='wallet_authority'").fetchone():
                return 0, 0
            if self._owner(db, topology) is None:
                return 0, 0
            return _totals(db, _key(topology.wallet), week, standalone=standalone)

    def posted(self, topology: Topology, week: datetime.date) -> dict[str, int]:
        """`totals`が実績に数える額を、要求ごとに返す。  pyfltr: allow-comment"""
        with usage_observation.allocation_database(self._root, write=False) as db:
            if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='wallet_authority'").fetchone():
                return {}
            if self._owner(db, topology) is None:
                return {}
            return {
                request: amount + legacy
                for request, amount, legacy, _ in _entry_amounts(db, _key(topology.wallet), week)
                if amount + legacy
            }

    def legacy_finished(self, topology: Topology, week: datetime.date) -> frozenset[Receipt]:
        with usage_observation.allocation_database(self._root, write=False) as db:
            if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='wallet_entry'").fetchone():
                return frozenset()
            return frozenset(
                _Entry.model_validate_json(row[0]).receipt
                for row in db.execute(
                    "SELECT state FROM wallet_entry WHERE wallet=? AND active=0 AND last_charge_week IN (?,?)",
                    (_key(topology.wallet), *(day.isoformat() for day in _overlapping_mondays(week))),
                )
            )

    def unsettled(self, topology: Topology) -> frozenset[Receipt] | None:
        with usage_observation.allocation_database(self._root, write=False) as db:
            if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='wallet_authority'").fetchone():
                return None
            authority = self._owner(db, topology)
            if authority is None or authority.successor is not None:
                return None
            return self._active_receipts(db, topology)

    def reserve(
        self,
        topology: Topology | None,
        request: Request,
        *,
        approved: bool | None,
        reachable: frozenset[str] | None,
        policy_revision: int | None,
        accounted_active: frozenset[Receipt] | None = None,
        observed: int = 0,
        outside_holds: MicroUSD = 0,
    ) -> Receipt | None:
        if (
            approved is not True
            or outside_holds < 0
            or topology is None
            or topology.representative != self._host
            or request.host not in topology.members
            or reachable != frozenset(topology.members)
            or type(policy_revision) is not int
        ):
            return None
        request = Request.model_validate(request)
        with self._write() as db:
            authority = self._owner(db, topology)
            if authority is None or authority.successor is not None:
                return None
            if (
                len(topology.members) == 1
                and topology.wallet.account
                and db.execute("SELECT 1 FROM sqlite_schema WHERE name='payg_members'").fetchone()
                and db.execute(
                    "SELECT 1 FROM payg_members WHERE engine=? AND account=?", (topology.wallet.engine, topology.wallet.account)
                ).fetchone()
            ):
                return None
            now = self._clock()
            week = payg_budget.week_start_jst(now).date()
            key = _key(topology.wallet)
            record = _policy(db, key, week)
            if record is None or record.generation != topology.generation:
                return None
            policy = record.policy
            if policy.revision != policy_revision or policy.budget == 0 or now.timestamp() >= policy.valid_until:
                return None
            if policy.other_confirmed is None:
                return None
            if accounted_active is not None and self._active_receipts(db, topology) != accounted_active:
                return None
            prior = _entry(db, topology, request)
            if prior and (not prior.active or prior.receipt.week != week or prior.receipt.request.estimate != request.estimate):
                return None
            additional = outside_holds + (0 if prior else request.estimate)
            if not _fits(db, key, policy, additional=additional, margin=request.margin, observed=observed):
                return None
            if prior:
                return prior.receipt
            receipt = Receipt(topology=topology, request=request, week=week)
            _save_entry(db, key, _Entry(receipt=receipt))
            return receipt

    def mirror(self, local: Topology, receipt: Receipt) -> Receipt | None:
        """代表の発行済み要求を端末の明細照合用に写す。pyfltr: allow-comment"""
        if (
            local.members != (self._host,)
            or receipt.request.host != self._host.casefold()
            or local.wallet.engine != receipt.topology.wallet.engine
            or local.wallet.account != receipt.topology.wallet.account
        ):
            return None
        with self._write() as db:
            if self._owner(db, local) is None:
                return None
            copy = Receipt(topology=local, request=receipt.request, week=receipt.week)
            prior = _entry(db, local, receipt.request)
            if prior is not None:
                return copy if prior.active and prior.receipt == copy else None
            _save_entry(db, _key(local.wallet), _Entry(receipt=copy, mirrored=True))
            return copy

    def reports(self, local: Topology, requests: tuple[Request, ...]) -> dict[str, Report]:
        with self._write() as db:
            return {
                request.key: entry.report
                for request in requests
                if request.host == self._host.casefold()
                and (entry := _entry(db, local, request)) is not None
                and entry.receipt.request == request
                and entry.report is not None
            }

    def report(self, topology: Topology, receipt: Receipt, report: Report) -> bool:
        report = Report.model_validate(report)
        if report.phase == "finished" and not report.charges:
            return False
        with self._write() as db:
            authority = self._owner(db, topology)
            prior = _entry(db, topology, receipt.request) if authority is not None else None
            if prior is None or prior.receipt != receipt:
                return False
            if prior.report == report:
                return True
            legacy = bool(prior.charges and prior.charges[0].week.weekday() == 0)
            if not prior.active and not (legacy and report.phase == "finished"):
                return False
            if report.phase == "launch_failed" and (prior.report is not None or report.charges):
                return False
            current_week = payg_budget.week_start_jst(self._clock()).date()
            amounts = {item.week: item.amount for item in report.charges}
            old_report = bool(report.charges and report.charges[0].week.weekday() == 0)
            if old_report:
                # pyfltr: allow-comment 代表が未受領の旧実績は明細が戻るまで旧週のまま数える。
                if receipt.week.weekday() != 0 or (prior.charges and not legacy):
                    return False
                if any(not receipt.week <= week <= self._clock().astimezone(payg_budget.JST).date() for week in amounts):
                    return False
            else:
                first = receipt.week - datetime.timedelta(days=receipt.week.isoweekday() % 7)
                if any(not first <= week <= current_week for week in amounts):
                    return False
            if legacy and not old_report:
                if sum(amounts.values()) < sum(item.amount for item in prior.charges):
                    return False
            elif any(amounts.get(item.week, 0) < item.amount for item in prior.charges):
                return False
            _save_entry(db, _key(topology.wallet), _Entry(receipt=receipt, report=report, mirrored=prior.mirrored))
            return True

    def permits_start(self, receipt: Receipt, *, reachable: frozenset[str] | None, policy_revision: int | None) -> bool:
        topology = receipt.topology
        if topology.representative != self._host or reachable != frozenset(topology.members):
            return False
        with usage_observation.allocation_database(self._root, write=False) as db:
            if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='wallet_authority'").fetchone():
                return False
            authority = self._owner(db, topology)
            if authority is None or authority.successor is not None:
                return False
            now = self._clock()
            week = payg_budget.week_start_jst(now).date()
            if week != receipt.week:
                return False
            record = _policy(db, _key(topology.wallet), week)
            if (
                record is None
                or record.generation != topology.generation
                or record.policy.revision != policy_revision
                or record.policy.budget == 0
                or record.policy.other_confirmed is None
                or now.timestamp() >= record.policy.valid_until
            ):
                return False
            entry = _entry(db, topology, receipt.request)
            return (
                entry is not None
                and entry.receipt == receipt
                and entry.report is None
                and _fits(db, _key(topology.wallet), record.policy, additional=0, margin=receipt.request.margin)
            )

    def freeze(self, source: Topology, target: Topology, *, approved: bool | None, idle_only: bool = False) -> bool:
        if approved is not True or not _successor(source, target):
            return False
        with self._write() as db:
            current = self._owner(db, source)
            if current is None:
                return False
            if current.successor is not None:
                return current.successor == target
            if idle_only and self._active_receipts(db, source):
                return False
            db.execute(
                "UPDATE wallet_authority SET state=? WHERE wallet=?",
                (_Authority(topology=source, successor=target).model_dump_json(), _key(source.wallet)),
            )
            return True

    def transfer(self, source: Topology) -> Transfer | None:
        with self._write() as db:
            current = self._owner(db, source)
            if current is None or current.successor is None:
                return None
            key = _key(source.wallet)
            if db.execute("SELECT 1 FROM wallet_entry WHERE wallet=? AND active=1 LIMIT 1", (key,)).fetchone():
                return None
            db.execute(
                "UPDATE wallet_authority SET state=? WHERE wallet=?",
                (_Authority(topology=source, successor=current.successor, sealed=True).model_dump_json(), key),
            )
            return Transfer(
                source=source,
                target=current.successor,
                policies=tuple(
                    _PolicyRecord.model_validate_json(row[0])
                    for row in db.execute("SELECT state FROM wallet_policy WHERE wallet=? ORDER BY week", (key,))
                ),
                entries=tuple(
                    _Entry.model_validate_json(row[0])
                    for row in db.execute("SELECT state FROM wallet_entry WHERE wallet=? ORDER BY request", (key,))
                ),
            )

    def accept_transfer(self, transfer: Transfer, *, expected: Topology | None, from_host: str, approved: bool | None) -> bool:
        """認可済みの供給側で確認した引き渡しを受け取る。pyfltr: allow-comment"""
        source, target = transfer.source, transfer.target
        if (
            approved is not True
            or target != expected
            or not _successor(source, target)
            or from_host != source.representative
            or self._host != target.representative
            or any(record.generation > source.generation for record in transfer.policies)
            or any(
                entry.active
                or entry.receipt.topology.wallet != source.wallet
                or entry.receipt.topology.generation > source.generation
                for entry in transfer.entries
            )
        ):
            return False
        with self._write() as db:
            current = _authority(db, target)
            if current is not None:
                if current.topology == target:
                    return True
                if not current.sealed or current.topology.generation >= target.generation:
                    return False
            key = _key(target.wallet)
            db.execute(
                "INSERT OR REPLACE INTO wallet_authority VALUES (?, ?)", (key, _Authority(topology=target).model_dump_json())
            )
            db.execute("DELETE FROM wallet_policy WHERE wallet=?", (key,))
            db.execute("DELETE FROM wallet_entry WHERE wallet=?", (key,))
            for policy in transfer.policies:
                _save_policy(db, key, policy)
            for entry in transfer.entries:
                _save_entry(db, key, entry)
            return True
