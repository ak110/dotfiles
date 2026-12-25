from __future__ import annotations

import asyncio
import pathlib
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._agents_server import claude, configured_model, connection_plan, manager, resume_waits, state
from agent_toolkit._agents_server.claude_retry_flow_test import _limit, _retry, _RetryCLI
from agent_toolkit._atk import claude_connection, claude_connection_plan, config_resolution
from agent_toolkit._common import connection_limit, delivery_class, payg_spending
from agent_toolkit._common.claude_usage_limit import UsageLimitState
from agent_toolkit._testing import connection_checks, limit_policies, manager_conversation
from agent_toolkit._testing.agents_server_support import (
    AssistantMessage,
    FakeBackend,
    ResultMessage,
    _manager_with_fake,
    install_backend,
)

pytestmark = [pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation"), pytest.mark.asyncio]


class _Routes:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, payg: bool, other: bool) -> None:
        self.payg, self.other = payg, other
        monkeypatch.setattr(claude_connection, "candidates", self._candidates)
        monkeypatch.setattr(config_resolution, "payg_turn_fits", lambda *_a, **_kw: self.payg)
        monkeypatch.setattr(configured_model, "has_other_pass1_candidate", lambda _session: self.other)

    def _candidates(self, *_args: object, **_kwargs: object) -> claude_connection.Candidates:
        subscription = claude_connection.Connection("subscription")
        paid = (claude_connection.Connection("payg", "payg.env"),) if self.payg else ()
        return claude_connection.Candidates((subscription, *paid))


def _limited(tmp_path: pathlib.Path, limit_type: str) -> state.SessionState:
    session = state.SessionState("limited", str(tmp_path), engine="claude", claude_connection="subscription")
    session.model_type = "execute"
    session.availability_checked = True
    session.status = "running"
    session.usage_limit = UsageLimitState("rejected", limit_type, int(time.time()) + 3 * 86400)
    return session


def _reject(session: state.SessionState) -> str:
    result: dict[str, Any] = {"status": "failed", "agent_message": "", "error": {"message": "limit", "apiErrorStatus": 429}}
    held = resume_waits.begin_usage_limit_wait(session, result)
    if configured_model.is_handoff_error(result["error"]):
        assert not held and session.hold is None, "引き継ぐ会話に再開の予定を残さない"
        return "candidate"
    assert held
    return "wait" if session.usage_limit_resume_at is not None else str(session.claude_connection)


@pytest.mark.parametrize("limit_type", ["five_hour", "seven_day"])
@pytest.mark.parametrize(
    ("wait", "continue_with"),
    [(None, None), ("always", None), ("five-hour", None), ("five-hour", "candidate"), ("never", None), ("never", "candidate")],
)
@pytest.mark.parametrize(("payg", "other"), [(True, True), (True, False), (False, True), (False, False)])
async def test_rejected_turn_follows_the_decision(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, limit_type, wait, continue_with, payg, other
) -> None:
    _Routes(monkeypatch, payg=payg, other=other)
    if wait is not None:
        limit_policies.use(monkeypatch, "claude", wait=wait, continue_with=continue_with)
    waits = wait in {None, "always"} or (wait == "five-hour" and limit_type == "five_hour")
    usable = [*(["payg"] if payg and (wait is None or not waits) else []), *(["candidate"] if other and not waits else [])]
    if continue_with == "candidate" and not waits:
        usable.reverse()
    session = _limited(tmp_path, limit_type)
    assert _reject(session) == (usable or ["wait"])[0]


async def test_decided_wait_does_not_move_to_payg_until_the_decision_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Routes(monkeypatch, payg=True, other=False)
    session = _limited(tmp_path, "seven_day")
    with monkeypatch.context() as decided:
        limit_policies.use(decided, "claude", wait="always")
        assert _reject(session) == "wait"
        assert "期間配分" in (session.api_error or {})["payg_reason"]
        assert isinstance(connection_plan.plan(session), claude_connection_plan.Wait)
    decision = connection_plan.plan(session)
    assert isinstance(decision, claude_connection_plan.Move) and decision.connection.kind == "payg"


async def test_fixed_connection_waits_for_its_own_limit(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _Routes(monkeypatch, payg=True, other=True)
    limit_policies.use(monkeypatch, "claude", wait="never", continue_with="candidate")
    monkeypatch.setenv(connection_limit.ENV, "claude:subscription")
    session = _limited(tmp_path, "seven_day")
    assert _reject(session) == "wait" and session.claude_connection == "subscription"
    assert "payg_check_at" not in (session.api_error or {}), "使わない従量課金を試す時刻は示さない"
    assert isinstance(connection_plan.plan(session), claude_connection_plan.Wait)
    connection_plan.release(session, "subscription")
    assert isinstance(connection_plan.plan(session), claude_connection_plan.Stay), "解除の後は同じ接続で続ける"


@pytest.mark.parametrize("route", ["retry", "result"])
async def test_handoff_stops_the_cli_before_the_successor_starts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "claude:before/medium,codex:gpt-test/medium")
    _Routes(monkeypatch, payg=False, other=True)
    limit_policies.use(monkeypatch, "claude", wait="never")
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    cli = _RetryCLI("limited-work")
    async with (
        manager.AgentsServerManager() as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: cli) as backend,
    ):
        install_backend(owner, "claude", backend)
        codex = FakeBackend(owner.sessions, "codex")
        install_backend(owner, "codex", codex)
        started = await owner.start("chores", "既存の仕事を続ける", str(tmp_path))
        cli.messages.put_nowait(AssistantMessage("着手済みの作業"))
        cli.messages.put_nowait(_limit("seven_day"))
        cli.messages.put_nowait(
            _retry() if route == "retry" else ResultMessage("API Error: 429", is_error=True, api_error_status=429)
        )
        result = await manager_conversation.wait(owner)
        assert result["session_id"] == started["session_id"] and result["status"] == "failed", result
        assert result["error"]["configuredModelChanged"] is True and "--handoff-from" in result["next_action"]
        while not cli.disconnected:
            await asyncio.sleep(0.01)
        assert owner.sessions[started["session_id"]].hold is None
        assert len(cli.queries) == 1 and not codex.start_calls, "後任は、委譲元が引き継ぎを起動するまで動かない"


@pytest.mark.parametrize("stop_fails", [False, True])
async def test_waiting_turn_moves_when_the_decision_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stop_fails: bool
) -> None:
    _Routes(monkeypatch, payg=False, other=True)
    limit_policies.use(monkeypatch, "claude", wait="always")
    async with _manager_with_fake("claude") as (owner, backend):
        session = _limited(tmp_path, "seven_day")
        owner.sessions[session.session_id] = session
        assert _reject(session) == "wait"
        released: list[bool] = []

        async def release(target: state.SessionState) -> None:
            released.append(target.terminal)
            if stop_fails:
                raise RuntimeError("旧CLIが残っている")

        monkeypatch.setattr(backend, "release_session", release, raising=False)
        await connection_checks.check_wait(owner, session)
        assert not released and session.usage_limit_resume_at is not None, "待つ方針の間は引き継がない"

        limit_policies.use(monkeypatch, "claude", wait="never")
        await connection_checks.check_wait(owner, session)
        await asyncio.gather(*(owner._advance_child_session_wait(session) for _ in range(3)))
        assert released == [False], "公開より前に、1回だけ止める"
        if stop_fails:
            assert session.status == "running" and session.usage_limit_resume_at is not None
        else:
            assert session.status == "failed" and configured_model.is_handoff_error(session.error)
            assert session.hold is None


async def test_refused_payg_turn_returns_to_the_wait_then_moves(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    routes = _Routes(monkeypatch, payg=True, other=True)
    limit_policies.use(monkeypatch, "claude", wait="never")
    async with _manager_with_fake("claude") as (owner, backend):
        session = _limited(tmp_path, "seven_day")
        owner.sessions[session.session_id] = session
        assert _reject(session) == "payg"

        async def refuse(*_args: object, **_kwargs: object) -> state.SessionState:
            session.clear_hold()
            routes.payg = False
            raise payg_spending.Refused("週予算を超える")

        monkeypatch.setattr(backend, "resume", refuse, raising=False)
        await owner._advance_child_session_wait(session)
        assert session.claude_connection == "subscription" and session.usage_limit_resume_at is not None
        await connection_checks.check_wait(owner, session)
        assert configured_model.is_handoff_error(session.error)


@pytest.mark.parametrize("moment", ["waiting", "moving", "refused", "blocked"])
async def test_followups_reach_the_restarted_conversation_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    routes = _Routes(monkeypatch, payg=False, other=False)
    monkeypatch.setattr(claude_connection, "apply_current_settings", lambda connection, **_kw: connection)
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    refusals = ["週予算を超える"] if moment == "refused" else []

    def open_turn(*_args: object, **_kwargs: object) -> None:
        if refusals:
            raise payg_spending.Refused(refusals.pop())

    monkeypatch.setattr(config_resolution, "open_payg_turn", open_turn)
    limited, resumed = _RetryCLI("followups"), _RetryCLI("followups")
    clients = iter((limited, resumed))
    unread = ("1件目の追送",)

    async def left(_session: state.SessionState) -> tuple[str, ...]:
        assert limited.disconnected, "止まったCLIが読み始めた後に、未読を数えた"
        return unread

    async with (
        manager.AgentsServerManager() as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: next(clients)) as backend,
    ):
        install_backend(owner, "claude", backend)
        started = await owner.start("claude:opus/medium", "作業を続ける", str(tmp_path))
        session = owner.sessions[started["session_id"]]
        monkeypatch.setattr(owner, "_unread_followups", left)
        limited.messages.put_nowait(AssistantMessage("着手済みの作業"))
        limited.messages.put_nowait(_limit("seven_day"))
        limited.messages.put_nowait(ResultMessage("API Error: 429", is_error=True, api_error_status=429))
        while session.usage_limit_resume_at is None:
            await asyncio.sleep(0.01)
        assert session.claude_connection == "subscription" and "subscription" in session.claude_blocks
        routes.payg = moment != "blocked"
        if moment == "refused":
            with pytest.raises(payg_spending.Refused) as refused:
                await owner.send_message(session.session_id, "2件目の追送")
            assert delivery_class.classify(refused.value) == delivery_class.RESENDABLE
            assert session.claude_connection == "subscription" and session.usage_limit_resume_at is not None, "待ちを失った"
        followup = asyncio.create_task(owner.send_message(session.session_id, "2件目の追送"))
        if moment == "moving":
            await connection_checks.check_wait(owner, session)
        await followup
        while not resumed.queries:
            await asyncio.sleep(0.01)
    received = "\n".join(resumed.queries)
    assert (received.count("1件目の追送"), received.count("2件目の追送")) == (1, 1), received
    assert session.claude_connection == ("subscription" if moment in {"refused", "blocked"} else "payg")
    assert len(limited.queries) == 1
