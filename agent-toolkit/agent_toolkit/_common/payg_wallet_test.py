from __future__ import annotations

import datetime
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from agent_toolkit._common import payg_wallet as wallet
from agent_toolkit._common import usage_allocation, usage_permissions

_USD = 1_000_000
_WEEK = datetime.date(2026, 12, 6)
_START = datetime.datetime(2026, 12, 12, 14, 59, tzinfo=datetime.UTC)
_WALLET = wallet.Wallet(environment="personal", engine="codex", account="shared")
_TOPOLOGY = wallet.Topology(wallet=_WALLET, generation=1, members=("b", "a"))


class _TwoHosts:
    def __init__(self, root: Path, topology: wallet.Topology = _TOPOLOGY) -> None:
        self.now = _START
        self.topology = topology
        self.reachable = frozenset(("a", "b"))
        self.hosts = {host: wallet.Ledger(root / host, host, clock=lambda: self.now) for host in self.reachable}

    def reserve(
        self, request: wallet.Request, *, revision: int = 1, lose_reply: bool = False, approved: bool | None = True
    ) -> wallet.Receipt | None:
        leader = self.topology.representative
        if leader not in self.reachable:
            return None
        receipt = self.hosts[leader].reserve(
            self.topology,
            request,
            approved=approved,
            reachable=self.reachable & frozenset(self.topology.members),
            policy_revision=revision,
        )
        if lose_reply and receipt is not None:
            raise TimeoutError("仮計上後の応答喪失")
        return receipt


def _policy(
    *, revision: int = 1, budget: int | None = 100 * _USD, confirmed: int | None = 80 * _USD, week: datetime.date = _WEEK
) -> wallet.Policy:
    return wallet.Policy(
        week=week,
        revision=revision,
        budget=budget,
        other_confirmed=confirmed,
        valid_until=(_START + datetime.timedelta(days=7)).timestamp(),
    )


def _request(host: str, turn: str, amount: int, *, margin: int = 0) -> wallet.Request:
    return wallet.Request(host=host, session="isolated-session", turn=turn, estimate=amount * _USD, margin=margin * _USD)


def _done(amount: int, *, week: datetime.date = _WEEK) -> wallet.Report:
    return wallet.Report(phase="finished", charges=(wallet.Charge(week=week, amount=amount * _USD),))


def _start(demo: _TwoHosts, policy: wallet.Policy | None = None) -> wallet.Ledger:
    issuer = demo.hosts[demo.topology.representative]
    assert issuer.register(demo.topology, approved=True)
    assert issuer.record_policy(demo.topology, policy or _policy())
    return issuer


def test_partition_does_not_promote_reachable_follower_or_issue_at_leader(tmp_path: Path) -> None:
    demo = _TwoHosts(tmp_path)
    leader = _start(demo)
    follower = demo.hosts["b"]
    assert demo.topology.representative == "a"
    request = _request("b", "first", 5)
    assert not follower.register(demo.topology, approved=True)
    assert follower.reserve(demo.topology, request, approved=True, reachable=frozenset({"b"}), policy_revision=1) is None
    demo.reachable = frozenset({"a"})
    assert demo.reserve(_request("a", "other", 5)) is None
    assert leader.reserve(None, request, approved=True, reachable=None, policy_revision=1) is None
    demo.reachable = frozenset({"b"})
    assert demo.reserve(request) is None
    demo.reachable = frozenset({"a", "b"})
    assert demo.reserve(request) is not None


def test_lost_reply_replays_same_receipt_and_does_not_duplicate_spend(tmp_path: Path) -> None:
    demo = _TwoHosts(tmp_path)
    leader = _start(demo)
    request = _request("b", "lost", 10)
    with pytest.raises(TimeoutError, match="応答喪失"):
        demo.reserve(request, lose_reply=True)
    receipt = demo.reserve(request)
    assert receipt is not None and demo.reserve(request) == receipt
    assert demo.reserve(_request("b", "lost", 11)) is None
    assert demo.reserve(_request("a", "too-large", 6, margin=5)) is None
    assert demo.reserve(_request("a", "boundary", 5, margin=5)) is not None
    assert leader.report(demo.topology, receipt, _done(10))
    assert leader.report(demo.topology, receipt, _done(10))
    assert demo.reserve(request) is None


def test_simultaneous_hosts_cannot_both_reserve_the_last_five(tmp_path: Path) -> None:
    demo = _TwoHosts(tmp_path)
    _start(demo, _policy(confirmed=95 * _USD))
    ready = Barrier(2)

    def call(host: str) -> wallet.Receipt | None:
        ready.wait()
        return demo.reserve(_request(host, "race", 5))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(call, "a"), pool.submit(call, "b")
        receipts = [first.result(), second.result()]
    assert sum(receipt is not None for receipt in receipts) == 1


def test_handoff_requires_frozen_old_generation_settlement_and_new_policy(tmp_path: Path) -> None:
    demo = _TwoHosts(tmp_path)
    old = demo.topology
    leader = _start(demo)
    successor = demo.hosts["b"]
    target = wallet.Topology(wallet=old.wallet, generation=2, members=("b",))
    request = _request("b", "old", 10)
    receipt = demo.reserve(request)
    assert receipt is not None
    assert not leader.freeze(old, target, approved=None)
    assert leader.transfer(old) is None
    assert not successor.register(target, approved=True)
    assert leader.freeze(old, target, approved=True)
    assert leader.freeze(old, target, approved=True)
    assert not leader.freeze(old, wallet.Topology(wallet=old.wallet, generation=2, members=("a", "b")), approved=True)
    assert demo.reserve(_request("a", "late", 1)) is None
    assert leader.transfer(old) is None

    assert leader.report(old, receipt, _done(12))
    handoff = leader.transfer(old)
    assert handoff is not None and leader.transfer(old) == handoff
    assert not successor.accept_transfer(handoff, expected=target, from_host="b", approved=True)
    assert not successor.accept_transfer(handoff, expected=target, from_host="a", approved=False)
    assert not successor.accept_transfer(handoff, expected=None, from_host="a", approved=True)
    assert not successor.accept_transfer(handoff, expected=old, from_host="a", approved=True)
    assert successor.accept_transfer(handoff, expected=target, from_host="a", approved=True)
    demo.topology = target
    assert demo.reserve(_request("b", "before-policy", 1)) is None
    assert not successor.record_policy(target, _policy(revision=1))
    assert successor.record_policy(target, _policy(revision=2))
    assert successor.accept_transfer(handoff, expected=target, from_host="a", approved=True)
    assert demo.reserve(request, revision=2) is None
    assert demo.reserve(_request("b", "too-much", 9), revision=2) is None
    assert demo.reserve(_request("b", "allowed", 8), revision=2) is not None
    assert (
        leader.reserve(old, _request("a", "old-leader", 1), approved=True, reachable=demo.reachable, policy_revision=1) is None
    )


def test_reconciliation_replaces_only_the_unposted_estimate(tmp_path: Path) -> None:
    demo = _TwoHosts(tmp_path)
    leader = _start(demo)
    receipt = demo.reserve(_request("a", "main", 10))
    assert receipt is not None
    partial = wallet.Report(phase="running", charges=(wallet.Charge(week=_WEEK, amount=4 * _USD),))
    assert leader.report(demo.topology, receipt, partial)
    assert leader.report(demo.topology, receipt, partial)
    assert demo.reserve(_request("b", "over", 6, margin=5)) is None
    boundary = demo.reserve(_request("b", "exact", 5, margin=5))
    assert boundary is not None
    assert leader.report(demo.topology, boundary, wallet.Report(phase="launch_failed"))
    assert not leader.report(demo.topology, receipt, wallet.Report(phase="launch_failed"))
    assert not leader.report(demo.topology, receipt, _done(3))
    assert leader.report(demo.topology, receipt, _done(21))
    assert demo.reserve(_request("b", "same-week-new", 0)) is None


def test_missing_result_is_not_released_when_policy_changes(tmp_path: Path) -> None:
    demo = _TwoHosts(tmp_path)
    leader = _start(demo)
    receipt = demo.reserve(_request("a", "unresolved", 20))
    assert receipt is not None
    demo.now += datetime.timedelta(seconds=30)
    assert leader.record_policy(demo.topology, _policy(revision=2))
    assert demo.reserve(_request("b", "needs-budget", 1), revision=2) is None
    assert not leader.report(demo.topology, receipt, wallet.Report(phase="finished"))
    assert demo.reserve(_request("b", "still-holds", 1), revision=2) is None
    assert leader.report(demo.topology, receipt, _done(0))
    assert demo.reserve(_request("b", "released", 20), revision=2) is not None


def test_jst_week_boundary_keeps_unposted_hold_but_not_prior_week_actual(tmp_path: Path) -> None:
    demo = _TwoHosts(tmp_path)
    leader = _start(demo)
    old = demo.reserve(_request("a", "crossing", 10))
    assert old is not None and old.week == _WEEK
    assert leader.report(
        demo.topology, old, wallet.Report(phase="running", charges=(wallet.Charge(week=_WEEK, amount=3 * _USD),))
    )
    demo.now = _START + datetime.timedelta(minutes=1)
    next_week = _WEEK + datetime.timedelta(days=7)
    assert demo.reserve(_request("b", "unset-week", 1)) is None
    assert leader.record_policy(demo.topology, _policy(week=next_week, confirmed=80 * _USD))
    assert demo.reserve(_request("b", "over-before-settlement", 14)) is None
    assert leader.report(
        demo.topology,
        old,
        wallet.Report(
            phase="finished", charges=(wallet.Charge(week=_WEEK, amount=3 * _USD), wallet.Charge(week=next_week, amount=_USD))
        ),
    )
    assert demo.reserve(_request("b", "over-after-settlement", 20)) is None
    current = demo.reserve(_request("b", "new-week", 19))
    assert current is not None and current.week == next_week
    assert demo.reserve(old.request) is None


def test_missing_or_revoked_approval_and_policy_fail_closed(tmp_path: Path) -> None:
    demo = _TwoHosts(tmp_path)
    leader = demo.hosts["a"]
    assert not leader.register(demo.topology, approved=None)
    assert not leader.record_policy(demo.topology, _policy())
    _start(demo)
    request = _request("a", "no-approval", 1)
    assert demo.reserve(request, approved=None) is None
    assert demo.reserve(request, approved=False) is None
    assert leader.record_policy(demo.topology, _policy(revision=2, budget=0))
    assert demo.reserve(request, revision=1) is None
    assert demo.reserve(request, revision=2) is None
    assert not leader.record_policy(demo.topology, _policy())
    assert leader.record_policy(demo.topology, _policy(revision=3, budget=None, confirmed=None))
    assert demo.reserve(request, revision=3) is None
    assert not leader.record_policy(demo.topology, _policy(revision=4, confirmed=0))
    assert leader.record_policy(demo.topology, _policy(revision=4, budget=None))
    assert demo.reserve(request, revision=4) is not None


def test_unshared_wallet_uses_same_db_and_does_not_charge_other_products(tmp_path: Path) -> None:
    personal = wallet.Topology(
        wallet=wallet.Wallet(environment="personal", engine="codex", account=""), generation=1, members=("a",)
    )
    other = wallet.Topology(wallet=wallet.Wallet(environment="work", engine="claude", account=""), generation=1, members=("a",))
    leader = wallet.Ledger(tmp_path, "a", clock=lambda: _START)
    for topology in (personal, other):
        assert leader.register(topology, approved=True)
        assert leader.record_policy(topology, _policy())
        assert leader.reserve(topology, _request("a", "only", 20), approved=True, reachable=frozenset({"a"}), policy_revision=1)
    different_host = wallet.Topology(wallet=personal.wallet, generation=2, members=("b",))
    assert not leader.freeze(personal, different_host, approved=True)
    assert [path.name for path in tmp_path.glob("*.sqlite3")] == ["usage-observations.sqlite3"]


def test_wallet_does_not_issue_when_persisted_budget_is_zero(tmp_path: Path) -> None:
    account = usage_permissions.Account("codex", "observed-account")
    route = usage_permissions.Route(account, usage_permissions.Payment.PAYG, (), "shared")
    store = usage_allocation.Store(tmp_path / "a", _WALLET.environment)
    inputs = usage_allocation.Permission(
        account=usage_permissions.Permissions(account, payg=usage_permissions.PaygPermission("shared", 0))
    )
    assert store.record_inputs(usage_allocation.Revisions(), permissions=(inputs,), observations=())
    demo = _TwoHosts(tmp_path)
    _start(demo)
    current = store.snapshot()
    assert current.permissions == (inputs,)
    allowed = usage_permissions.check_route(route, current.permissions[0].account) is None
    assert not allowed
    request = _request("a", "blocked", 1)
    assert demo.reserve(request, approved=allowed) is None
    assert store.snapshot() == current
    enabled = usage_allocation.Permission(
        account=usage_permissions.Permissions(account, payg=usage_permissions.PaygPermission("shared", 20))
    )
    assert store.record_inputs(current.revisions, permissions=(enabled,), observations=())
    allowed = usage_permissions.check_route(route, store.snapshot().permissions[0].account) is None
    assert allowed and demo.reserve(request, approved=allowed) is not None


def test_recheck_rejects_a_partial_receipt_when_other_spending_increased(tmp_path: Path) -> None:
    demo = _TwoHosts(tmp_path)
    leader = _start(demo)
    receipt = demo.reserve(_request("a", "first", 10, margin=5))
    assert receipt is not None
    assert leader.record_policy(demo.topology, _policy(revision=2, confirmed=86 * _USD))
    assert not leader.permits_start(receipt, reachable=demo.reachable, policy_revision=2)


def test_new_reservation_does_not_erase_unknown_prior_cost(tmp_path: Path) -> None:
    demo = _TwoHosts(tmp_path)
    leader = _start(demo)
    receipt = demo.reserve(_request("a", "unknown", 10))
    assert receipt is not None
    assert leader.record_policy(demo.topology, _policy(revision=2, confirmed=101 * _USD))
    assert not leader.permits_start(receipt, reachable=demo.reachable, policy_revision=2)
    assert leader.unsettled(demo.topology) == frozenset({receipt})


def test_review_expiry_replay_and_unrelated_wallet(tmp_path: Path) -> None:
    demo = _TwoHosts(tmp_path)
    leader = _start(demo)
    separate = wallet.Topology(wallet=_WALLET.model_copy(update={"account": "another"}), generation=1, members=("a", "b"))
    assert leader.register(separate, approved=True)
    first = wallet.Review(action="claim", owner="one")
    second = wallet.Review(action="claim", owner="two")
    assert leader.review(_TOPOLOGY, first, basis="facts")
    assert not leader.review(_TOPOLOGY, second, basis="facts")
    assert leader.review(separate, second, basis="facts")
    demo.now += datetime.timedelta(seconds=300)
    assert leader.review(_TOPOLOGY, second, basis="facts")
    decision = wallet.SharedDecision(basis="current", next_review_at=demo.now.timestamp() + 60)
    assert not leader.review(_TOPOLOGY, wallet.Review(action="commit", owner="one", decision=decision), basis="facts")
    commit = wallet.Review(action="commit", owner="two", decision=decision)
    assert leader.review(_TOPOLOGY, commit, basis="facts")
    assert not leader.review(_TOPOLOGY, commit, basis="facts")
    reused = leader.review(_TOPOLOGY, first, basis="facts")
    assert isinstance(reused, wallet.SharedDecision) and reused.basis == "facts"
    demo.now += datetime.timedelta(seconds=60)
    assert leader.review(_TOPOLOGY, first, basis="facts") is True


@pytest.mark.parametrize("day", range(7))
@pytest.mark.parametrize("phase", ["finished", "running", "reserved"])
def test_legacy_receipt_reconciliation_bounds(tmp_path: Path, day: int, phase: str) -> None:
    demo = _TwoHosts(tmp_path)
    demo.now = datetime.datetime(2026, 12, 5, 15, tzinfo=datetime.UTC) + datetime.timedelta(days=day)
    ledger = _start(demo)
    monday = _WEEK - datetime.timedelta(days=6)
    receipt = wallet.Receipt(topology=demo.topology, request=_request("b", "legacy", 10), week=monday)
    with ledger._write() as db:
        wallet._save_entry(db, wallet._key(_WALLET), wallet._Entry(receipt=receipt))
    if phase != "reserved":
        old = wallet.Report.model_validate({"phase": phase, "charges": _done(8, week=monday).charges})
        assert ledger.report(demo.topology, receipt, old)
        assert ledger.totals(demo.topology, _WEEK) == (8 * _USD, 0 if phase == "finished" else 2 * _USD)
        assert ledger.totals(demo.topology, _WEEK + datetime.timedelta(days=7))[0] == 0
        assert not ledger.report(demo.topology, receipt, _done(7))
    else:
        assert ledger.totals(demo.topology, _WEEK) == (0, 10 * _USD)
    split = wallet.Report(
        phase="finished",
        charges=(*_done(5, week=_WEEK - datetime.timedelta(days=7)).charges, *_done(3).charges),
    )
    assert ledger.report(demo.topology, receipt, split)
    assert ledger.report(demo.topology, receipt, split)
    assert not ledger.report(demo.topology, receipt, _done(8, week=monday))
    assert ledger.totals(demo.topology, _WEEK) == (3 * _USD, 0)
    assert demo.reserve(_request("a", "over", 18)) is None
    assert demo.reserve(_request("a", "fits", 17)) is not None
