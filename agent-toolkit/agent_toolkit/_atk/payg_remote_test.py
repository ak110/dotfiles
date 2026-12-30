from __future__ import annotations

import contextvars
import datetime
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from agent_toolkit._atk import config_resolution, payg_peers, payg_remote
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import payg_budget, payg_ledgers, payg_spending, state_paths


class _Network:
    def __init__(self, tmp_path, monkeypatch):
        self.current = contextvars.ContextVar("host", default="a")
        self.hosts = {"a": ["b"], "b": ["a"]}
        self.spending = {h: payg_spending.Spending(tmp_path / h, h) for h in self.hosts}
        self.budget = {"a": 100, "b": 100}
        self.accounts = {"a": "team", "b": "team"}
        self.used = {"a": 95, "b": 0}
        self.offline = set()
        self.lose_reply = False
        self.calls = []
        monkeypatch.setattr(payg_spending, "default", lambda: self.spending[self.current.get()])
        monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / self.current.get())
        monkeypatch.setattr(payg_peers, "_cache", {})
        monkeypatch.setattr(payg_budget, "_spend_cache", {})
        monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda *_a, **_kw: self.used[self.current.get()])
        monkeypatch.setattr(payg_spending.Spending, "estimate_usd", lambda *a: 5)
        monkeypatch.setattr(config_resolution, "resolve_mutable_setting", self.setting)
        monkeypatch.setattr(config_access, "remote_snapshot", self.snapshot)
        monkeypatch.setattr(config_access, "remote_hosts", lambda: tuple(self.hosts[self.current.get()]))
        monkeypatch.setattr(payg_budget, "_cached_weekly_spend", lambda *a: (self.used[self.current.get()], 0.0))
        monkeypatch.setattr(config_access, "is_posix_host", lambda host: True)
        monkeypatch.setattr(config_access, "run_posix", self.rpc)

    def setting(self, key):
        h = self.current.get()
        return {
            "remote_hosts": json.dumps(self.hosts[h]),
            "claude_payg_weekly_budget_usd": str(self.budget[h]),
            "claude_payg_account": self.accounts.get(h, "team"),
        }[key]

    def snapshot(self, host, **kwargs):
        return {
            "payg_protocol": payg_budget.WALLET_PROTOCOL,
            "payg_reserved": {"claude": self.spending[host].reserved_usd("claude")},
            "payg_budget": {
                "claude": {
                    "account": self.accounts.get(host, "team"),
                    "budget_usd": self.budget[host],
                    "own_used_usd": self.used[host],
                    "week_start": payg_budget.week_start_jst().isoformat(),
                }
            },
        }, None

    def rpc(self, host, operation, payload, **kwargs):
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


def _charge(monkeypatch, usd):
    charges = payg_ledgers.Charges({"r": (time.time(), usd)}, True)
    monkeypatch.setattr(payg_ledgers, "session_charges", lambda _engine, sessions, *a, **kw: dict.fromkeys(sessions, charges))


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


def test_disconnect_lost_reply_resend_and_release(network, monkeypatch):
    network.offline.add(("a", "b"))
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "first")
    network.offline.clear()
    network.lose_reply = True
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "first")
    assert network.spending["b"].reserved_usd("claude") == 0, "応答を受け取れず起動しなかった分は残さない"
    monkeypatch.setattr(payg_budget, "_cached_weekly_spend", lambda *a: (network.used[network.current.get()], 0.001))
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "first")
    monkeypatch.setattr(payg_budget, "_cached_weekly_spend", lambda *a: (network.used[network.current.get()], 0.0))
    first = network.launch("b", "first")
    assert network.launch("b", "first") == first
    network.spending["b"].end(first, "launch_failed")
    network.launch("a", "other")


def test_remote_settlement_and_budget_revocation(network, monkeypatch):
    first = network.launch("b", "first")
    network.spending["b"].end(first, "finished")
    _charge(monkeypatch, 1)
    network.budget["b"] = 0
    with pytest.raises(payg_spending.Refused):
        network.launch("a", "other")
    network.budget["b"] = 101
    network.budget["a"] = 101
    network.launch("a", "other")
    assert network.spending["b"].reserved_usd("claude") == 0


def test_mismatched_registration_cannot_elect_new_owner(network):
    network.hosts["a"] = []
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "first")
    network.hosts["a"] = ["b"]
    network.launch("b", "first")
    network.hosts["b"] = []
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "late")


def test_new_representative_counts_turns_of_the_former_group(network, tmp_path):
    first = network.launch("b", "first")
    network.hosts = {"0": ["a", "b"], "a": ["0", "b"], "b": ["0", "a"]}
    network.spending["0"] = payg_spending.Spending(tmp_path / "0", "0")
    network.budget["0"] = 100
    network.used["0"] = 0
    with pytest.raises(payg_spending.Refused):
        network.launch("0", "second")
    network.spending["b"].end(first, "launch_failed")
    network.launch("b", "second")
    with pytest.raises(payg_spending.Refused):
        network.launch("a", "third")


def test_internal_rpc_rejects_unregistered_wallet_in_cli():
    result = subprocess.run(
        [sys.executable, "-m", "agent_toolkit.atk", "config", "update", "--wallet-rpc"],
        input=json.dumps(
            {
                "op": "reserve",
                "nonce": "bad",
                "engine": "claude",
                "account": "unregistered",
                "members": ["a", "b"],
            }
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode != 0
    assert "共有財布を許可していない" in result.stdout + result.stderr


@pytest.mark.parametrize("wrong", ["host", "members", "week"])
def test_misrouted_registered_connection_rejects_request(network, monkeypatch, wrong):
    original = network.rpc

    def mismatch(host, op, payload, **kw):
        result = original(host, op, payload, **kw)
        if payload["op"] == "inspect":
            data = json.loads(result.stdout)
            data[wrong] = {"host": "another", "members": ["a"], "week": "1970-01-04"}[wrong]
            result.stdout = json.dumps(data).encode()
        return result

    monkeypatch.setattr(config_access, "run_posix", mismatch)
    with pytest.raises(payg_spending.Refused):
        network.launch("a", "first")
    assert ("a", "b", "inspect") in network.calls


def test_claim_only_from_reverse_connection(network, monkeypatch):
    original = network.rpc

    def mismatch(host, op, payload, **kw):
        if payload["op"] == "reserve":
            payload["nonce"] = "forged"
        return original(host, op, payload, **kw)

    monkeypatch.setattr(config_access, "run_posix", mismatch)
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
    _charge(monkeypatch, 6)
    with pytest.raises(payg_spending.Refused):
        network.launch("a", "after")


def test_damaged_membership_cannot_be_overwritten_during_issuance(network):
    first = network.launch("b", "first")
    network.spending["b"].end(first, "launch_failed")
    payg_peers.store_path().write_text("{", encoding="utf-8")
    with pytest.raises(payg_spending.Refused):
        network.launch("a", "second")
    network.current.set("b")
    assert payg_peers.store_path().read_text(encoding="utf-8") == "{"


def test_wallet_rpc_uses_unelevated_registered_route_only(network, monkeypatch):
    monkeypatch.setattr(config_access, "is_posix_host", lambda host: False)
    monkeypatch.setattr(config_access, "run_unelevated", network.rpc)
    monkeypatch.setattr(config_access, "run_posix", lambda *a, **kw: pytest.fail("昇格経路を使用"))
    network.launch("b", "first")
    with pytest.raises(ValueError, match="登録"):
        config_access.wallet_rpc("other", {})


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
        assert retried == first
    assert network.spending["b"].reserved_usd("claude") == 5


def test_monday_peer_cannot_join_until_weeks_match(network, monkeypatch):
    snapshot = network.snapshot

    def mismatched(host, **kwargs):
        data, runner = snapshot(host, **kwargs)
        data["payg_budget"]["claude"]["week_start"] = (payg_budget.week_start_jst() + datetime.timedelta(days=1)).isoformat()
        return data, runner

    monkeypatch.setattr(config_access, "remote_snapshot", mismatched)
    with pytest.raises(payg_spending.Refused):
        network.launch("b", "old-week")
    monkeypatch.setattr(config_access, "remote_snapshot", snapshot)
    network.launch("b", "current-week")


def test_representative_queries_each_host_once_per_reservation(network, monkeypatch):
    queried = []
    snapshot = network.snapshot

    def counted(host, **kwargs):
        queried.append((network.current.get(), host))
        return snapshot(host, **kwargs)

    monkeypatch.setattr(config_access, "remote_snapshot", counted)
    network.current.set("a")
    status = config_resolution.payg_budget_status("claude", refresh_peers=True, include_reservations=False)
    queried.clear()
    payg_remote.reserve(status, 5, 0)
    assert queried == [("a", "b"), ("b", "a")]


def test_host_registered_while_waiting_to_issue_is_not_left_out(network, monkeypatch):
    acquire = payg_remote.acquire_lock

    def register(handle):
        acquire(handle)
        network.hosts["a"].append("c")

    monkeypatch.setattr(payg_remote, "acquire_lock", register)
    with pytest.raises(payg_spending.Refused):
        network.launch("a", "first")
    assert network.spending["a"].reserved_usd("claude") == 0


@pytest.mark.parametrize("destination", ["another", ""])
def test_departure_needs_a_new_week_and_clear_old_wallet(network, monkeypatch, destination):
    week = payg_budget.week_start_jst()
    previous = week - datetime.timedelta(days=7)
    monkeypatch.setattr(payg_budget, "week_start_jst", lambda now=None: previous)
    network.used["a"] = 0
    active = network.launch("b", "old")
    network.current.set("a")
    network.accounts["b"] = destination

    def blocked():
        status = config_resolution.payg_budget_status("claude", refresh_peers=True)
        assert status.shared_unresolved and not status.allowed
        with pytest.raises(payg_spending.Refused):
            network.launch("a", "next")

    blocked()
    monkeypatch.setattr(payg_budget, "week_start_jst", lambda now=None: week)
    blocked()
    peer = network.spending["b"]
    peer.end(active, "finished")
    _charge(monkeypatch, 1)
    blocked()
    monkeypatch.setattr(payg_budget, "week_start_jst", lambda now=None: week + datetime.timedelta(days=14))
    nonce = peer.claim("claude", ("a", "b"), 5, 0)
    blocked()
    peer.withdraw(nonce)
    network.offline.add(("a", "b"))
    blocked()
    network.offline.clear()
    status = config_resolution.payg_budget_status("claude", refresh_peers=True)
    assert status.allowed and not status.requires_shared_authority
    network.launch("a", "next")
    network.hosts["a"] = []
    assert config_resolution.payg_budget_status("claude").allowed


def test_rejoining_during_departure_invalidates_the_old_reply(network, monkeypatch):
    week = payg_budget.week_start_jst()
    network.used["a"] = 0
    network.accounts["b"] = "team"
    original = network.rpc

    def status():
        return config_resolution.payg_budget_status("claude", refresh_peers=True)

    assert status().wallet_protocol
    network.accounts["b"] = "other"
    assert not status().allowed
    monkeypatch.setattr(payg_budget, "week_start_jst", lambda now=None: week + datetime.timedelta(days=7))

    def rejoin(*args, **kwargs):
        result = original(*args, **kwargs)
        network.accounts["b"] = "team"
        assert status().wallet_protocol
        network.accounts["b"] = "other"
        return result

    monkeypatch.setattr(config_access, "run_posix", rejoin)
    assert not status().allowed
    assert ("a", "b", "departure") in network.calls
    monkeypatch.setattr(config_access, "run_posix", original)
    assert not status().allowed
    monkeypatch.setattr(payg_budget, "week_start_jst", lambda now=None: week + datetime.timedelta(days=14))
    standalone = status()
    assert standalone.allowed and not standalone.requires_shared_authority
    network.accounts["b"] = "team"
    assert status().wallet_protocol
    with pytest.raises(payg_spending.Refused, match="参加端末"):
        network.spending["a"].open(standalone, launch="stale", turn="1", model="sonnet", role="delegate")
