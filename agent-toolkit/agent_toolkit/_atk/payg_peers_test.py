from __future__ import annotations

import json
import subprocess
import typing
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
import quart

from agent_toolkit._atk import config, config_resolution, config_usage, payg_peers
from agent_toolkit._atk.serve import remote_reads, usage_routes
from agent_toolkit._atk.ssh import config_access, ssh_mux, ssh_transport
from agent_toolkit._common import payg_budget, payg_spending
from agent_toolkit._testing import usage_routes_support
from agent_toolkit._testing.config_support import _main

usage_client = usage_routes_support.usage_client


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_peers, "_cache", {})
    monkeypatch.setattr(payg_budget, "_spend_cache", {})


def _remote(
    monkeypatch: pytest.MonkeyPatch, budgets: dict[str, dict[str, typing.Any] | Exception], engine: str = "claude"
) -> list[str]:
    contacted: list[str] = []

    def snapshot(host: str, **_options: bool) -> tuple[dict[str, typing.Any], None]:
        contacted.append(host)
        value = budgets[host]
        if isinstance(value, Exception):
            raise value
        return {"settings": {}, "payg_budget": {engine: value}}, None

    monkeypatch.setattr(config_access, "remote_snapshot", snapshot)
    return contacted


def _budget(account: str, used: float, **extra: typing.Any) -> dict[str, typing.Any]:
    return {
        "account": account,
        "used_usd": used,
        "budget_usd": 10.0,
        "unlimited": False,
        "week_start": payg_budget.week_start_jst().isoformat(),
        **extra,
    }


def test_parse_account_strips_and_rejects_unprintable() -> None:
    assert payg_budget.parse_account("  team  ") == "team"
    assert not payg_budget.parse_account("")
    with pytest.raises(ValueError, match="64文字以内"):
        payg_budget.parse_account("a\nb")
    with pytest.raises(ValueError, match="64文字以内"):
        payg_budget.parse_account("x" * 65)


def test_same_account_hosts_are_summed_into_the_budget_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 6.0)
    _remote(
        monkeypatch,
        {
            "peer": _budget("team", 9.0, own_used_usd=5.0),
            "other": _budget("solo", 100.0),
            "legacy": {"used_usd": 100.0, "week_start": payg_budget.week_start_jst().isoformat()},
        },
    )
    local = payg_budget.check_payg_budget("claude", "10", account="team")
    assert local.allowed

    shared = payg_peers.shared_status(local, ("peer", "other", "legacy"))

    assert shared.used_usd == 11.0
    assert shared.own_used_usd == 6.0
    assert shared.shared_hosts == ("peer",)
    assert not shared.allowed
    assert shared.to_json()["own_used_usd"] == 6.0


@pytest.mark.parametrize("engine", payg_budget.ENGINES)
def test_budget_mismatch_uses_the_smallest_limit_on_every_host(monkeypatch: pytest.MonkeyPatch, engine: str) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 6.0)
    decisions = []
    for own, peer in (("10", 20.0), ("20", 10.0)):
        monkeypatch.setattr(payg_peers, "_cache", {})
        _remote(monkeypatch, {"peer": _budget("team", 6.0, budget_usd=peer)}, engine)
        shared = payg_peers.shared_status(payg_budget.check_payg_budget(engine, own, account="team"), ("peer",))
        decisions.append((shared.allowed, shared.budget_usd, shared.used_usd))
        assert dict(shared.budget_settings) == {"": own, "peer": f"{peer:g}"}
        assert config_usage.payg_share_lines(shared) == ["アカウントteam: peerの使用額を合算"]

    assert decisions == [(False, 10.0, 12.0), (False, 10.0, 12.0)]


def test_unlimited_peer_does_not_lift_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 6.0)
    _remote(monkeypatch, {"peer": _budget("team", 6.0, budget_usd=None, unlimited=True)})

    shared = payg_peers.shared_status(payg_budget.check_payg_budget("claude", "10", account="team"), ("peer",))

    assert (shared.allowed, shared.budget_usd, shared.unlimited) == (False, 10.0, False)
    assert dict(shared.budget_settings) == {"": "10", "peer": "unlimited"}


def test_unreachable_host_keeps_the_last_fetched_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 6.0)
    local = payg_budget.check_payg_budget("claude", "10", account="team")
    _remote(monkeypatch, {"peer": _budget("team", 6.0)})
    assert not payg_peers.shared_status(local, ("peer",)).allowed

    monkeypatch.setattr(payg_peers, "_cache", {})
    _remote(monkeypatch, {"peer": ValueError("SSH先に接続できません")})
    down = payg_peers.shared_status(local, ("peer",))

    assert (down.allowed, down.used_usd, down.shared_hosts) == (False, 12.0, ("peer",))
    assert [host for host, _at in down.stale_hosts] == ["peer"]
    assert any("peerは確認不能（最終取得 " in line for line in config_usage.payg_share_lines(down))
    assert down.to_json()["stale_hosts"][0]["host"] == "peer"

    monkeypatch.setattr(payg_peers, "_cache", {})
    _remote(monkeypatch, {"peer": _budget("team", 7.0)})
    recovered = payg_peers.shared_status(local, ("peer",))

    assert (recovered.allowed, recovered.used_usd, recovered.stale_hosts) == (False, 13.0, ())


def test_never_fetched_host_is_excluded_and_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 6.0)
    _remote(monkeypatch, {"peer": _budget("team", 1.0), "down": ValueError("SSH先に接続できません")})
    local = payg_budget.check_payg_budget("claude", "10", account="team")

    shared = payg_peers.shared_status(local, ("peer", "down"))

    assert (shared.allowed, shared.used_usd) == (True, 7.0)
    assert (shared.shared_hosts, shared.missing_hosts) == (("peer",), ("down",))
    assert any("downの使用額を取得できない" in line for line in config_usage.payg_share_lines(shared))


def test_host_that_moved_to_another_account_is_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 6.0)
    local = payg_budget.check_payg_budget("claude", "10", account="team")
    _remote(monkeypatch, {"peer": _budget("team", 6.0)})
    payg_peers.shared_status(local, ("peer",))
    monkeypatch.setattr(payg_peers, "_cache", {})
    _remote(monkeypatch, {"peer": _budget("solo", 6.0)})
    payg_peers.shared_status(local, ("peer",))
    monkeypatch.setattr(payg_peers, "_cache", {})
    _remote(monkeypatch, {"peer": ValueError("SSH先に接続できません")})

    shared = payg_peers.shared_status(local, ("peer",))

    assert (shared.allowed, shared.used_usd, shared.missing_hosts) == (True, 6.0, ("peer",))


def test_other_week_is_not_summed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 1.0)
    _remote(monkeypatch, {"peer": {**_budget("team", 50.0), "week_start": "2000-01-03T00:00:00+09:00"}})

    shared = payg_peers.shared_status(payg_budget.check_payg_budget("claude", "10", account="team"), ("peer",))

    assert shared.used_usd == 1.0
    assert shared.missing_hosts == ("peer",)


def test_without_account_no_host_is_contacted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 1.0)
    contacted = _remote(monkeypatch, {"peer": _budget("", 50.0)})

    shared = payg_peers.shared_status(payg_budget.check_payg_budget("claude", "10"), ("peer",))

    assert shared.used_usd == 1.0
    assert contacted == []


def test_peer_usage_is_reused_within_the_spend_cache_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 1.0)
    contacted = _remote(monkeypatch, {"peer": _budget("team", 2.0)})
    local = payg_budget.check_payg_budget("claude", "10", account="team")

    payg_peers.shared_status(local, ("peer",))
    payg_peers.shared_status(local, ("peer",))

    assert contacted == ["peer"]


def test_snapshot_reports_own_usage_and_gate_sums_peers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 4.0)
    config.save_mutable_settings(
        {"claude_payg_weekly_budget_usd": "10", "claude_payg_account": "team", "remote_hosts": '["peer"]'}
    )
    _remote(monkeypatch, {"peer": _budget("team", 7.0)})

    own = config.payg_budget_status("claude", include_peers=False)
    gate = config.payg_budget_status("claude")

    assert (own.used_usd, own.allowed, own.account) == (4.0, True, "team")
    assert (gate.used_usd, gate.allowed, gate.shared_hosts) == (11.0, False, ("peer",))


def _peer(used: float, fetched_at: float) -> payg_budget.PeerUsage:
    return payg_budget.PeerUsage(host="peer", used_usd=used, budget_usd=10.0, unlimited=False, fetched_at=fetched_at)


def test_older_observation_saved_later_does_not_overwrite_the_newer_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 6.0)
    week = payg_budget.week_start_jst().isoformat()
    payg_peers._save("claude", "team", week, [_peer(6.0, 2.0)], ())
    payg_peers._save("claude", "team", week, [_peer(2.0, 1.0)], ())

    assert payg_peers.stored_peers("claude", "team", week)["peer"].used_usd == 6.0
    _remote(monkeypatch, {"peer": ValueError("SSH先に接続できません")})
    down = payg_peers.shared_status(payg_budget.check_payg_budget("claude", "10", account="team"), ("peer",))
    assert (down.allowed, down.used_usd) == (False, 12.0)


def test_older_observation_saved_after_leaving_does_not_restore_the_peer() -> None:
    week = payg_budget.week_start_jst().isoformat()
    payg_peers._save("claude", "team", week, [_peer(6.0, 1.0)], ())
    payg_peers._save("claude", "team", week, [], (("peer", 3.0),))
    payg_peers._save("claude", "team", week, [_peer(6.0, 2.0)], ())

    assert not payg_peers.stored_peers("claude", "team", week)

    payg_peers._save("claude", "team", week, [_peer(4.0, 4.0)], ())
    assert payg_peers.stored_peers("claude", "team", week)["peer"].used_usd == 4.0


def test_peer_removed_from_remote_hosts_leaves_screen_but_does_not_promote_local_issuer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 6.0)
    config.save_mutable_settings(
        {"claude_payg_weekly_budget_usd": "10", "claude_payg_account": "team", "remote_hosts": '["peer"]'}
    )
    _remote(monkeypatch, {"peer": _budget("team", 6.0)})
    assert not config.payg_budget_status("claude").allowed
    assert _shown_peer_hosts() == ["peer"]

    config.save_mutable_settings({"remote_hosts": "[]"})
    monkeypatch.setattr(payg_peers, "_cache", {})

    gate = config.payg_budget_status("claude")
    assert (gate.allowed, gate.used_usd, gate.shared_hosts) == (False, 6.0, ())
    assert _shown_peer_hosts() == []


def test_recheck_remote_membership_before_launch(monkeypatch):
    config.save_mutable_settings(
        {"claude_payg_weekly_budget_usd": "100", "claude_payg_account": "team", "remote_hosts": '["peer"]'}
    )
    _remote(monkeypatch, {"peer": _budget("solo", 0)})
    assert config.payg_budget_status("claude").allowed
    contacted = _remote(monkeypatch, {"peer": _budget("team", 0)})
    with pytest.raises(payg_spending.Refused):
        config_resolution.open_payg_turn("claude", launch="new", turn="1", model="sonnet", role="delegate")
    assert contacted == ["peer"]
    assert not config.payg_budget_status("claude").allowed


@pytest.mark.parametrize("connected", [True, False])
def test_two_hosts_without_authenticated_issuer_cannot_spend_independently(tmp_path, monkeypatch, connected):
    contacted = _remote(
        monkeypatch, {host: _budget("team", 0, budget_usd=100) if connected else OSError() for host in ("a", "b")}
    )
    wallets = {host: payg_spending.Spending(tmp_path / host, host) for host in ("a", "b")}
    for wallet in wallets.values():
        monkeypatch.setattr(wallet, "estimate_usd", lambda *a: 5.0)
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda *a, **kw: 95.0)
    ready = Barrier(2)

    def launch(host, other):
        status = payg_peers.shared_status(payg_budget.check_payg_budget("claude", "100", account="team"), (other,))
        ready.wait()
        with pytest.raises(payg_spending.Refused):
            wallets[host].open(status, launch=host, turn="1", model="sonnet", role="delegate")
        return wallets[host].reserved_usd("claude")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(launch, host, peer) for host, peer in (("a", "b"), ("b", "a"))]
        assert [r.result() for r in results] == [0, 0]
    assert sorted(contacted) == ["a", "b"]


@pytest.mark.parametrize("broken", ["{", "[]", "{}", '{"claude":{"team":null}}'])
def test_broken_peer_cache_cannot_promote_a_former_member(monkeypatch, broken):
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda *a, **kw: 0)
    _remote(monkeypatch, {"peer": _budget("team", 0)})
    local = payg_budget.check_payg_budget("claude", "100", account="team")
    assert payg_peers.shared_status(local, ("peer",)).requires_shared_authority
    payg_peers.store_path().write_text(broken, encoding="utf-8")
    assert payg_peers.shared_status(local, ()).requires_shared_authority
    other = payg_peers.shared_status(payg_budget.check_payg_budget("codex", "100", account="solo"), ())
    unreadable = broken in {"{", "[]"}
    assert other.requires_shared_authority is unreadable
    assert payg_peers.cached_unresolved("codex", "solo", {}) is unreadable
    if unreadable:
        with pytest.raises(payg_spending.Refused):
            payg_spending.default().open(other, launch="new", turn="1", model=None, role="delegate")


@pytest.mark.parametrize("transport_type", [ssh_transport._Transport, ssh_mux.MuxTransport], ids=["posix", "windows"])  # noqa: SLF001
@pytest.mark.asyncio
async def test_peer_usage_in_serve_uses_the_shared_connection(
    monkeypatch: pytest.MonkeyPatch, transport_type: type[ssh_transport._Transport | ssh_mux.MuxTransport]
) -> None:
    commands: list[list[str]] = []
    socket = "/run/shared" if transport_type is ssh_transport._Transport else ssh_mux.TOKEN_PREFIX + "shared"  # noqa: SLF001

    def run(command: list[str], **_options: typing.Any) -> subprocess.CompletedProcess[bytes]:
        commands.append(command)
        body = json.dumps({"settings": {}, "payg_budget": {"claude": _budget("team", 5.0)}}).encode()
        return subprocess.CompletedProcess(command, 0, b"Linux\n" if command[-1] == "uname -s" else body, b"")

    monkeypatch.setattr(config_access, "run_with_timeout", run)
    monkeypatch.setattr(ssh_mux, "run", run)
    monkeypatch.setattr(transport_type, "path", lambda _self, _host, _timeout: socket)
    app = quart.Quart(__name__)
    app.extensions[ssh_transport._APP_KEY] = object.__new__(transport_type)  # noqa: SLF001
    week = payg_budget.week_start_jst().isoformat()
    async with app.app_context():
        peers, missing = await remote_reads.run(app, payg_peers.peer_usage, "claude", "team", week, ("first", "second"))
    assert ([peer.used_usd for peer in peers], missing) == ([5.0, 5.0], ())
    assert len(commands) == 4
    assert all(command[1:3] == ["-S", socket] for command in commands)

    commands.clear()
    payg_peers.peer_usage("claude", "team", week, ("first",), refresh=True)
    assert len(commands) == 2 and all("-S" not in command for command in commands)


def _shown_peer_hosts() -> list[str]:
    budget = usage_routes._payg_budgets()["claude"]
    assert not isinstance(budget, Exception)
    return [peer["host"] for peer in budget["peers"]]


@pytest.mark.asyncio
async def test_unresolved_membership_blocks_usage_in_cli_and_screen(usage_client, tmp_path, monkeypatch, capsys):
    config.save_mutable_settings(
        {"claude_payg_weekly_budget_usd": "100", "claude_payg_account": "team", "remote_hosts": '["peer"]'}
    )
    _remote(monkeypatch, {"peer": _budget("team", 1.0)})
    config.payg_budget_status("claude")
    config.save_mutable_settings({"remote_hosts": "[]"})
    assert _main(tmp_path, "config", "usage") == 0
    report = capsys.readouterr().out
    assert "共有" in report and "従量課金を使えません" in report
    assert _main(tmp_path, "config", "usage", "--json") == 0
    budget = json.loads(capsys.readouterr().out)["payg_budget"]["claude"]
    assert not budget["allowed"] and budget["reason"] in report
    await usage_routes_support.tick(usage_client, "budget")
    display = await (await usage_client.get("/api/usage")).get_json()
    assert display["payg_snapshot"]["budgets"]["claude"]["reason"] == budget["reason"]
