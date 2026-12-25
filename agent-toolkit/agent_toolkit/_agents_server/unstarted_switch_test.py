from __future__ import annotations

import asyncio
import pathlib
import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    api_credits,
    claude,
    resume_waits,
    state,
    turn_state,
    unstarted_switch,
)
from agent_toolkit._atk import claude_connection, claude_connection_plan
from agent_toolkit._common import agents_db, delivery_class
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import connection_checks, runner_support
from agent_toolkit._testing.agents_server_support_claude import (
    AssistantMessage,
    FakeClaudeClient,
    ResultMessage,
    SystemMessage,
    claude_manager,
)
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import Place, conversation, ended, start_explore
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = [pytest.mark.usefixtures("agents_server_isolation"), pytest.mark.asyncio]

_REQUEST = "画面の文面を直す"
_KINDS: tuple[claude_connection.ConnectionKind, ...] = ("credits", "subscription")


@pytest.fixture(name="connections")
def _connections(monkeypatch: pytest.MonkeyPatch) -> None:
    connections = tuple(claude_connection.Connection(kind) for kind in _KINDS)
    monkeypatch.setattr(claude_connection, "candidates", lambda *_a, **_kw: claude_connection.Candidates(connections))
    monkeypatch.setattr(claude_connection, "apply_current_settings", lambda connection, **_kw: connection)


def _rejected(session_id: str, text: str, status: int) -> list[Any]:
    return [SystemMessage(session_id), ResultMessage(text, is_error=True, api_error_status=status)]


@pytest.mark.usefixtures("connections")
@pytest.mark.parametrize(
    ("text", "status"),
    [("Credit balance is too low · Add funds: clau.de/add-funds", 400), ("Invalid API key · Fix external API key", 401)],
)
async def test_connection_failure_before_any_work_leaves_no_trace_in_the_conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, text: str, status: int
) -> None:
    failed = FakeClaudeClient([_rejected("failed", text, status)])
    used = FakeClaudeClient([[SystemMessage("used"), AssistantMessage("直した"), ResultMessage("直した")]])
    clients = [failed, used]
    async with claude_manager(monkeypatch, None, client_factory=lambda _options: clients.pop(0)) as (manager, _backend):
        await manager.start("claude:haiku/low", _REQUEST, str(tmp_path))
        session = manager.sessions["failed"]
        assert session.claude_api_resume_pending and unstarted_switch.applies(session)
        successor = await unstarted_switch.switch(manager, session)
        assert successor is not None and successor.session_id == "used"
        assert successor.claude_connection == "subscription"
        assert set(successor.claude_blocks) == {"credits"}, "同じ接続を試し直さない"
        assert "failed" not in manager.sessions
    assert len(used.queries) == 1 and _REQUEST in used.queries[0]
    assert text not in used.queries[0] and "接続先を切り替えて" not in used.queries[0]


async def test_agent_restarts_the_request_and_returns_one_result(
    caller: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, place: Place
) -> None:
    run = runner_support.Engine._run

    def reject_first(self: runner_support.Engine, session: state.SessionState) -> None:
        if len(place.prompts) > 1:
            run(self, session)
            return
        session.claude_connection = "subscription"
        session.claude_blocks["credits"] = claude_connection_plan.refused("credits", "api_credits", time.time())
        session.hold_result(turn_state.ClaudeConnectionWait({"status": "failed", "agent_message": "", "error": None}))

    monkeypatch.setattr(runner_support.Engine, "_run", reject_first)
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        started = await start_explore(asker, caller)
        await ended(started["session_id"])
    assert len(place.prompts) == 2 and place.prompts[0] == place.prompts[1]
    with agents_db.connect() as connection:
        reports = agents_db.pending_reports(connection, [started["session_id"]])
        assert [report["kind"] for report in reports] == ["result"]
        assert "依頼2件" in reports[0]["body"]


@pytest.mark.usefixtures("connections")
@pytest.mark.parametrize("case", ["shared", "unknown", "already_failed"])
async def test_continuation_avoids_credits_while_the_shortage_is_known(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    session = state.SessionState("ended", str(tmp_path), engine="claude", claude_connection="credits")
    if case != "unknown":
        api_credits.record_shortage("claude")
    if case == "already_failed":
        session.claude_blocks["subscription"] = claude_connection_plan.refused("subscription", "authentication", time.time())
    async with claude.ClaudeServerManager() as backend:
        start = AsyncMock(return_value=session)
        monkeypatch.setattr(backend, "_start_owned_task", start)
        existing = session if case == "already_failed" else None
        resuming = backend.resume(
            "ended", state.ResumePrompt("続行"), str(tmp_path), connection_kind="credits", existing_session=existing
        )
        if case == "already_failed":
            with pytest.raises(ActionableError, match="次に試す時刻") as refused:
                await resuming
            assert delivery_class.classify(refused.value) == delivery_class.RESENDABLE
            assert not start.await_count and session.turn_seq == 0, "残高がないと分かっている接続で始めた"
            return
        await resuming
    assert start.await_args is not None
    assert start.await_args.kwargs["connection_kind"] == ("subscription" if case == "shared" else "credits")


async def test_credit_shortage_wait_moves_on_once_the_subscription_can_be_confirmed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kinds: list[claude_connection.ConnectionKind] = ["credits"]
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_a, **_kw: claude_connection.Candidates(tuple(claude_connection.Connection(kind) for kind in kinds)),
    )
    session = state.SessionState("waiting", str(tmp_path), engine="claude", claude_connection="credits")
    session.status = "running"
    session.model_output_observed = True
    failure = {"status": "failed", "agent_message": "", "error": {"message": "Credit balance is too low"}}
    assert resume_waits.begin_usage_limit_wait(session, failure)
    assert session.usage_limit_resume_at is not None and session.api_error is not None
    assert "サブスクリプション" in session.api_error["payg_reason"]
    assert session.usage_limit_resume_at - asyncio.get_running_loop().time() > 3000, "残高を待つ間は1時間試さない"
    async with claude_manager(monkeypatch, None) as (manager, _backend):
        manager.sessions[session.session_id] = session
        await connection_checks.check_wait(manager, session)
        assert session.usage_limit_resume_at is not None and session.claude_connection == "credits"
        kinds.append("subscription")
        await connection_checks.check_wait(manager, session)
    assert session.claude_connection == "subscription" and session.claude_api_resume_pending
    assert "subscription" not in session.claude_blocks, "サブスクリプションの上限ではない"


@pytest.mark.usefixtures("connections")
@pytest.mark.parametrize("known", [True, False])
async def test_followup_to_a_running_cli_avoids_credits_while_the_shortage_is_known(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    def turn() -> list[Any]:
        return [SystemMessage("worker"), AssistantMessage("直した"), ResultMessage("状態: completed\n結果: 直した")]

    monkeypatch.setattr(claude_connection, "outside_order", lambda *_args: False)
    first, second = FakeClaudeClient([turn(), turn()]), FakeClaudeClient([turn()])
    clients = [first, second]
    async with claude_manager(monkeypatch, None, client_factory=lambda _options: clients.pop(0)) as (manager, _backend):
        await manager.start("claude:haiku/low", _REQUEST, str(tmp_path))
        session = manager.sessions["worker"]
        async with manager._condition:
            await manager._condition.wait_for(lambda: session.result_available)
        if known:
            api_credits.record_shortage("claude")
        await manager.send_message("worker", "もう1つ直す")
        async with manager._condition:
            await manager._condition.wait_for(lambda: session.result_available and session.turn_seq == 2)
    used = second if known else first
    assert [any("もう1つ直す" in query for query in client.queries) for client in (first, second)] == [
        client is used for client in (first, second)
    ]


@pytest.mark.parametrize("worked", [False, True])
async def test_late_subscription_leaves_the_wait_to_the_usual_continuation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, worked: bool
) -> None:
    session = state.SessionState("waiting", str(tmp_path), engine="claude", claude_connection="credits", model_type="execute")
    hold = turn_state.UsageLimitWait({"status": "failed", "agent_message": "", "error": None}, 0.0)
    session.hold_result(hold)
    session.model_output_observed = worked
    decision = claude_connection_plan.Move(claude_connection.Connection("subscription"))
    async with claude_manager(monkeypatch, None) as (manager, _backend):
        resumed = AsyncMock()
        monkeypatch.setattr(manager, "_resume_claude_wait", resumed)
        await manager._apply_check(session, hold, decision)
        assert not resumed.await_count and session.claude_api_resume_pending
        assert session.claude_connection == "subscription"
        await manager._advance_pending_result(session)
    assert resumed.await_args is not None
    assert "接続先を切り替えて" in resumed.await_args.args[1] and "従量課金" not in resumed.await_args.args[1]
