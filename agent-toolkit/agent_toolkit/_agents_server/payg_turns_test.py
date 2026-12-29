from __future__ import annotations

import asyncio
import datetime
import pathlib
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import (
    claude,
    claude_turns,
    connection_plan,
    resume_waits,
    session_errors,
    shared_roots,
    state,
    turn_state,
)
from agent_toolkit._agents_server import codex as subject
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.claude_channels import ChildCompletionDelivery
from agent_toolkit._agents_server.codex_protocol import JsonRpcResponseError
from agent_toolkit._atk import claude_connection_plan, config_resolution
from agent_toolkit._common import codex_fast_mode, payg_budget, payg_ledgers, payg_spending
from agent_toolkit._testing import agents_wait_support, legacy_status_files
from agent_toolkit._testing.agents_server_support_claude import (
    BlockingContinuationClaudeClient,
    FakeClaudeClient,
    ResultMessage,
    SystemMessage,
)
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


def _charge(monkeypatch: pytest.MonkeyPatch, usd: float) -> None:
    monkeypatch.setattr(
        payg_ledgers,
        "session_charges",
        lambda engine, sessions, *_args, **_kwargs: {
            session: payg_ledgers.Charges({session: (_NOW.timestamp(), usd)}, True)
            for session in sessions & payg_spending.default().ended_sessions(engine)
        },
    )


def _codex_session(tmp_path: pathlib.Path, provider: str = _PROVIDER) -> state.SessionState:
    return state.SessionState("payg-thread", str(tmp_path), engine="codex", model="gpt-6.2-sol", codex_state_provider=provider)


@pytest.mark.parametrize(("tier", "used"), [("default", 3.0), ("priority", 6.0)])
@pytest.mark.asyncio
async def test_codex_payg_turn_reserves_before_start_and_settles_on_completion(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, spending: payg_spending.Spending, tier, used
) -> None:
    _budget(monkeypatch, 100.0)
    _charge(monkeypatch, 3.0)
    monkeypatch.setattr(
        config_resolution, "allocated_codex_fast", lambda *_args, **_kwargs: codex_fast_mode.FastTier(tier, "配分")
    )
    client = _TierClient()
    async with subject.AppServerManager({}, asyncio.Condition()) as manager:
        session = _codex_session(tmp_path)
        await manager._start_turn(session, "続ける", cast(Any, client))
    assert session.payg_turn is not None
    assert spending.reserved_usd("codex") == 10.0
    session.record_turn_completed()
    assert session.payg_turn is None
    spending.refresh("codex")
    assert spending.reserved_usd("codex") == 0.0
    assert spending.balance("codex").used_usd == used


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
    assert spending.reserved_usd("codex") == 0.0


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
    assert spending.reserved_usd("codex") == 10.0
    spending.refresh("codex")
    assert spending.reserved_usd("codex") == 0.0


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
    assert spending.reserved_usd("codex") == 0.0


async def _launch_claude(
    backend: claude.ClaudeServerManager, tmp_path: pathlib.Path, session_id: str | None, connection_kind: Any = "payg"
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
        connection_kind=connection_kind,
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

    async def start(*_args: Any, payg: Any, **_kwargs: Any) -> state.SessionState:
        if fails:
            raise RuntimeError("初期化に失敗")
        payg.bind(started)
        return started

    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        monkeypatch.setattr(backend, "_start_reserved_task", start)
        launch = _launch_claude(backend, tmp_path, session_id)
        if fails:
            with pytest.raises(RuntimeError):
                await launch
        else:
            assert (await launch).payg_turn is not None
    spending.refresh("claude")
    assert spending.reserved_usd("claude") == (0.0 if fails else 10.0)


@pytest.mark.asyncio
async def test_claude_turn_on_another_connection_closes_the_payg_period(tmp_path, monkeypatch, spending) -> None:
    _budget(monkeypatch, 100)
    turn = config_resolution.open_payg_turn(
        "claude", launch="s", turn="1", model="opus", role="delegate", session_id="claude-session"
    )
    spending.end(turn, "finished")
    left: list[str] = []
    monkeypatch.setattr(spending, "leave", left.append)

    async def start(*_args: Any, **_kwargs: Any) -> state.SessionState:
        return state.SessionState("claude-session", str(tmp_path), engine="claude")

    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        monkeypatch.setattr(backend, "_start_reserved_task", start)
        for session_id, kind in (("claude-session", "payg"), ("claude-session", "inherit"), (None, "inherit")):
            await _launch_claude(backend, tmp_path, session_id, kind)
    assert left == ["claude-session"]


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
    spending.refresh("claude")
    assert spending.reserved_usd("claude") == 10


@pytest.mark.parametrize("stage", ["connected", "query_sent", "receiving_messages"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_claude_failure_before_init_holds_only_for_the_week(tmp_path, monkeypatch, spending, stage):
    _budget(monkeypatch, 20)
    boundary = payg_budget.week_start_jst(_NOW) + datetime.timedelta(days=7)
    monkeypatch.setattr(spending, "_clock", lambda: boundary - datetime.timedelta(hours=2))
    client = FakeClaudeClient([[]])
    error = session_errors.DelegateBackendError
    if stage == "connected":
        monkeypatch.setattr(client, "query", AsyncMock(side_effect=TimeoutError))
        error = session_errors.SessionInitializationTimeoutError
    elif stage == "query_sent":
        monkeypatch.setattr(client, "receive_messages", Mock(side_effect=OSError("still loading your organization's settings")))
        error = session_errors.OrganizationSettingsUnavailable
    async with claude.ClaudeServerManager(client_factory=lambda _options: client) as backend:
        with pytest.raises(error):
            await _launch_claude(backend, tmp_path, None)
        assert client.disconnected
    monkeypatch.setattr(spending, "_clock", lambda: boundary - datetime.timedelta(hours=1))
    assert _reserved(spending) == 10
    monkeypatch.setattr(spending, "_clock", lambda: boundary)
    assert _reserved(spending) == 0
    config_resolution.open_payg_turn("claude", launch="next", turn="1", model="opus", role="delegate")
    assert spending.reserved_usd("claude") == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", [None, "claude-session"])
async def test_claude_cancelled_during_reservation_releases_unsent_turn(tmp_path, monkeypatch, spending, session_id):
    _budget(monkeypatch, 20)
    loop = asyncio.get_running_loop()
    reserve = config_resolution.open_payg_turn

    def cancel_after_reservation(*args: Any, **kwargs: Any) -> payg_spending.Turn:
        turn = reserve(*args, **kwargs)
        loop.call_soon_threadsafe(launch.cancel)
        return turn

    monkeypatch.setattr(config_resolution, "open_payg_turn", cancel_after_reservation)
    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        launch = asyncio.create_task(_launch_claude(backend, tmp_path, session_id))
        with pytest.raises(asyncio.CancelledError):
            await launch
    assert _reserved(spending) == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_claude_repeated_cancellation_stops_the_owner_before_releasing_the_turn(tmp_path, monkeypatch, spending):
    _budget(monkeypatch, 20)
    loop = asyncio.get_running_loop()
    events: list[str] = []
    connecting = asyncio.Event()
    client = FakeClaudeClient([[]])

    async def connect() -> None:
        connecting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(client, "connect", connect)
    end = spending.end

    def end_while_cancelled(*args: Any) -> None:
        loop.call_soon_threadsafe(launch.cancel)
        end(*args)
        events.append("released")

    monkeypatch.setattr(spending, "end", end_while_cancelled)
    async with claude.ClaudeServerManager(client_factory=lambda _options: client) as backend:
        stop = backend._release_unstarted_task

        async def stop_while_cancelled(task: asyncio.Task[Any]) -> None:
            launch.cancel()
            await stop(task)
            events.append("stopped")

        monkeypatch.setattr(backend, "_release_unstarted_task", stop_while_cancelled)
        launch = asyncio.create_task(_launch_claude(backend, tmp_path, None))
        await connecting.wait()
        launch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await launch
        assert events == ["stopped", "released"]
    assert _reserved(spending) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatched", [False, True])
@pytest.mark.parametrize("error", [None, claude.SessionOwnerGoneError, OSError, asyncio.CancelledError])
async def test_claude_next_query_releases_only_before_dispatch(tmp_path, monkeypatch, spending, error, dispatched):
    _budget(monkeypatch, 100)
    session = state.SessionState("s", str(tmp_path), engine="claude", claude_connection="payg")
    session.status = "completed"
    monkeypatch.setattr(claude.claude_connection, "outside_order", lambda *a: False)
    monkeypatch.setattr(connection_plan, "plan", lambda *_args, **_kwargs: claude_connection_plan.Stay())
    channel = claude._CommandChannel()

    def send(*args, payg, **kwargs):
        if error is None:
            raise claude.SessionOwnerGoneError("未送信")
        if dispatched:
            payg.bind(session)
        future = asyncio.get_running_loop().create_future()
        future.set_exception(error("送信後"))
        return future

    monkeypatch.setattr(channel, "send", send)
    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        backend._channels[session.session_id] = channel
        with pytest.raises(error or claude.SessionOwnerGoneError):
            await backend.send_message(session, "続行")
    spending.refresh("claude")
    assert spending.reserved_usd("claude") == (10 if error and dispatched else 0)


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
    spending.refresh("codex")
    assert spending.reserved_usd("codex") == 10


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
    assert spending.reserved_usd("codex") == 0


async def _running_session(
    engine: str, payg: bool, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> state.SessionState:
    if engine == "codex":
        session = _codex_session(tmp_path, provider=_PROVIDER if payg else "openai")
        async with subject.AppServerManager({}, asyncio.Condition()) as manager:
            await manager._start_turn(session, "続ける", cast(Any, _TierClient()))
    else:
        session = state.SessionState(
            "claude-session", str(tmp_path), engine="claude", claude_connection="payg" if payg else "subscription"
        )
        if payg:

            async def start(*_args: Any, payg: Any, **_kwargs: Any) -> state.SessionState:
                payg.bind(session)
                return session

            async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
                monkeypatch.setattr(backend, "_start_reserved_task", start)
                await _launch_claude(backend, tmp_path, None)
    assert (session.payg_turn is not None) is payg
    session.announced = True
    session.turn_seq = 1
    session.status = "running"
    return session


@pytest.mark.asyncio
async def test_failed_payg_turn_delivers_the_failure_reason(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, spending: payg_spending.Spending, caplog: pytest.LogCaptureFixture
) -> None:
    _budget(monkeypatch, 100.0)
    session = await _running_session("claude", True, tmp_path, monkeypatch)
    identity = shared_roots.StatusFileIdentity("parent", "root.json", None)
    sender = legacy_status_files.StatusFile({session.session_id: session}, identity, state_root=tmp_path)
    sender.flush()
    claude.ClaudeServerManager._record_failure(
        session, RuntimeError("接続の切替後に失敗"), diagnostic=claude._InitializationDiagnostic()
    )
    sender.flush()
    result, error = agents_wait_support.take_result("parent", session.session_id, "root.json", state_root=tmp_path)
    assert error is None and result is not None and result["status"] == "failed"
    assert result["error"]["message"] == "接続の切替後に失敗"
    assert "error=RuntimeError: 接続の切替後に失敗" in caplog.text
    assert session.payg_turn is None


@pytest.fixture(name="charged")
def _charged_fixture(monkeypatch: pytest.MonkeyPatch, spending: payg_spending.Spending) -> payg_spending.Spending:
    _budget(monkeypatch, 100.0)
    _charge(monkeypatch, 3.0)
    monkeypatch.setattr(claude.claude_connection, "outside_order", lambda *_args: False)
    monkeypatch.setattr(connection_plan, "plan", lambda *_args, **_kwargs: claude_connection_plan.Stay())
    return spending


def _reserved(spending: payg_spending.Spending, engine: str = "claude") -> float:
    spending.refresh(engine)
    return spending.reserved_usd(engine)


def _claude_session(tmp_path: pathlib.Path, *, held: bool = False) -> state.SessionState:
    session = state.SessionState("payg-claude", str(tmp_path), engine="claude", claude_connection="payg", turn_seq=2)
    result = {"status": "completed", "agent_message": "待機中: child", "error": None}
    if held:
        session.cli_turn_state = "idle"
        session.live_child_session_ids.add("child")
        resume_waits.begin_auto_resume_wait(session, result)
        session.live_child_session_ids.remove("child")
        session.record_child_completion("child")
    else:
        session.status = "completed"
        session.record_turn_completed()
    return session


async def _follow_up(
    backend: claude.ClaudeServerManager,
    client: Any,
    session: state.SessionState,
    child_delivery: ChildCompletionDelivery | None = None,
) -> str:
    channel = claude._CommandChannel()
    backend.sessions[session.session_id] = session
    backend._channels[session.session_id] = channel
    resume = None if child_delivery is None else turn_state.AutoResume(session.turn_seq, session.pending_result)
    with turn_state.AUTO_RESUME.set(resume):
        sending = asyncio.create_task(backend.send_message(session, "続行", child_delivery=child_delivery))
    await backend._handle_command(client, session, await channel.get(), None)
    return (await sending)["delivery"]


class _FailingClient(FakeClaudeClient):
    async def query(self, prompt: str) -> None:
        raise OSError("書き込みの途中で接続を失った")


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True])
async def test_claude_started_follow_up_stays_reserved_until_its_turn_ends(tmp_path, charged, held) -> None:
    session = _claude_session(tmp_path, held=held)
    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        assert await _follow_up(backend, FakeClaudeClient([[]]), session) == "reply_started"
        assert _reserved(charged) == 10
        backend._finalize_turn(session, {"status": "completed", "agent_message": "完了", "error": None})
    assert session.payg_turn is None
    assert _reserved(charged) == 0


@pytest.mark.asyncio
async def test_claude_failed_follow_up_is_settled(tmp_path, charged) -> None:
    session = _claude_session(tmp_path)
    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        assert await _follow_up(backend, _FailingClient([]), session) == "reply_failed"
    assert session.status == "failed"
    assert session.payg_turn is None
    assert _reserved(charged) == 0


@pytest.mark.asyncio
async def test_claude_follow_up_returned_to_wait_stays_reserved_until_the_held_result(tmp_path, charged) -> None:
    session = _claude_session(tmp_path, held=True)
    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        assert await _follow_up(backend, _FailingClient([[]]), session) == "reply_failed"
        assert session.awaiting_auto_resume
        assert _reserved(charged) == 10
        resume_waits.finalize_pending_result(session)
    assert _reserved(charged) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "delivery", "status", "phase"),
    [
        ("not_sent", "reply_failed", "failed", "launch_failed"),
        ("unconfirmed", "reply_ambiguous", "failed", "failed"),
        ("revoked", "reply_failed", "running", "launch_failed"),
        ("cli-turn", "reply_failed", "running", "launch_failed"),
    ],
)
async def test_claude_child_completion_delivery_closes_the_reservation(
    tmp_path, monkeypatch, charged, outcome, delivery, status, phase
) -> None:
    session = _claude_session(tmp_path, held=True)
    session.claude_child_resume_retry_turn = session.turn_seq
    held = resume_waits.HeldTurn.capture(session)
    assert held is not None
    child = ChildCompletionDelivery(held, dict.fromkeys(("child",), session.claude_child_completion_tokens.get("child")))
    child.revoked = outcome == "revoked"
    if outcome == "cli-turn":
        session.cli_turn_state = "running"
    ended: list[str] = []
    original = charged.end

    def end(turn, result, **kwargs):
        ended.append(result)
        original(turn, result, **kwargs)

    async def write(_client, _body):
        return outcome, "合成の書込み異常"

    monkeypatch.setattr(charged, "end", end)
    monkeypatch.setattr(claude_turns, "query_child_completion", write)
    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        assert await _follow_up(backend, FakeClaudeClient([[]]), session, child) == delivery
    assert session.status == status
    assert outcome != "cli-turn" or session.awaiting_auto_resume and session.terminal_child_session_ids == {"child"}
    assert ended == [phase]
    assert _reserved(charged) == 0


@pytest.mark.asyncio
async def test_claude_early_child_result_reserves_while_another_child_runs(tmp_path, monkeypatch, charged) -> None:
    session = _claude_session(tmp_path, held=True)
    session.record_child_activity("long-child")
    held = resume_waits.HeldTurn.capture(session)
    assert held is not None
    child = ChildCompletionDelivery(held, dict.fromkeys(("child",), session.claude_child_completion_tokens.get("child")))

    async def write(_client, _body):
        return "sent", None

    monkeypatch.setattr(claude_turns, "query_child_completion", write)
    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        assert await _follow_up(backend, FakeClaudeClient([[]]), session, child) == "reply_started"
        assert _reserved(charged) == 10
        assert (session.live_child_session_ids, session.terminal_child_session_ids) == ({"long-child"}, set())
        backend._finalize_turn(session, {"status": "completed", "agent_message": "完了", "error": None})


@pytest.mark.asyncio
@pytest.mark.parametrize("sending", [False, True])
async def test_claude_cancelled_wait_leaves_the_reservation_to_the_owner(tmp_path, monkeypatch, charged, sending) -> None:
    session = _claude_session(tmp_path)
    reached, resume = asyncio.Event(), asyncio.Event()

    async def pause(_session: state.SessionState) -> None:
        reached.set()
        await resume.wait()
        if not sending:
            raise claude_turns.ActionableError("送信前の拒否", next_action="やり直す")

    monkeypatch.setattr(claude_turns.launch_requests, "reject_stale_role_reply", pause)
    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        channel = claude._CommandChannel()
        backend._channels[session.session_id] = channel
        waiting = asyncio.create_task(backend.send_message(session, "続行"))
        owner = asyncio.create_task(backend._handle_command(FakeClaudeClient([[]]), session, await channel.get(), None))
        await reached.wait()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        resume.set()
        await owner
    assert _reserved(charged) == (10 if sending else 0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("ends", [False, True])
async def test_claude_first_turn_is_settled_even_if_it_ends_before_the_start_returns(tmp_path, charged, resumed, ends) -> None:
    session_id = "payg-claude"
    existing = _claude_session(tmp_path) if resumed else None
    messages = [SystemMessage(session_id), *([ResultMessage("開始直後の失敗", is_error=True)] if ends else [])]
    client = BlockingContinuationClaudeClient()
    client.streams = [messages]
    async with claude.ClaudeServerManager(client_factory=lambda _options: client) as backend:
        original = backend._start_reserved_task

        async def finish_first(*args: Any, **kwargs: Any) -> state.SessionState:
            started = await original(*args, **kwargs)
            await client.message_waiting.wait()
            return started

        backend._start_reserved_task = finish_first  # type: ignore[method-assign]
        session = await backend._start_owned_task(
            "開始",
            str(tmp_path),
            "claude-opus-5-5",
            None,
            session_id=session_id if resumed else None,
            model_type=None,
            launch_kind="delegate",
            excluded_candidates=frozenset(),
            turn_seq=3,
            connection_kind="payg",
            existing_session=existing,
        )
        assert session.terminal is ends
        assert (session.payg_turn is None) is ends
        assert _reserved(charged) == (0 if ends else 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("completed", [False, True])
async def test_codex_turn_completed_before_the_start_response_is_settled(tmp_path, monkeypatch, charged, completed) -> None:
    client = _TierClient()
    original = client.request
    session = _codex_session(tmp_path)

    async def complete_first(method, params=None, **kwargs):
        response = await original(method, params, **kwargs)
        if method == "turn/start" and completed:
            session.status = "completed"
            session.record_turn_completed()
        return response

    monkeypatch.setattr(client, "request", complete_first)
    async with subject.AppServerManager({}, asyncio.Condition()) as manager:
        await manager._start_turn(session, "続ける", cast(Any, client))
    assert (session.payg_turn is None) is completed
    assert _reserved(charged, "codex") == (0 if completed else 10)


@pytest.mark.asyncio
async def test_codex_rejected_start_releases_the_reservation(tmp_path, monkeypatch, charged) -> None:
    client = _TierClient()
    original = client.request

    async def reject(method, params=None, **kwargs):
        response = await original(method, params, **kwargs)
        if method == "turn/start":
            raise JsonRpcResponseError(method, -32600, "拒否")
        return response

    monkeypatch.setattr(client, "request", reject)
    _charge(monkeypatch, 0.0)
    session = _codex_session(tmp_path)
    async with subject.AppServerManager({}, asyncio.Condition()) as manager:
        with pytest.raises(JsonRpcResponseError):
            await manager._start_turn(session, "続ける", cast(Any, client))
    assert session.payg_turn is None
    assert _reserved(charged, "codex") == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("finalized_first", [False, True])
@pytest.mark.parametrize(
    ("lost", "found", "expected"),
    [
        (None, None, "reply_started"),
        (OSError("応答を失った"), {"id": "turn-found", "status": "inProgress"}, "reply_started"),
        (OSError("応答を失った"), None, "reply_ambiguous"),
    ],
)
async def test_codex_follow_up_to_a_waiting_session_stays_reserved_until_its_turn_ends(
    tmp_path, monkeypatch, charged, finalized_first, lost, found, expected
) -> None:
    monkeypatch.setattr(resume_waits, "AUTO_RESUME_DEADLINE_SECONDS", -1)
    client = _TierClient()
    original = client.request
    session = _codex_session(tmp_path)
    resume_waits.begin_auto_resume_wait(session, {"status": "completed", "agent_message": "待機中: bg", "error": None})
    session.status = "running"
    async with server_manager.AgentsServerManager() as manager:
        backend = cast(Any, manager._backend("codex"))

        async def request(method, params=None, **kwargs):
            response = await original(method, params, **kwargs)
            if method == "turn/start":
                if finalized_first:
                    await manager._advance_child_session_wait(session)
                    assert session.terminal
                if lost is not None:
                    raise lost
            return response

        monkeypatch.setattr(client, "request", request)
        monkeypatch.setattr(backend, "_acquire_owned_client", AsyncMock(return_value=client))
        monkeypatch.setattr(backend, "_resume_thread_reconnecting", AsyncMock(return_value=(client, None)))
        monkeypatch.setattr(backend, "_read_started_reply", AsyncMock(return_value=found))
        manager.sessions[session.session_id] = backend.sessions[session.session_id] = session
        delivery, _status, _error = await backend._start_reply_locked(session, "続行")
        assert delivery == expected and not session.terminal
        assert _reserved(charged, "codex") == 10
        session.status = "completed"
        session.record_turn_completed()
    assert _reserved(charged, "codex") == 0


@pytest.mark.parametrize(
    ("earlier_output", "output_in_turn", "expected"),
    [(False, False, "failed"), (True, False, "failed"), (True, True, "finished")],
)
def test_payg_turn_failure_before_output_is_judged_per_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, earlier_output: bool, output_in_turn: bool, expected: str
) -> None:
    ended: list[str] = []

    class _Recorder:
        def end(self, _turn: object, outcome: str, **_kwargs: object) -> None:
            ended.append(outcome)

    monkeypatch.setattr(payg_spending, "default", _Recorder)
    session = state.SessionState("per-turn", str(tmp_path), engine="claude")
    if earlier_output:
        session.observe_model_output()
    session.begin_payg_turn(cast(payg_spending.Turn, object()))
    if output_in_turn:
        session.observe_model_output()
    session.status = "failed"
    session.record_turn_completed()
    assert ended == [expected]


@pytest.mark.asyncio
async def test_last_claude_turn_is_reserved_for_orchestrator_on_start_and_follow_up(tmp_path, monkeypatch, charged):
    _budget(monkeypatch, 10)
    async with claude.ClaudeServerManager(client_factory=lambda _options: None) as backend:
        with pytest.raises(payg_spending.Refused, match="オーケストレーターの取り置き"):
            await _launch_claude(backend, tmp_path, None)
        session = _claude_session(tmp_path)
        session.claude_role = "delegate"
        backend._channels[session.session_id] = claude._CommandChannel()
        with pytest.raises(payg_spending.Refused, match="オーケストレーターの取り置き"):
            await backend.send_message(session, "続行")
        session.model_type = "orchestrate"
        assert await _follow_up(backend, FakeClaudeClient([[]]), session) == "reply_started"
        assert _reserved(charged) == 10
        with pytest.raises(payg_spending.Refused):
            status = config_resolution.payg_budget_status("claude")
            charged.open(status, launch="over", turn="1", model="opus", role="orchestrate")
