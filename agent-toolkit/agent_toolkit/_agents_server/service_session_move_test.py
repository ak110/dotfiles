import asyncio
import pathlib
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import codex, service_io, service_rpc, state, turn_state
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.service_context import Conversation, ServiceManagers
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_resources import ResourceBroker
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.runtime_environment import CallerContext


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["close", "move", "abort", "uncertain", "restore"])
async def test_disconnected_collection_during_generation_change(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    target = {"generation": "G1", "epoch": 1, "process": "1:owner"}
    managers = ServiceManagers(state_root=tmp_path)
    coordinator = ServiceCoordinator(target, tmp_path, managers, Mock(), Mock())
    monkeypatch.setattr(coordinator.registry, "current", lambda: {"generation": "G3", "epoch": 3, "process": "3:new"})
    broker = ResourceBroker("G1")
    runtime = coordinator.bind_runtime(service_io.Runtime("G1", target, broker))
    identifier = "session"
    session = state.SessionState(
        identifier, str(tmp_path), engine="codex", status="completed", turn_end=turn_state.TurnEnd.COMPLETED
    )
    manager = AgentsServerManager(None)
    manager.sessions[identifier] = session
    conversation = managers.conversations["parent"] = Conversation(manager, CallerContext({}, tmp_path), runtime)
    conversation.hosts[1] = Mock(exists=Mock(return_value=False))
    backend = manager._backends["codex"] = codex.AppServerManager(manager.sessions)
    conversation.stack.push_async_callback(manager.close)
    entered = asyncio.Event()
    proceed = asyncio.Event()
    stopped = AsyncMock(return_value=[])

    async def shutdown() -> list[str]:
        entered.set()
        await proceed.wait()
        return await stopped()

    resource = broker.register({"shutdown": shutdown, "close": AsyncMock(), "read": AsyncMock(return_value="稼働")})
    descriptor = {"identifier": resource, "sequence": 0, "origin": runtime.target, "pid": None, "environment": {}}
    with service_io.bind(runtime):
        await backend.adopt_session(session, descriptor, {})
    client = coordinator._client(backend, identifier)
    calls: list[str] = []
    receipts: set[str] = set()

    async def request(_target: dict, operation: str, arguments: dict) -> dict:
        calls.append(operation)
        receipts.add(arguments["transfer_id"])
        if operation == "prepare_move":
            entered.set()
            await proceed.wait()
            return {"prepared": True}
        if operation == "accept":
            if order == "move":
                return {"owned": True}
            raise EOFError("受入応答なし")
        if operation == "move_status":
            if order == "uncertain" and calls.count(operation) == 1:
                raise EOFError("照合応答なし")
            return {"owned": order == "uncertain", "prepared": order != "uncertain"}
        assert operation == "abort_move"
        return {"owned": False}

    monkeypatch.setattr(service_rpc, "request", request)
    if order == "restore":
        adopt = backend.adopt_session
        attempts = 0

        async def restore(*args: Any) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise EOFError("復元の中断")
            await adopt(*args)

        monkeypatch.setattr(backend, "adopt_session", restore)
    later = Conversation(
        Mock(
            sessions={},
            expired_sessions={},
            _recovery_attempts={},
            _pending_resumes={},
            has_held_replies=Mock(return_value=False),
        ),
        CallerContext({}, tmp_path),
    )
    try:
        if order == "close":
            managers.conversations["later"] = later
            collecting = asyncio.create_task(managers._collect_disconnected_conversations())
            await entered.wait()
            coordinator.boundary(session, client)
            assert not (await coordinator.move(identifier))["moved"]
            assert not calls and not client.transferred
            proceed.set()
            await collecting
        else:
            assert not await coordinator.tick()
            await entered.wait()
            managers.conversations["later"] = later
            await managers._collect_disconnected_conversations()
            assert "later" not in managers.conversations and "parent" in managers.conversations
            stopped.assert_not_awaited()
            proceed.set()
            task = coordinator._moving[identifier]
            if order == "move":
                assert (await task)["moved"]
            else:
                with pytest.raises(ActionableError if order == "uncertain" else EOFError):
                    await task
            if order in {"uncertain", "restore"}:
                session.retention_deadline = asyncio.get_running_loop().time()
                manager._expire_retained_session(session)
                assert identifier in manager._retention_timers
                manager._expire_session(identifier)
                assert manager.sessions[identifier] is session
                assert identifier not in manager._resource_release_tasks
                await managers._collect_disconnected_conversations()
                assert "parent" in managers.conversations
                stopped.assert_not_awaited()
                await coordinator.tick()
                await coordinator._moving[identifier]
                assert not conversation.moving and not coordinator._pending_restores and not coordinator._uncertain
                if order == "restore":
                    manager._expire_retained_session(session)
                    await manager._wait_for_resource_release(identifier)
                    assert identifier in manager.expired_sessions
                assert identifier not in manager._retention_timers
            assert len(receipts) == 1 and calls.count("accept") == 1
            await managers._collect_disconnected_conversations()
            if order in {"move", "uncertain"}:
                stopped.assert_not_awaited()
                with pytest.raises(PermissionError):
                    await broker.release(resource, runtime.owner)
                assert await broker.call(resource, "G3", "read", {}) == "稼働"
                await broker.release(resource, "G3")
        if order not in {"move", "uncertain"}:
            stopped.assert_awaited_once()
        assert not managers.conversations and not broker.owners()
    finally:
        proceed.set()
        await asyncio.gather(*coordinator._moving.values(), return_exceptions=True)
        await manager.close()
        for remaining in backend._clients.values():
            assert isinstance(remaining, service_io.CodexResource)
            await remaining.detach()


@pytest.mark.asyncio
async def test_agy_session_with_held_replies_keeps_old_owner_and_queues_followup(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp.types import CallToolRequestParams, CallToolResult, TextContent

    from agent_toolkit._agents_server import mcp_tools
    from agent_toolkit._agents_server.service_coordinator_test import _coordinator

    coordinator, session, backend = _coordinator(tmp_path, monkeypatch)
    session.engine = "agy"
    session.status = "completed"
    session.record_turn_completed()
    backend._held_replies = {session.session_id: ["先行の預かり"]}
    conversation = coordinator.managers.conversations["parent"]
    conversation.manager._backends["agy"] = backend
    conversation.manager.has_held_replies.side_effect = lambda sid=None: sid is None or sid == session.session_id
    monkeypatch.setattr(coordinator.registry, "current", lambda: {"generation": "G2", "epoch": 2, "process": "2:new"})
    await coordinator.gate.observe_current({"generation": "G2", "epoch": 2, "process": "2:new"})

    assert not coordinator._ended_turn(session)
    assert await coordinator.move(session.session_id) == {"moved": False}

    queued = AsyncMock(return_value=CallToolResult(content=[TextContent(type="text", text='{"delivery": "queued"}')]))
    monkeypatch.setattr(mcp_tools.mcp, "_call_registered_tool", queued)
    monkeypatch.setattr(coordinator, "_check_handoff_send", AsyncMock())
    params = CallToolRequestParams(name="send_message", arguments={"session_id": session.session_id, "prompt": "追送"})
    outcome = await coordinator.owned_call("parent", conversation.caller, params)

    assert "move_required" not in outcome
    assert not outcome["result"].get("isError")
    queued.assert_awaited_once_with(None, params)


@pytest.mark.asyncio
async def test_agy_move_waits_for_run_task_to_release_gemini_credit_slot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_toolkit._agents_server import gemini
    from agent_toolkit._agents_server.service_coordinator_test import _coordinator
    from agent_toolkit._agents_server.service_move_source import MoveSource
    from agent_toolkit._common import state_paths

    monkeypatch.setattr(state_paths, "lock_dir", lambda: tmp_path / "locks")
    coordinator, session, backend = _coordinator(tmp_path, monkeypatch)
    session.engine = "agy"
    session.status = "completed"
    session.record_turn_completed()
    manager = coordinator.managers.conversations["parent"].manager
    locked = asyncio.Event()
    release = asyncio.Event()

    async def finishing_run() -> None:
        with gemini.credit_slot():
            locked.set()
            await release.wait()

    run_task = asyncio.create_task(finishing_run())
    await locked.wait()
    backend._task_sessions = {run_task: session.session_id}

    source = MoveSource(None, backend, session)
    saving = asyncio.create_task(source.save_control_state(manager))
    await asyncio.sleep(0.05)
    assert not saving.done()

    release.set()
    async with asyncio.timeout(5):
        await saving
    with gemini.credit_slot():
        pass
