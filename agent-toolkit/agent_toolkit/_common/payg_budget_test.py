from __future__ import annotations

import datetime

import pytest

from agent_toolkit._common import payg_budget, session_registry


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

    def fail_scan(_engine: str, **_kwargs: object) -> float:
        nonlocal called
        called = True
        return 999.0

    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", fail_scan)
    status = payg_budget.check_payg_budget("claude", "0")
    assert not called
    assert not status.allowed
    assert status.budget_usd == 0.0
    assert status.used_usd == 0.0


def test_check_payg_budget_enforces_limit_and_unlimited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 25.0)
    within = payg_budget.check_payg_budget("codex", "30")
    assert within.allowed
    assert within.remaining_usd == 5.0

    exceeded = payg_budget.check_payg_budget("codex", "25")
    assert not exceeded.allowed
    assert exceeded.remaining_usd == 0.0

    unlimited = payg_budget.check_payg_budget("codex", "unlimited")
    assert unlimited.allowed
    assert unlimited.unlimited
    assert unlimited.remaining_usd is None


def _record(
    engine: str, *, claude_connection: str | None = None, codex_model_provider: str | None = None
) -> session_registry.ResumeInfo:
    return session_registry.ResumeInfo(
        engine=engine,
        cwd="/work",
        model=None,
        effort=None,
        model_type=None,
        launch_kind="delegate",
        turn_seq=1,
        status="completed",
        claude_connection=claude_connection,
        codex_model_provider=codex_model_provider,
    )


def test_payg_records_are_counted_only_for_their_own_product() -> None:
    claude_payg = _record("claude", claude_connection="payg")
    codex_payg = _record("codex", codex_model_provider="my-payg")
    for engine, record, counted in (
        ("claude", claude_payg, True),
        ("claude", codex_payg, False),
        ("codex", codex_payg, True),
        ("codex", claude_payg, False),
    ):
        assert payg_budget._is_payg_record(record, engine=engine, codex_payg_provider="my-payg") is counted
