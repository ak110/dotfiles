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
from agent_toolkit._testing.config_support import observe_stopping_subscriptions

_NOW = datetime.datetime(2026, 12, 9, 10, tzinfo=payg_budget.JST)
_PROVIDER = "payg-test-provider"


@pytest.fixture(name="spending")
def _spending_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> payg_spending.Spending:
    observe_stopping_subscriptions()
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


async def _launch_claude(
    backend: claude.ClaudeServerManager, tmp_path: pathlib.Path, session_id: str | None
) -> state.SessionState:
    return await backend._start_owned_task(
        "開始",
        str(tmp_path),
        "claude-opus-5-5",
        None,
        session_id=session_id,
        model_type=None,
        launch_kind="delegate",
        excluded_candidates=frozenset(),
        turn_seq=1,
        connection_kind="payg",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", [None, "claude-session"])
@pytest.mark.parametrize("fails", [False, True])
async def test_claude_payg_start_reserves_and_releases_on_launch_failure(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    spending: payg_spending.Spending,
    fails: bool,
    session_id: str | None,
) -> None:
    _budget(monkeypatch, 100.0)
    started = state.SessionState("claude-session", str(tmp_path), engine="claude", claude_connection="payg")

    async def start(*_args: Any, **_kwargs: Any) -> state.SessionState:
        if fails:
            raise RuntimeError("初期化に失敗")
        return started

    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        monkeypatch.setattr(backend, "_start_reserved_task", start)
        launch = _launch_claude(backend, tmp_path, session_id)
        if fails:
            with pytest.raises(RuntimeError):
                await launch
        else:
            assert (await launch).payg_turn is not None
    spending.settle()
    assert spending.reserved_usd("claude", "") == (0.0 if fails else 10.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", [None, "resume"])
@pytest.mark.parametrize("error", [claude.SessionOwnerGoneError, OSError, asyncio.CancelledError])
async def test_claude_ambiguous_initial_query(tmp_path, monkeypatch, spending, session_id, error):
    _budget(monkeypatch, 100)

    async def start(*args, diagnostic, **kwargs):
        diagnostic.stage = "query_sent"
        raise error("送信後")

    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        monkeypatch.setattr(backend, "_start_reserved_task", start)
        with pytest.raises(error):
            await _launch_claude(backend, tmp_path, session_id)
    spending.settle()
    assert spending.reserved_usd("claude", "") == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, claude.SessionOwnerGoneError, OSError, asyncio.CancelledError])
async def test_claude_next_query_releases_only_before_dispatch(tmp_path, monkeypatch, spending, error):
    _budget(monkeypatch, 100)
    session = state.SessionState("s", str(tmp_path), engine="claude", claude_connection="payg")
    session.status = "completed"
    monkeypatch.setattr(claude.claude_connection, "outside_order", lambda *a: False)
    monkeypatch.setattr(claude, "_returns_to_subscription", lambda *a: False)
    channel = claude._CommandChannel()

    def send(*args, **kwargs):
        if error is None:
            raise claude.SessionOwnerGoneError("未送信")
        future = asyncio.get_running_loop().create_future()
        future.set_exception(error("送信後"))
        return future

    monkeypatch.setattr(channel, "send", send)
    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        backend._channels[session.session_id] = channel
        with pytest.raises(error or claude.SessionOwnerGoneError):
            await backend.send_message(session, "続行")
    spending.settle()
    assert spending.reserved_usd("claude", "") == (10 if error else 0)


@pytest.mark.asyncio
async def test_codex_ambiguous_start_keeps_reservation(tmp_path, monkeypatch, spending):
    _budget(monkeypatch, 100)
    client = _TierClient()
    original = client.request

    async def send(method, params=None, **kwargs):
        result = await original(method, params, **kwargs)
        if method == "turn/start":
            raise OSError("送信後")
        return result

    monkeypatch.setattr(client, "request", send)
    async with subject.AppServerManager({}, asyncio.Condition()) as manager:
        with pytest.raises(OSError, match="送信後"):
            await manager._start_turn(_codex_session(tmp_path), "続ける", cast(Any, client))
    spending.settle()
    assert spending.reserved_usd("codex", "") == 10


@pytest.mark.asyncio
async def test_recheck_workspace_credits_before_sending_next_turn(tmp_path, spending):
    from agent_toolkit._common import usage_settings

    client = _TierClient()
    session = _codex_session(tmp_path, provider="openai")
    usage_settings.record_metadata("codex", {"individual_limit": None, "credits": {"hasCredits": True, "unlimited": False}})
    async with subject.AppServerManager({}, asyncio.Condition()) as manager:
        with pytest.raises(ValueError, match="支払い区分"):
            await manager._start_turn(session, "続ける", cast(Any, client))
    assert not [method for method, _ in client.requests if method == "turn/start"]
    assert spending.reserved_usd("codex", "") == 0
