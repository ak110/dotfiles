from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Generator
from pathlib import Path
from typing import Any, cast

import pytest

from agent_toolkit._agents_server import agent_operations, codex, codex_clients, state, state_publication
from agent_toolkit._agents_server.session_errors import KILL_NOT_DELIVERED_NEXT_ACTION, ActionableTimeoutError
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import codex_memory_app_server as harness
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.codex_backend_support import _completed_turn, _InspectableAppServerManager, _overloaded_turn

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")

_FAILURE = "通知を処理できない"


def _stream_final_answer(client: harness.MemoryAppServer, session: state.SessionState) -> None:

    item = {"type": "agentMessage", "id": "final", "text": "", "phase": "final_answer"}
    client.emit("item/started", {"threadId": session.session_id, "turnId": session.turn_id, "item": item})
    for index in range(300):
        params = {"threadId": session.session_id, "turnId": session.turn_id, "itemId": "final", "delta": f"{index} "}
        client.emit("item/agentMessage/delta", params)


@contextlib.contextmanager
def _stopped_when_published(clients: list[harness.MemoryAppServer]) -> Generator[dict[str, bool]]:
    stopped: dict[str, bool] = {}

    def record(session: state.SessionState) -> None:
        [client] = [client for client in clients if client.thread_id == session.session_id]
        stopped[session.session_id] = client.stopped

    state_publication.add_terminal_listener(record)
    try:
        yield stopped
    finally:
        state_publication.remove_terminal_listener(record)


async def _start_other(backend: codex.AppServerManager, monkeypatch: pytest.MonkeyPatch, cwd: Path) -> state.SessionState:
    create = codex_clients.JsonRpcProcess

    def factory(*args: Any, **kwargs: Any) -> harness.MemoryAppServer:
        client = cast(harness.MemoryAppServer, create(*args, **kwargs))
        client.thread_id = "other-thread"
        return client

    monkeypatch.setattr(codex_clients, "JsonRpcProcess", factory)
    return await backend.start("別の作業", str(cwd))


async def _until_idle(backend: codex.AppServerManager, *sessions: state.SessionState) -> None:
    await harness.until(backend, lambda: all(session.status == "running" for session in sessions))


def _before_each_notification(backend: codex.AppServerManager, before: Callable[[], Awaitable[None]]) -> None:
    handle = backend._handle_notification

    async def handled(message: dict[str, Any], **kwargs: Any) -> None:
        await before()
        await handle(message, **kwargs)

    backend._handle_notification = handled  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]


@pytest.mark.asyncio
async def test_a_failed_notification_stops_own_app_server_before_failure_is_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = asyncio.Event()

    async def before() -> None:
        if failing.is_set():
            raise RuntimeError(_FAILURE)

    async with harness.environment(tmp_path, monkeypatch) as (owner, backend, clients):
        _before_each_notification(backend, before)
        session = await backend.start("作業", str(tmp_path))
        other = await _start_other(backend, monkeypatch, tmp_path)
        await _until_idle(backend, session, other)
        with _stopped_when_published(clients) as stopped:
            failing.set()
            _stream_final_answer(clients[0], session)
            await harness.until(backend, lambda: session.terminal)
            failing.clear()
        assert session.status == "failed"
        assert isinstance(session.error, dict) and _FAILURE in session.error["message"]
        assert stopped == {session.session_id: True}
        response = await owner.kill(session.session_id, timeout=5)
        assert (response["status"], response["kill_requested"]) == ("failed", False)

        final_message = "状態: completed\n結果: 別の作業の成果"
        answer = {"type": "agentMessage", "id": "answer", "text": final_message}
        turn = {"id": other.turn_id, "status": "completed", "error": None, "items": [answer]}
        clients[1].emit("turn/completed", {"threadId": other.session_id, "turn": turn})
        await harness.until(backend, lambda: other.result_available)
        assert (other.status, other.agent_message) == ("completed", final_message)
        assert not clients[1].stopped


@pytest.mark.asyncio
async def test_reader_failure_stops_app_server_before_failure_is_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with harness.environment(tmp_path, monkeypatch) as (owner, backend, clients):
        session = await backend.start("作業", str(tmp_path))
        with _stopped_when_published(clients) as stopped:
            clients[0].stream.feed_data(b"{not json\n")
            await harness.until(backend, lambda: session.terminal)
        assert session.status == "failed"
        assert stopped == {session.session_id: True}
        response = await owner.kill(session.session_id, timeout=5)
    assert (response["status"], response["kill_requested"]) == ("failed", False)


@pytest.mark.asyncio
async def test_kill_while_app_server_stops_waits_for_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    failing = asyncio.Event()

    async def before() -> None:
        if failing.is_set():
            raise RuntimeError(_FAILURE)

    async with harness.environment(tmp_path, monkeypatch) as (owner, backend, clients):
        _before_each_notification(backend, before)
        session = await backend.start("作業", str(tmp_path))
        await _until_idle(backend, session)
        release = clients[0].close_release = asyncio.Event()
        waiting = asyncio.Event()
        wait_failure = backend._wait_failure_published

        async def observe_wait(current: state.SessionState) -> None:
            waiting.set()
            await wait_failure(current)

        monkeypatch.setattr(backend, "_wait_failure_published", observe_wait)
        try:
            failing.set()
            _stream_final_answer(clients[0], session)
            while not clients[0].closed:
                await asyncio.sleep(0.01)
            kill = asyncio.create_task(owner.kill(session.session_id, timeout=30))
            await asyncio.wait_for(waiting.wait(), 15)
            assert session.interrupt_requested
            assert not kill.done()
            assert not session.terminal
        finally:
            release.set()
        response = await kill
    assert response["status"] == "failed"
    assert "turn/interrupt" not in [method for method, _ in clients[0].requests]


@pytest.mark.asyncio
async def test_kill_reports_next_action_without_an_owned_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with harness.environment(tmp_path, monkeypatch) as (owner, backend, _clients):
        session = await backend.start("作業", str(tmp_path))
        with monkeypatch.context() as patch:
            patch.setattr(backend, "_owned_client", lambda _session: None)
            with pytest.raises(ActionableError) as error:
                await owner.kill(session.session_id, timeout=5)
        assert error.value.next_action == KILL_NOT_DELIVERED_NEXT_ACTION


@pytest.mark.asyncio
async def test_kill_awaiting_interrupt_response_survives_reader_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kill_timeout = 20.0
    async with harness.environment(tmp_path, monkeypatch) as (owner, backend, clients):
        session = await backend.start("作業", str(tmp_path))
        clients[0].silent.add("turn/interrupt")
        kill = asyncio.create_task(owner.kill(session.session_id, timeout=kill_timeout))
        while "turn/interrupt" not in [method for method, _ in clients[0].requests]:
            await asyncio.sleep(0.01)
        clients[0].stream.feed_data(b"{not json\n")
        assert (await kill)["status"] == "failed"
        again = await owner.kill(session.session_id, timeout=5)
    assert (again["status"], again["kill_requested"]) == ("failed", False)


@pytest.mark.parametrize(
    ("consumer_fails", "expected"),
    [(False, ("interrupted", True)), (True, ("failed", False))],
)
@pytest.mark.asyncio
async def test_kill_during_final_answer_is_determined_even_after_consumer_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, consumer_fails: bool, expected: tuple[str, bool]
) -> None:
    streaming = asyncio.Event()

    async def before() -> None:
        if consumer_fails and streaming.is_set():
            raise RuntimeError(_FAILURE)

    async with harness.environment(tmp_path, monkeypatch) as (owner, backend, clients):
        _before_each_notification(backend, before)
        session = await backend.start("作業", str(tmp_path))
        streaming.set()
        _stream_final_answer(clients[0], session)
        if consumer_fails:
            await harness.until(backend, lambda: session.terminal)
            assert isinstance(session.error, dict) and _FAILURE in session.error["message"]
        response = await owner.kill(session.session_id, timeout=5)
    assert (response["status"], response["kill_requested"]) == expected


@pytest.mark.parametrize(
    "cause",
    ["stalled_notification", "silent_app_server"],
)
@pytest.mark.asyncio
async def test_undetermined_kill_records_stage_and_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, cause: str
) -> None:
    hold = asyncio.Event()
    stalled = asyncio.Event()
    release = asyncio.Event()

    async def before() -> None:
        if hold.is_set():
            stalled.set()
            await release.wait()

    async with harness.environment(tmp_path, monkeypatch) as (owner, backend, clients):
        _before_each_notification(backend, before)
        session = await backend.start("作業", str(tmp_path))
        try:
            if cause == "stalled_notification":
                hold.set()
                _stream_final_answer(clients[0], session)
                await stalled.wait()
            else:
                clients[0].silent.add("turn/interrupt")
            loop = asyncio.get_running_loop()
            clock = loop.time
            send = clients[0]._send

            async def expire_after_send(message: dict[str, Any], **kwargs: Any) -> None:
                await send(message, **kwargs)
                if message.get("method") == "turn/interrupt":
                    monkeypatch.setattr(loop, "time", lambda: clock() + 20)

            monkeypatch.setattr(clients[0], "_send", expire_after_send)
            with (
                caplog.at_level(logging.WARNING, logger="agent-toolkit.agents-server.codex"),
                pytest.raises(ActionableTimeoutError, match="interrupt delivery is undetermined"),
            ):
                await owner.kill(session.session_id, timeout=15)
        finally:
            release.set()
    [record] = [record for record in caplog.records if "turn/interrupt" in record.getMessage()]
    message = record.getMessage()
    assert f"session_id={session.session_id}" in message
    assert "stage=応答待ち" in message
    assert "'reader_failure': None" in message


@pytest.mark.asyncio
async def test_kill_publishes_result_before_live_child_finishes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with harness.environment(tmp_path, monkeypatch) as (owner, backend, clients):
        session = await backend.start("作業", str(tmp_path))
        await _until_idle(backend, session)
        child = "child-1"
        session.live_child_session_ids.add(child)
        session.agent_message = "中断前の結果"

        manager_conversation.use(monkeypatch, owner)
        result = await agent_operations.kill(session.session_id, timeout=2)
        assert child in (result.get("error") or {}).get("unobservedSessions", [])
        assert (result["status"], result["kill_requested"]) == ("interrupted", True)
        assert child in session.live_child_session_ids
        published = session.final_responses
        assert dict(published)[session.turn_seq] == session.agent_message

        for item in (
            {
                "type": "commandExecution",
                "id": "child-wait",
                "command": "atk agents wait",
                "aggregatedOutput": json.dumps({"session_id": child, "status": "completed"}),
                "exitCode": 0,
            },
            {"type": "agentMessage", "id": "late-message", "text": "遅れて届いた回答"},
        ):
            await backend._handle_notification(
                {
                    "method": "item/completed",
                    "params": {"threadId": session.session_id, "turnId": session.turn_id, "item": item},
                }
            )
        assert child not in session.live_child_session_ids
        assert session.final_responses == published
        assert session.status == "interrupted" and not session.awaiting_auto_resume
        assert [method for method, _ in clients[0].requests].count("turn/start") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_interrupted_request_bypasses_result_recovery(tmp_path: Path, status: str) -> None:
    session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1", turn_seq=2)
    session.interrupt_requested = True
    session.launch_kind = "explore"
    session.agent_message = "不正な返却本文"
    async with _InspectableAppServerManager({session.session_id: session}) as manager:
        await manager.handle_notification(_completed_turn(session) if status == "completed" else _overloaded_turn(session))

        assert session.result_available and session.status == status
        assert not session.awaiting_auto_resume
        if status == "completed":
            assert session.error["resultContract"]
