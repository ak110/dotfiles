from __future__ import annotations

import datetime
import pathlib
import types
from typing import Any, cast

import pytest

from agent_toolkit._atk import config_resolution, run_skill_execution
from agent_toolkit._common import claude_connection, payg_budget, payg_ledgers, payg_spending

_NOW = datetime.datetime(2026, 12, 9, 10, tzinfo=payg_budget.JST)


@pytest.fixture(name="spending")
def _spending_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> payg_spending.Spending:
    spending = payg_spending.Spending(tmp_path / "wallet", "host-a", clock=lambda: _NOW)
    monkeypatch.setattr(payg_spending, "_default", spending)
    monkeypatch.setattr(spending, "estimate_usd", lambda _engine, _model, _role: 10.0)

    def status(engine: str, **_kwargs: object) -> payg_budget.PaygBudgetStatus:
        return payg_budget.PaygBudgetStatus(
            engine=engine,
            raw="15",
            budget_usd=15.0,
            unlimited=False,
            used_usd=0.0,
            week_start=payg_budget.week_start_jst(_NOW),
            allowed=True,
        )

    monkeypatch.setattr(config_resolution, "payg_budget_status", status)
    return spending


def _writer(session_id: str | None) -> Any:
    return cast(Any, types.SimpleNamespace(record=types.SimpleNamespace(session_id=session_id)))


def test_subscription_launch_does_not_reserve(spending: payg_spending.Spending) -> None:
    connection = claude_connection.Connection("subscription")
    assert run_skill_execution._open_payg_turn("claude", "claude-opus-5-5", connection, None, "s") is None
    assert spending.reserved_usd("claude") == 0.0


@pytest.mark.parametrize("launched", [False, True])
def test_payg_launch_reserves_then_releases_or_settles(
    spending: payg_spending.Spending, monkeypatch: pytest.MonkeyPatch, launched: bool
) -> None:
    charges = payg_ledgers.Charges({"r": (_NOW.timestamp(), 2.0)}, True)
    monkeypatch.setattr(payg_ledgers, "session_charges", lambda *_args, **_kwargs: {"orchestrator-session": charges})
    connection = claude_connection.Connection("payg", "payg.env")
    turn = run_skill_execution._open_payg_turn("claude", "claude-opus-5-5", connection, None, "orchestrator-session")
    assert turn is not None
    with pytest.raises(payg_spending.Refused):
        run_skill_execution._open_payg_turn("claude", "claude-opus-5-5", connection, None, "second")
    run_skill_execution._settle_payg_turn(turn, [True] if launched else [], _writer("orchestrator-session"))
    assert spending.reserved_usd("claude") == 0.0
    run_skill_execution._open_payg_turn("claude", "claude-opus-5-5", connection, None, "third")
