from __future__ import annotations

import typing

import pytest

from agent_toolkit._atk import config, payg_peers
from agent_toolkit._atk.serve import settings_routes
from agent_toolkit._common import payg_budget


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_peers, "_cache", {})
    monkeypatch.setattr(payg_budget, "_spend_cache", {})


def _remote(monkeypatch: pytest.MonkeyPatch, budgets: dict[str, dict[str, typing.Any] | Exception]) -> list[str]:
    contacted: list[str] = []

    def snapshot(host: str, **_options: bool) -> tuple[dict[str, typing.Any], None]:
        contacted.append(host)
        value = budgets[host]
        if isinstance(value, Exception):
            raise value
        return {"settings": {}, "payg_budget": {"claude": value}}, None

    monkeypatch.setattr(settings_routes, "_remote_snapshot", snapshot)
    return contacted


def _budget(account: str, used: float, **extra: typing.Any) -> dict[str, typing.Any]:
    return {"account": account, "used_usd": used, "week_start": payg_budget.week_start_jst().isoformat(), **extra}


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
            # 接続先が合算した値（used_usd）ではなく、接続先自身の使用額（own_used_usd）を使う。 pyfltr: allow-comment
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


def test_unreachable_host_falls_back_to_the_local_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 6.0)
    _remote(monkeypatch, {"peer": _budget("team", 5.0), "down": ValueError("SSH先に接続できません")})
    local = payg_budget.check_payg_budget("claude", "10", account="team")

    shared = payg_peers.shared_status(local, ("peer", "down"))

    assert shared.used_usd == 6.0
    assert shared.allowed
    assert shared.shared_failures == ("down",)
    assert not shared.shared_hosts


def test_other_week_is_not_summed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 1.0)
    _remote(monkeypatch, {"peer": {**_budget("team", 50.0), "week_start": "2000-01-03T00:00:00+09:00"}})

    shared = payg_peers.shared_status(payg_budget.check_payg_budget("claude", "10", account="team"), ("peer",))

    assert shared.used_usd == 1.0
    assert shared.shared_failures == ("peer",)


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
