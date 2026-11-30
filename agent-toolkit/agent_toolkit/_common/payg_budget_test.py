from __future__ import annotations

import datetime

import pytest

from agent_toolkit._common import payg_budget


def test_parse_and_normalize_budget() -> None:
    assert payg_budget.parse_budget("0") == 0.0
    assert payg_budget.parse_budget("30") == 30.0
    assert payg_budget.parse_budget("12.5") == 12.5
    assert payg_budget.parse_budget("unlimited") is None
    assert payg_budget.normalize_budget("0.0") == "0"
    assert payg_budget.normalize_budget("30.0") == "30"
    assert payg_budget.normalize_budget("12.50") == "12.5"
    assert payg_budget.normalize_budget(" unlimited ") == "unlimited"

    for invalid in ("-1", "nan", "inf", "abc", ""):
        with pytest.raises(ValueError):
            payg_budget.parse_budget(invalid)


def test_week_start_jst_is_monday_midnight() -> None:
    sunday = datetime.datetime(2026, 12, 6, 23, 30, tzinfo=payg_budget.JST)
    start = payg_budget.week_start_jst(sunday)
    assert start == datetime.datetime(2026, 11, 30, 0, 0, tzinfo=payg_budget.JST)


def test_check_payg_budget_zero_skips_spend_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def fail_scan(**_kwargs: object) -> float:
        nonlocal called
        called = True
        return 999.0

    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", fail_scan)
    status = payg_budget.check_payg_budget("0")
    assert not called
    assert not status.allowed
    assert status.budget_usd == 0.0
    assert status.used_usd == 0.0


def test_check_payg_budget_enforces_limit_and_unlimited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda **_kwargs: 25.0)
    within = payg_budget.check_payg_budget("30")
    assert within.allowed
    assert within.remaining_usd == 5.0

    exceeded = payg_budget.check_payg_budget("25")
    assert not exceeded.allowed
    assert exceeded.remaining_usd == 0.0

    unlimited = payg_budget.check_payg_budget("unlimited")
    assert unlimited.allowed
    assert unlimited.unlimited
    assert unlimited.remaining_usd is None
