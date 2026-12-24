from __future__ import annotations

import asyncio
import dataclasses
import pathlib
import time
import types
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    api_credits,
    claude,
    configured_model,
    connection_plan,
    launch_admission,
    resume_waits,
    state,
    turn_state,
)
from agent_toolkit._agents_server.claude_subscription_return_test import _waiting
from agent_toolkit._atk import claude_connection, claude_connection_plan, config_resolution
from agent_toolkit._common import delivery_class
from agent_toolkit._common.claude_usage_limit import UsageLimitState
from agent_toolkit._testing.agents_server_support_claude import claude_manager

pytestmark = [pytest.mark.usefixtures("agents_server_isolation"), pytest.mark.asyncio]

_CHILD = "a2-00000000-0000-4000-8000-000000000001"


class _Connections:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *order: claude_connection.ConnectionKind) -> None:
        self.order = order
        self.held = False
        monkeypatch.setattr(claude_connection, "candidates", self._candidates)
        monkeypatch.setattr(config_resolution, "payg_turn_fits", lambda *_a, **_kw: False)
        monkeypatch.setattr(configured_model, "has_other_pass1_candidate", lambda _session: False)
        monkeypatch.setattr(launch_admission, "claude_subscription_block", lambda *_a, **_kw: object() if self.held else None)

    def _candidates(self, *_args: object, **_kwargs: object) -> claude_connection.Candidates:
        return claude_connection.Candidates(tuple(claude_connection.Connection(kind) for kind in self.order))


def _parent(tmp_path: pathlib.Path) -> state.SessionState:
    session = _waiting(tmp_path, tasks=("wait",))
    session.claude_connection = "credits"
    session.claude_blocks.clear()
    session.live_child_session_ids.add(_CHILD)
    return session


@pytest.mark.parametrize(
    ("order", "held"), [(("credits",), False), (("credits", "payg"), False), (("credits", "subscription"), True)]
)
async def test_conversation_waiting_for_children_is_not_stopped_without_a_destination(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, order: Any, held: bool
) -> None:
    _Connections(monkeypatch, *order).held = held
    async with claude_manager(monkeypatch, None) as (owner, backend):
        session = _parent(tmp_path)
        owner.sessions[session.session_id] = session
        restart = AsyncMock()
        monkeypatch.setattr(backend, "restart", restart)
        monkeypatch.setitem(backend._channels, session.session_id, AsyncMock())
        api_credits.record_shortage("claude")
        await owner._advance_child_session_wait(session)
        assert session.status == "running" and isinstance(session.hold, turn_state.BackgroundWait)
        assert session.live_child_session_ids == {_CHILD}
        assert not restart.await_count
        if held:
            await backend.send_message(session, "追送")
            assert restart.await_count == 1, "依頼が届いた時は、最後の候補で始める"
        else:
            with pytest.raises(Exception, match="次に試す時刻") as refused:
                await backend.send_message(session, "追送")
            assert delivery_class.classify(refused.value) == delivery_class.RESENDABLE
            assert not restart.await_count
        assert isinstance(session.hold, turn_state.BackgroundWait), "断った追送で、子の待ちを失った"
        del backend._channels[session.session_id]


async def test_child_completion_is_kept_until_a_connection_returns(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connections = _Connections(monkeypatch, "credits")
    async with claude_manager(monkeypatch, None) as (owner, _backend):
        session = _parent(tmp_path)
        owner.sessions[session.session_id] = session
        session.live_tasks.clear()
        session.live_child_session_ids.clear()
        session.terminal_child_session_ids.add(_CHILD)
        delivered = AsyncMock()
        monkeypatch.setattr(owner, "_advance_claude_child_completion", delivered)
        api_credits.record_shortage("claude")
        await owner._advance_child_session_wait(session)
        assert not delivered.await_count and session.status == "running"
        assert session.terminal_child_session_ids == {_CHILD}
        assert session.api_error is not None and session.api_error["resets_at"], "次に試す時刻を一覧に出す"
        connections.order = ("credits", "subscription")
        owner._connection_waits.clear()
        await owner._advance_child_session_wait(session)
        assert delivered.await_count == 1


async def test_child_completion_starts_on_the_reached_subscription_as_the_last_resort(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Connections(monkeypatch, "credits", "subscription").held = True
    async with claude_manager(monkeypatch, None) as (owner, backend):
        session = _parent(tmp_path)
        assert session.has_started_work
        owner.sessions[session.session_id] = session
        api_credits.record_shortage("claude")
        session.live_tasks.clear()
        session.live_child_session_ids.clear()
        session.terminal_child_session_ids.add(_CHILD)
        used: list[str] = []

        async def start(prompt: Any, *_args: object, connection_kind: str, **_kwargs: object) -> state.SessionState:
            used.append(connection_kind)

            async def deliver(_text: str) -> None:
                return

            await prompt.deliver(deliver)
            return session

        monkeypatch.setattr(backend, "_start_owned_task", start)
        monkeypatch.setitem(backend._channels, session.session_id, AsyncMock())
        await owner._advance_child_session_wait(session)
        del backend._channels[session.session_id]
        assert used == ["subscription"] and session.status == "running" and session.error is None


async def test_failed_return_after_an_early_recovery_continues_on_the_paid_connection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Connections(monkeypatch, "subscription", "payg")
    now = time.time()
    monkeypatch.setattr(resume_waits, "_latest_window", lambda _type: {"used_percent": 0.0, "observed_at": now + 60})
    limit = UsageLimitState("rejected", "seven_day", int(now) + 3 * 86400)
    async with claude_manager(monkeypatch, None) as (owner, _backend):
        session = _parent(tmp_path)
        owner.sessions[session.session_id] = session
        connection_plan.use(session, claude_connection.Connection("payg"))
        session.claude_blocks["subscription"] = claude_connection_plan.refused(
            "subscription", "usage_limit", now - 3600, limit=limit
        )
        paid = claude_connection.Connection("payg")
        assert connection_plan.connection_for_turn(session, paid).kind == "subscription"
        connection_plan.postpone(session, "subscription")
        assert connection_plan.connection_for_turn(session, paid).kind == "payg", "失敗した接続をすぐ試し直した"
        later = time.time() + claude_connection_plan.CHECK_SECONDS + 1
        monkeypatch.setattr(connection_plan, "time", types.SimpleNamespace(time=lambda: later))
        assert connection_plan.connection_for_turn(session, paid).kind == "subscription"


async def test_balance_wait_continues_when_the_shortage_was_seen_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Connections(monkeypatch, "credits")
    async with claude_manager(monkeypatch, None) as (owner, _backend):
        session = state.SessionState("waiting", str(tmp_path), engine="claude", claude_connection="credits")
        session.model_type = "execute"
        session.status = "running"
        session.availability_checked = True
        owner.sessions[session.session_id] = session
        failure = {"message": "Credit balance is too low", "apiErrorStatus": 400}
        assert resume_waits.begin_usage_limit_wait(session, {"status": "failed", "agent_message": "", "error": failure})
        resumed = AsyncMock()
        monkeypatch.setattr(owner, "_resume_claude_wait", resumed)
        assert isinstance(session.hold, turn_state.UsageLimitWait)
        session.hold_result(dataclasses.replace(session.hold, resume_at=0.0))
        await owner._advance_child_session_wait(session)
        assert not resumed.await_count and session.status == "running"
        hold = session.hold
        assert isinstance(hold, turn_state.UsageLimitWait) and hold.resume_at > asyncio.get_running_loop().time()


@pytest.mark.parametrize(("used", "ago", "expected"), [(0.0, 0, "subscription"), (0.0, 7200, "payg"), (99.0, 0, "payg")])
async def test_early_recovery_moves_every_scene_back(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, used: float, ago: float, expected: str
) -> None:
    _Connections(monkeypatch, "subscription", "payg")
    now = time.time()
    monkeypatch.setattr(resume_waits, "_latest_window", lambda _type: {"used_percent": used, "observed_at": now - ago})
    monkeypatch.setattr(launch_admission, "_refresh_claude_quota", lambda _role: False)
    limit = UsageLimitState("rejected", "seven_day", int(now) + 3 * 86400)
    refused = claude_connection_plan.refused("subscription", "usage_limit", now - 3600, limit=limit)
    async with claude_manager(monkeypatch, None) as (owner, backend):
        session = _parent(tmp_path)
        owner.sessions[session.session_id] = session
        connection_plan.use(session, claude_connection.Connection("payg"))
        session.claude_blocks["subscription"] = refused
        moves = expected == "subscription"
        selected = connection_plan.connection_for_turn(session, claude_connection.Connection("payg"))
        assert selected.kind == expected, "再開"
        assert (await backend.connection_change(session) is not None) is moves, "次のturn"
        restart = AsyncMock()
        monkeypatch.setattr(backend, "restart", restart)
        await owner._advance_child_session_wait(session)
        assert restart.await_count == moves, "子を待つ間"


async def test_followup_is_decided_again_when_the_cli_was_replaced(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with claude.ClaudeServerManager() as backend:
        session = _parent(tmp_path)
        old, new = object(), object()
        backend._channels[session.session_id] = old  # ty: ignore[invalid-assignment]
        swaps: list[asyncio.Task[None]] = []

        async def replace() -> None:
            async with session.turn_control_lock:
                backend._channels[session.session_id] = new  # ty: ignore[invalid-assignment]

        async def decide(*_args: object) -> dict[str, object] | None:
            if swaps:
                return {"delivery": "reply_started", "previous_result": None}
            swaps.append(asyncio.create_task(replace()))
            await asyncio.sleep(0)
            return None

        monkeypatch.setattr(backend, "_restart_for_reply", decide)
        result = await backend.send_message(session, "追送")
        assert result["delivery"] == "reply_started", "止まったCLIへ送った"
        del backend._channels[session.session_id]
