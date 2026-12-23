from __future__ import annotations

import contextvars
import datetime
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from agent_toolkit._atk import config_resolution, payg_peers
from agent_toolkit._atk.serve import settings_routes
from agent_toolkit._common import payg_budget, payg_spending, state_paths, usage_observation


class _Network:
    def __init__(self, tmp_path, monkeypatch):
        self.current = contextvars.ContextVar("host", default="a")
        self.hosts = {"a": ["b"], "b": ["a"]}
        self.spending = {h: payg_spending.Spending(tmp_path / h, h) for h in self.hosts}
        self.budget = {"a": 100, "b": 100}
        self.used = {"a": 95, "b": 0}
        self.offline = set()
        self.lose_reply = False
        self.calls = []
        monkeypatch.setattr(payg_spending, "default", lambda: self.spending[self.current.get()])
        monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / self.current.get())
        monkeypatch.setattr(payg_peers, "_cache", {})
        monkeypatch.setattr(payg_budget, "_spend_cache", {})
        monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", self.spend)
        monkeypatch.setattr(payg_spending.Spending, "estimate_usd", lambda *a: 5)
        monkeypatch.setattr(config_resolution, "resolve_mutable_setting", self.setting)
        monkeypatch.setattr(settings_routes, "_remote_snapshot", self.snapshot)
        monkeypatch.setattr(settings_routes, "_remote_hosts", lambda: tuple(self.hosts[self.current.get()]))
        monkeypatch.setattr(payg_budget, "_cached_weekly_spend", lambda *a: (self.used[self.current.get()], 0.0))
        monkeypatch.setattr(settings_routes, "_posix_runner", lambda host: True)
        monkeypatch.setattr(settings_routes, "_ssh", self.rpc)

    def spend(self, *_args, untracked=None, **_kwargs):
        used = self.used[self.current.get()]
        if untracked is not None and used:
            untracked.groups.append(payg_budget.SessionSpend(("other",), used, True))
        return used

    def setting(self, key):
        h = self.current.get()
        return {
            "remote_hosts": json.dumps(self.hosts[h]),
            "claude_payg_weekly_budget_usd": str(self.budget[h]),
            "claude_payg_account": "team",
            "codex_payg_provider": "",
        }[key]

    def snapshot(self, host, **kwargs):
        return {
            "payg_protocol": 1,
            "payg_budget": {
                "claude": {
                    "account": "team",
                    "budget_usd": self.budget[host],
                    "own_used_usd": self.used[host],
                    "week_start": payg_budget.week_start_jst().isoformat(),
                }
            },
        }, None

    def rpc(self, host, operation, payload, **kwargs):
        from agent_toolkit._atk import payg_remote

        assert host in self.hosts[self.current.get()]
        self.calls.append((self.current.get(), host, payload["op"]))
        if (self.current.get(), host) in self.offline:
            raise OSError
        token = self.current.set(host)
        try:
            result = payg_remote.dispatch(json.loads(json.dumps(payload)))
        finally:
            self.current.reset(token)
        if self.lose_reply and payload["op"] == "reserve":
            self.lose_reply = False
            raise OSError
        return subprocess.CompletedProcess([], 0, json.dumps(result).encode(), b"")

    def launch(self, host, launch, role="orchestrate"):
        self.current.set(host)
        return config_resolution.open_payg_turn("claude", launch=launch, turn="1", model="sonnet", role=role, session_id=launch)


@pytest.fixture
def network(tmp_path, monkeypatch):
    return _Network(tmp_path, monkeypatch)


def test_shared_wallet_keeps_the_last_turn_for_the_orchestrator(network):
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "worker", role="delegate")
    assert ("b", "a", "reserve") in network.calls
    network.launch("a", "orchestrator")
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "over")


def test_last_five_across_registered_hosts(network):
    barrier = Barrier(2)

    def start(h):
        barrier.wait()
        try:
            network.launch(h, h)
        except payg_spending.Refused:
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(start, ("a", "b"))) == [False, True]
    assert ("b", "a", "reserve") in network.calls
    assert ("a", "b", "pin") in network.calls


def test_disconnect_lost_reply_resend_and_release(network, monkeypatch):
    network.offline.add(("a", "b"))
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "first")
    assert ("a", "b", "pin") in network.calls
    network.offline.clear()
    network.lose_reply = True
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "first")
    with pytest.raises(payg_spending.Refused):
        network.launch("a", "other")
    monkeypatch.setattr(payg_budget, "_cached_weekly_spend", lambda *a: (network.used[network.current.get()], 0.001))
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "first")
    monkeypatch.setattr(payg_budget, "_cached_weekly_spend", lambda *a: (network.used[network.current.get()], 0.0))
    first = network.launch("b", "first")
    assert network.launch("b", "first").receipt == first.receipt
    network.spending["b"].end(first, "launch_failed")
    network.launch("a", "other")


def test_remote_settlement_and_budget_revocation(network, monkeypatch):
    first = network.launch("b", "first")
    network.spending["b"].end(first, "finished")
    monkeypatch.setattr(payg_budget, "session_charges_usd", lambda *a, **kw: {payg_budget.week_start_jst().date(): 1})
    network.budget["b"] = 0
    with pytest.raises(payg_spending.Refused):
        network.launch("a", "other")
    network.budget["b"] = 101
    network.budget["a"] = 101
    network.launch("a", "other")
    assert network.spending["b"].reserved_usd("claude", "team") == 0


def test_mismatched_registration_cannot_elect_new_owner(network):
    network.hosts["a"] = []
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "first")
    network.hosts["a"] = ["b"]
    network.launch("b", "first")
    network.hosts["b"] = []
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "late")


def test_handoff_to_new_registered_member_needs_settlement(network, tmp_path):
    first = network.launch("b", "first")
    network.hosts = {"0": ["a", "b"], "a": ["0", "b"], "b": ["0", "a"]}
    network.spending["0"] = payg_spending.Spending(tmp_path / "0", "0")
    network.budget["0"] = 100
    network.used["0"] = 0
    with pytest.raises(payg_spending.Refused):
        network.launch("0", "second")
    network.spending["b"].end(first, "launch_failed")
    network.launch("b", "second")
    assert ("0", "a", "handoff") in network.calls
    with pytest.raises(payg_spending.Refused):
        network.launch("a", "third")


def test_generation_disagreement_rejects_even_when_all_reachable(network, monkeypatch):
    first = network.launch("b", "first")
    network.spending["b"].end(first, "launch_failed")
    original = network.rpc

    def mismatch(host, op, payload, **kw):
        result = original(host, op, payload, **kw)
        if payload["op"] == "inspect":
            data = json.loads(result.stdout)
            data["topology"]["generation"] += 1
            result.stdout = json.dumps(data).encode()
        return result

    monkeypatch.setattr(settings_routes, "_ssh", mismatch)
    with pytest.raises(payg_spending.Refused):
        network.launch("a", "second")


def test_internal_rpc_rejects_unregistered_wallet_in_cli():
    result = subprocess.run(
        [sys.executable, "-m", "agent_toolkit.atk", "config", "update", "--wallet-rpc"],
        input=json.dumps(
            {
                "op": "reserve",
                "nonce": "bad",
                "topology": {
                    "wallet": {"environment": "shared:serve", "engine": "claude", "account": "unregistered"},
                    "generation": 1,
                    "members": ["a", "b"],
                },
            }
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode != 0
    assert "共有財布を許可していない" in result.stdout + result.stderr


@pytest.mark.parametrize("wrong", ["host", "account", "week"])
def test_misrouted_registered_connection_rejects_request(network, monkeypatch, wrong):
    original = network.rpc

    def mismatch(host, op, payload, **kw):
        result = original(host, op, payload, **kw)
        if payload["op"] == "inspect":
            data = json.loads(result.stdout)
            if wrong == "account":
                data["topology"]["wallet"]["account"] = "another"
            else:
                data[wrong] = "1970-01-05" if wrong == "week" else "another"
            result.stdout = json.dumps(data).encode()
        return result

    monkeypatch.setattr(settings_routes, "_ssh", mismatch)
    with pytest.raises(payg_spending.Refused):
        network.launch("a", "first")
    assert ("a", "b", "inspect") in network.calls


def test_claim_only_from_reverse_connection(network, monkeypatch):
    original = network.rpc

    def mismatch(host, op, payload, **kw):
        if payload["op"] == "reserve":
            payload["nonce"] = "forged"
        return original(host, op, payload, **kw)

    monkeypatch.setattr(settings_routes, "_ssh", mismatch)
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "first")
    network.launch("a", "other")


def test_prior_standalone_hold_in_shared_budget(network):
    network.hosts["b"] = []
    network.launch("b", "solo")
    network.hosts["b"] = ["a"]
    with pytest.raises(payg_spending.Refused):
        network.launch("a", "new")


def test_weekly_total_stays_at_overrun_after_remote_settlement(network, monkeypatch):
    first = network.launch("b", "first")
    network.spending["b"].end(first, "finished")
    monkeypatch.setattr(payg_budget, "session_charges_usd", lambda *a, **kw: {payg_budget.week_start_jst().date(): 6})
    with pytest.raises(payg_spending.Refused):
        network.launch("a", "after")
    network.used["a"] = 0
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "later")


def test_damaged_membership_cannot_be_overwritten_during_issuance(network):
    first = network.launch("b", "first")
    network.spending["b"].end(first, "launch_failed")
    payg_peers.store_path().write_text("{", encoding="utf-8")
    with pytest.raises(payg_spending.Refused):
        network.launch("a", "second")
    network.current.set("b")
    assert payg_peers.store_path().read_text(encoding="utf-8") == "{"


def test_wallet_rpc_uses_unelevated_registered_route_only(network, monkeypatch):
    monkeypatch.setattr(settings_routes, "_posix_runner", lambda host: False)
    monkeypatch.setattr(settings_routes, "_ssh_unelevated", network.rpc)
    monkeypatch.setattr(settings_routes, "_ssh", lambda *a, **kw: pytest.fail("昇格経路を使用"))
    network.launch("b", "first")
    with pytest.raises(ValueError, match="登録"):
        settings_routes.wallet_rpc("other", {})


@pytest.mark.parametrize("lost", [True, False])
@pytest.mark.parametrize("change", ["budget", "usage"])
def test_retry_checks_current_capacity(network, lost, change):
    network.lose_reply = lost
    first = None
    if lost:
        with pytest.raises(payg_spending.Refused):
            network.launch("b", "first")
    else:
        first = network.launch("b", "first")
    if change == "usage":
        network.used["a"] = 96
    else:
        network.budget = {"a": 96, "b": 96}
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "first")
    limit = network.used["a"] + 5
    network.budget = {"a": limit, "b": limit}
    retried = network.launch("b", "first")
    if first is not None:
        assert retried.receipt == first.receipt
    assert network.spending["b"].reserved_usd("claude", "team") == 5


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("phase", ["finished", "running", "reserved"])
@pytest.mark.parametrize("day", [0, 1])
def test_switch_from_monday_preserves_reservations_and_recounts_once(network, tmp_path, monkeypatch, shared, phase, day):
    sunday = datetime.datetime(2026, 12, 13, tzinfo=payg_budget.JST)
    previous = sunday - datetime.timedelta(days=7)
    monday = previous + datetime.timedelta(days=1)
    start = sunday - datetime.timedelta(minutes=1)
    now = sunday + datetime.timedelta(days=day, hours=1)
    real = payg_budget.week_start_jst
    monkeypatch.setattr(payg_budget, "week_start_jst", lambda _now=None: real(now))
    network.spending["b"] = payg_spending.Spending(tmp_path / "b", "b", clock=lambda: now)
    if not shared:
        network.hosts["b"] = []
    network.used = {"a": 0, "b": 0}
    turn = network.launch("b", "old")
    for host in ("a", "b") if shared else ("b",):
        with usage_observation.allocation_database(tmp_path / host, write=True) as db:
            assert db is not None
            state = json.loads(db.execute("SELECT state FROM wallet_entry WHERE request=?", (turn.request,)).fetchone()[0])
            state["receipt"]["week"] = monday.date().isoformat()
            if phase != "reserved":
                state["report"] = {"phase": phase, "charges": [{"week": monday.date().isoformat(), "amount": 5_000_000}]}
            db.execute(
                "UPDATE wallet_entry SET state=?, active=?, last_charge_week=? WHERE request=?",
                (
                    json.dumps(state),
                    phase != "finished",
                    monday.date().isoformat() if phase != "reserved" else "",
                    turn.request,
                ),
            )
            if host == "b":
                db.execute("UPDATE payg_turn SET started_at=?", (start.timestamp(),))
                if phase == "finished":
                    db.execute("UPDATE payg_turn SET ended_at=?, outcome='finished', actual=5000000", (now.timestamp(),))
    issuer = "a" if shared else "b"
    network.budget = {"a": 7, "b": 7}
    monkeypatch.setattr(payg_budget, "session_charges_usd", lambda *_args, **_kwargs: None)
    with pytest.raises(payg_spending.Refused):
        network.launch(issuer, "missing")
    if phase != "finished":
        network.spending["b"].end(turn, "finished")

    def split(engine, session, begin, end, **_kwargs):
        if session == "fits":
            return None
        assert (engine, session, begin, end) == ("claude", "old", start, now)
        return {previous.date(): 3, sunday.date(): 2}

    monkeypatch.setattr(payg_budget, "session_charges_usd", split)
    network.budget = {"a": 6, "b": 6}
    with pytest.raises(payg_spending.Refused):
        network.launch(issuer, "over")
    network.budget = {"a": 7, "b": 7}
    network.launch(issuer, "fits")
    assert network.spending["b"].reserved_usd("claude", "team") == (0 if shared else 5)
    with pytest.raises(payg_spending.Refused):
        network.launch(issuer, "extra")


def test_monday_peer_cannot_join_until_weeks_match(network, monkeypatch):
    snapshot = network.snapshot

    def mismatched(host, **kwargs):
        data, runner = snapshot(host, **kwargs)
        data["payg_budget"]["claude"]["week_start"] = (payg_budget.week_start_jst() + datetime.timedelta(days=1)).isoformat()
        return data, runner

    monkeypatch.setattr(settings_routes, "_remote_snapshot", mismatched)
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "old-week")
    monkeypatch.setattr(settings_routes, "_remote_snapshot", snapshot)
    network.launch("b", "current-week")
