from __future__ import annotations

import asyncio
import datetime
import pathlib
from typing import Any, cast

import pytest

from agent_toolkit._agents_server import claude, state
from agent_toolkit._agents_server import codex as subject
from agent_toolkit._atk import config_resolution
from agent_toolkit._common import payg_budget, payg_spending
from agent_toolkit._testing.codex_backend_support import _TierClient

_NOW = datetime.datetime(2026, 12, 9, 10, tzinfo=payg_budget.JST)
_PROVIDER = "payg-test-provider"


@pytest.fixture(name="spending")
def _spending_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> payg_spending.Spending:
    spending = payg_spending.Spending(tmp_path / "wallet", "host-a", clock=lambda: _NOW)
    monkeypatch.setattr(payg_spending, "_default", spending)
    monkeypatch.setattr(spending, "estimate_usd", lambda _engine, _model, _role: 10.0)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_PROVIDER", _PROVIDER)
    return spending


def _budget(monkeypatch: pytest.MonkeyPatch, budget: float) -> None:
    def status(engine: str, **_kwargs: object) -> payg_budget.PaygBudgetStatus:
        return payg_budget.PaygBudgetStatus(
            engine=engine,
            raw=str(budget),
            budget_usd=budget,
            unlimited=False,
            used_usd=0.0,
            week_start=payg_budget.week_start_jst(_NOW),
            allowed=budget > 0,
        )

    monkeypatch.setattr(config_resolution, "payg_budget_status", status)


def _codex_session(tmp_path: pathlib.Path, provider: str = _PROVIDER) -> state.SessionState:
    return state.SessionState("payg-thread", str(tmp_path), engine="codex", model="gpt-6.2-sol", codex_state_provider=provider)


@pytest.mark.asyncio
async def test_codex_payg_turn_reserves_before_start_and_settles_on_completion(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, spending: payg_spending.Spending
) -> None:
    _budget(monkeypatch, 100.0)
    monkeypatch.setattr(payg_budget, "session_charges_usd", lambda *_args, **_kwargs: {datetime.date(2026, 12, 7): 3.0})
    client = _TierClient()
    async with subject.AppServerManager({}, asyncio.Condition()) as manager:
        session = _codex_session(tmp_path)
        await manager._start_turn(session, "続ける", cast(Any, client))
    assert session.payg_turn is not None
    assert spending.reserved_usd("codex", "") == 10.0
    session.record_turn_completed()
    assert session.payg_turn is None
    spending.settle()
    assert spending.reserved_usd("codex", "") == 0.0


@pytest.mark.asyncio
async def test_codex_payg_turn_is_not_started_without_budget(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, spending: payg_spending.Spending
) -> None:
    _budget(monkeypatch, 0.0)
    client = _TierClient()
    async with subject.AppServerManager({}, asyncio.Condition()) as manager:
        with pytest.raises(payg_spending.Refused):
            await manager._start_turn(_codex_session(tmp_path), "続ける", cast(Any, client))
    assert not [method for method, _ in client.requests if method == "turn/start"]
    assert spending.reserved_usd("codex", "") == 0.0


@pytest.mark.asyncio
async def test_codex_turn_not_sent_releases_the_reservation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, spending: payg_spending.Spending
) -> None:
    _budget(monkeypatch, 100.0)
    client = _TierClient()
    original = client.request

    async def refuse(method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        if method == "turn/start":
            raise OSError("turn/startの送信前に接続を失った")
        return await original(method, params, **kwargs)

    monkeypatch.setattr(client, "request", refuse)
    async with subject.AppServerManager({}, asyncio.Condition()) as manager:
        session = _codex_session(tmp_path)
        with pytest.raises(OSError, match="送信前"):
            await manager._start_turn(session, "続ける", cast(Any, client))
    assert session.payg_turn is None
    assert spending.reserved_usd("codex", "") == 10.0
    spending.settle()
    assert spending.reserved_usd("codex", "") == 0.0


@pytest.mark.asyncio
async def test_codex_subscription_turn_does_not_touch_the_wallet(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, spending: payg_spending.Spending
) -> None:
    _budget(monkeypatch, 0.0)
    client = _TierClient()
    async with subject.AppServerManager({}, asyncio.Condition()) as manager:
        session = _codex_session(tmp_path, provider="openai")
        await manager._start_turn(session, "続ける", cast(Any, client))
    assert session.payg_turn is None
    assert spending.reserved_usd("codex", "") == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_claude_payg_start_reserves_and_releases_on_launch_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, spending: payg_spending.Spending, fails: bool
) -> None:
    _budget(monkeypatch, 100.0)
    started = state.SessionState("claude-session", str(tmp_path), engine="claude", claude_connection="payg")

    async def start(*_args: Any, **_kwargs: Any) -> state.SessionState:
        if fails:
            raise RuntimeError("初期化に失敗")
        return started

    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        monkeypatch.setattr(backend, "_start_reserved_task", start)
        launch = backend._start_owned_task(
            "開始",
            str(tmp_path),
            "claude-opus-5-5",
            None,
            session_id=None,
            model_type=None,
            launch_kind="delegate",
            excluded_candidates=frozenset(),
            turn_seq=1,
            connection_kind="payg",
        )
        if fails:
            with pytest.raises(RuntimeError):
                await launch
        else:
            assert (await launch).payg_turn is not None
    spending.settle()
    assert spending.reserved_usd("claude", "") == (0.0 if fails else 10.0)
