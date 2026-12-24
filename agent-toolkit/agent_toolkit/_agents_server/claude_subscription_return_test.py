from __future__ import annotations

import asyncio
import json
import pathlib
import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    api_credits,
    claude,
    connection_plan,
    service_state,
    session_views,
    state,
    turn_state,
    wait_output_tracking,
)
from agent_toolkit._atk import claude_connection, claude_connection_plan
from agent_toolkit._common.claude_usage_limit import UsageLimitState
from agent_toolkit._testing.agents_server_support_claude import AssistantMessage, claude_manager

pytestmark = [pytest.mark.usefixtures("agents_server_isolation"), pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _connections(monkeypatch: pytest.MonkeyPatch) -> None:
    kinds: tuple[claude_connection.ConnectionKind, ...] = ("subscription", "payg")
    connections = tuple(claude_connection.Connection(kind) for kind in kinds)
    monkeypatch.setattr(claude_connection, "candidates", lambda *_a, **_kw: claude_connection.Candidates(connections))
    monkeypatch.setattr(claude_connection, "apply_current_settings", lambda connection, **_kw: connection)


@pytest.mark.parametrize(("offset", "expected"), [(-1, "subscription"), (3600, "payg"), (None, "payg")])
@pytest.mark.parametrize("model_type", ["execute", "orchestrate"])
@pytest.mark.parametrize("version", ["now", "before"])
async def test_released_conversation_returns_after_the_reset(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    offset: int | None,
    expected: str,
    model_type: str,
    version: str,
) -> None:
    retry_at = None if offset is None else time.time() + offset
    ended = state.SessionState("ended", str(tmp_path), engine="claude", claude_connection="payg")
    if version == "now" and retry_at is not None:
        ended.claude_blocks["subscription"] = _limited(retry_at)
    codec = service_state._StateCodec()
    stored = json.loads(json.dumps(codec.encode(state.SessionResumeState.from_session(ended))))
    if version == "before":
        del stored["fields"]["claude_blocks"]
        stored["fields"]["claude_subscription_retry_at"] = codec.encode(retry_at)
    saved = codec.decode(stored)
    resumed = state.SessionState("ended", str(tmp_path), engine="claude")
    async with claude.ClaudeServerManager() as backend:
        start = AsyncMock(return_value=resumed)
        monkeypatch.setattr(backend, "_start_owned_task", start)
        await backend.resume(
            "ended",
            state.ResumePrompt("続行"),
            str(tmp_path),
            model_type=model_type,
            connection_kind="payg",
            connection_blocks=connection_plan.saved_blocks(saved),
        )
    assert start.await_args is not None and start.await_args.kwargs["connection_kind"] == expected


def _limited(retry_at: float) -> claude_connection_plan.Block:
    limit = UsageLimitState("rejected", "five_hour", int(retry_at))
    return claude_connection_plan.Block("usage_limit", 0.0, retry_at, limit=limit)


def _waiting(tmp_path: pathlib.Path, *, tasks: tuple[str, ...]) -> state.SessionState:
    session = state.SessionState("waiting", str(tmp_path), engine="claude", claude_connection="payg", model_type="execute")
    session.turn_seq = 1
    session.cli_turn_state = "idle"
    session.claude_blocks["subscription"] = _limited(time.time() - 1)
    commands = {"wait": "atk agents wait", "check": "make test"}
    for name in tasks:
        message: Any = AssistantMessage("")
        message.content = [{"id": f"use-{name}", "name": "Bash", "input": {"command": commands[name]}}]
        wait_output_tracking.consume_claude_agents_server_message(session, message)
        session.live_tasks[name] = state.LiveTask(
            "local_bash", name, "2026-12-24T00:00:00+09:00", f"use-{name}" in session.agents_wait_tool_uses
        )
    result = {"status": "completed", "agent_message": "待機中: wait", "error": None}
    session.hold_result(turn_state.BackgroundWait(result, None))
    session.status = "running"
    return session


@pytest.mark.parametrize(
    ("tasks", "fails", "kinds"),
    [
        (("wait",), False, ["subscription"]),
        (("wait",), True, ["subscription", "payg"]),
        (("wait", "check"), False, []),
        ((), False, []),
    ],
)
async def test_conversation_waiting_only_for_children_returns_during_the_wait(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, tasks: tuple[str, ...], fails: bool, kinds: list[str]
) -> None:
    async with claude_manager(monkeypatch, None) as (owner, backend):
        session = _waiting(tmp_path, tasks=tasks)
        owner.sessions[session.session_id] = session
        session.live_child_session_ids.add("a2-00000000-0000-4000-8000-000000000001")
        used: list[str] = []
        prompts: list[str] = []

        async def start(
            prompt: state.ResumePrompt, *_args: object, connection_kind: claude_connection.ConnectionKind, **_options: object
        ) -> Any:
            used.append(connection_kind)
            if fails and connection_kind == "subscription":
                raise RuntimeError("起動の失敗")

            async def deliver(value: str) -> None:
                prompts.append(value)

            await prompt.deliver(deliver)
            connection_plan.use(session, claude_connection.Connection(connection_kind))
            return session

        monkeypatch.setattr(backend, "_start_owned_task", start)
        for _ in range(2):
            await owner._advance_child_session_wait(session)
        assert used == kinds
        assert session.claude_connection == (kinds[-1] if kinds else "payg")
        assert all("atk agents wait" in prompt for prompt in prompts) and len(prompts) == bool(kinds)
        assert session.live_child_session_ids, "子の追跡を失った"


@pytest.mark.parametrize("kind", ["payg", "credits"])
@pytest.mark.parametrize(
    ("tasks", "moves", "moves_during_wait"),
    [(("wait",), True, True), ((), True, False), (("wait", "check"), False, False)],
    ids=["待機のコマンド", "子だけ", "検査が動く"],
)
async def test_followup_while_waiting_for_children_leaves_the_connection(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: claude_connection.ConnectionKind,
    tasks: tuple[str, ...],
    moves: bool,
    moves_during_wait: bool,
) -> None:
    order: tuple[claude_connection.ConnectionKind, ...] = (
        ("credits", "subscription") if kind == "credits" else ("subscription", "payg")
    )
    connections = tuple(claude_connection.Connection(item) for item in order)
    monkeypatch.setattr(claude_connection, "candidates", lambda *_a, **_kw: claude_connection.Candidates(connections))
    async with claude_manager(monkeypatch, None) as (owner, backend):
        used: list[str] = []
        prompts: list[str] = []

        async def start(prompt: state.ResumePrompt, *_args: object, connection_kind: str, **_options: object) -> Any:
            used.append(connection_kind)

            async def deliver(value: str) -> None:
                prompts.append(value)

            await prompt.deliver(deliver)
            return owner.sessions["waiting"]

        channel = AsyncMock()
        channel.send = lambda *_a, **_kw: _receipt(used)
        monkeypatch.setattr(backend, "_start_owned_task", start)
        monkeypatch.setattr(backend, "_stop_owned_task", AsyncMock())

        def waiting() -> state.SessionState:
            session = _waiting(tmp_path, tasks=tasks)
            session.claude_connection = kind
            if kind == "credits":
                session.claude_blocks.clear()
                api_credits.record_shortage("claude")
            session.live_child_session_ids.add("a2-00000000-0000-4000-8000-000000000001")
            owner.sessions["waiting"] = session
            return session

        await owner._advance_child_session_wait(waiting())
        assert used == ["subscription"] * moves_during_wait
        used.clear()
        prompts.clear()
        session = waiting()
        monkeypatch.setitem(backend._channels, "waiting", channel)
        await backend.send_message(session, "追送")
        assert used == ["subscription" if moves else "payg"], "検査が動く間は、今の接続のCLIへ渡す"
        assert session.live_child_session_ids, "子の追跡を失った"
        assert [prompt.endswith("追送") for prompt in prompts] == [True] * moves
        assert ["atk agents wait" in prompt for prompt in prompts] == [bool(tasks)] * moves
        monkeypatch.delitem(backend._channels, "waiting")


async def test_wait_with_an_unread_followup_is_not_interrupted(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with claude_manager(monkeypatch, None) as (owner, backend):
        session = _waiting(tmp_path, tasks=("wait",))
        owner.sessions[session.session_id] = session
        session.live_child_session_ids.add("a2-00000000-0000-4000-8000-000000000001")
        resume = AsyncMock(return_value={"delivery": "reply_started"})
        monkeypatch.setattr(backend, "restart", resume)
        session.followup_prompts += ("もう1つ直す",)
        await owner._advance_child_session_wait(session)
        assert not resume.await_count, "読む前の追送ごとCLIを止めた"
        session.cli_idle_followups = 1
        await owner._advance_child_session_wait(session)
        assert resume.await_count == 1


@pytest.mark.parametrize("effort", ["low", "high"])
@pytest.mark.parametrize(("offset", "expected"), [(-1, "subscription"), (3600, "payg")])
async def test_next_turn_returns_even_when_the_effort_changed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, effort: str, offset: int, expected: str
) -> None:
    session = state.SessionState(
        "worker", str(tmp_path), engine="claude", claude_connection="payg", model_type="execute", effort="high"
    )
    session.turn_seq, session.status = 1, "completed"
    session.record_turn_completed()
    session.claude_blocks["subscription"] = _limited(time.time() + offset)
    session.claude_applied_effort = effort
    async with claude.ClaudeServerManager() as backend:
        backend.sessions["worker"] = session
        used: list[str] = []

        async def start(*_args: object, connection_kind: str, **_options: object) -> state.SessionState:
            used.append(connection_kind)
            return session

        channel = AsyncMock()
        channel.send = lambda *_a, **_kw: _receipt(used)
        monkeypatch.setitem(backend._channels, "worker", channel)
        monkeypatch.setattr(backend, "_start_owned_task", start)
        monkeypatch.setattr(backend, "_stop_owned_task", AsyncMock())
        await backend.send_message(session, "追送")
    assert used == [expected]


def _receipt(used: list[str]) -> asyncio.Future[tuple[str, None]]:
    used.append("payg")
    future: asyncio.Future[tuple[str, None]] = asyncio.get_running_loop().create_future()
    future.set_result(("reply_started", None))
    return future


async def test_agents_see_the_connection() -> None:
    row = {"session_id": "a2-x", "status": "running", "connection": "payg"}
    assert session_views.public_session(row)["connection"] == "payg"
