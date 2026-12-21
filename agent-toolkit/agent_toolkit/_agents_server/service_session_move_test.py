import asyncio
import pathlib
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import (
    codex,
    service_io,
    service_move_pacing,
    service_move_source,
    service_rpc,
    state,
    turn_state,
)
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.service_context import Conversation, ServiceManagers
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_resources import ResourceBroker
from agent_toolkit._common import runtime_environment, session_registry
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.runtime_environment import CallerContext


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["close", "move", "abort", "uncertain", "restore", "recheck", "exited"])
async def test_disconnected_collection_during_generation_change(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    clock = 0.0
    monkeypatch.setattr(service_move_pacing, "now", lambda: clock)
    target = {"generation": "G1", "epoch": 1, "process": "1:owner", "server_instance": "G1"}
    managers = ServiceManagers(state_root=tmp_path)
    coordinator = ServiceCoordinator(target, tmp_path / "state/agent-toolkit/services/agents-server", managers, Mock(), Mock())
    monkeypatch.setattr(coordinator.registry, "current", lambda: {"generation": "G3", "epoch": 3, "process": "3:new"})
    if order == "exited":
        from agent_toolkit._common import agents_generation_index

        reserved = {"generation": "G3", "epoch": 3, "process": "3:30", "server_instance": "G3"}
        monkeypatch.setattr(coordinator.registry, "current", lambda: reserved)
        monkeypatch.setattr(agents_generation_index, "observe_generation_process", lambda *_: False)
    broker = ResourceBroker("G1")
    runtime = coordinator.bind_runtime(service_io.Runtime("G1", target, broker))
    identifier = "session"
    session = state.SessionState(
        identifier, str(tmp_path), engine="codex", status="completed", turn_end=turn_state.TurnEnd.COMPLETED
    )
    manager = AgentsServerManager(None)
    manager.sessions[identifier] = session
    conversation = managers.conversations["parent"] = Conversation(
        manager,
        CallerContext(
            {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "AGENT_TOOLKIT_STORAGE_ROOT": str(tmp_path)}, tmp_path
        ),
        runtime,
    )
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
            if order == "exited":
                raise ConnectionRefusedError
            if order == "uncertain" and calls.count(operation) == 1:
                raise EOFError("照合応答なし")
            return {"owned": order == "uncertain", "prepared": order != "uncertain"}
        assert operation == "abort_move"
        return {"owned": False}

    monkeypatch.setattr(service_rpc, "request", request)
    if order == "recheck":
        from agent_toolkit._agents_server.service_move_source import MoveSource

        confirm = MoveSource.confirm_owner

        async def reject_once(source: MoveSource, runtime: service_io.Runtime | None) -> None:
            monkeypatch.setattr(MoveSource, "confirm_owner", confirm)
            raise PermissionError("一時的に所有確認を拒否")

        monkeypatch.setattr(MoveSource, "confirm_owner", reject_once)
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
            elif order == "recheck":
                with pytest.raises(PermissionError, match="一時的に所有確認を拒否"):
                    await task
                await _check_restoration(coordinator, conversation, session, monkeypatch)
            else:
                with pytest.raises(ActionableError if order in {"uncertain", "exited"} else EOFError):
                    await task
            if order == "exited":
                assert broker.owners()[resource] == "G3"
                monkeypatch.setattr(
                    coordinator.registry, "current", lambda: {"generation": "G4", "epoch": 4, "process": "4:40"}
                )
                record = session_registry.SessionResolution(
                    session_registry.Resolution.TERMINAL, server_instance="G1", recorded_turn_seq=session.turn_seq
                )
                monkeypatch.setattr(session_registry, "resolve", Mock(return_value=record))
            if order in {"uncertain", "restore", "recheck", "exited"}:
                session.retention_deadline = asyncio.get_running_loop().time()
                manager._expire_retained_session(session)
                assert identifier in manager._retention_timers
                manager._expire_session(identifier)
                assert manager.sessions[identifier] is session
                assert identifier not in manager._resource_release_tasks
                await managers._collect_disconnected_conversations()
                assert "parent" in managers.conversations
                stopped.assert_not_awaited()
                if order != "recheck":
                    await coordinator.tick()
                    assert identifier not in coordinator._moving
                    clock = 5.0
                await coordinator.tick()
                await coordinator._moving[identifier]
                assert not conversation.moving and not coordinator._pending_restores and not coordinator._uncertain
                if order == "recheck":
                    from mcp.types import CallToolRequestParams

                    session.retention_deadline = None
                    session.result_delivered = True
                    manager._cancel_retention_timer(identifier)
                    params = CallToolRequestParams(name="stop", arguments={"session_id": identifier})
                    result = await coordinator.owned_call("parent", conversation.caller, params)
                    assert not result["result"].get("isError"), result
                    assert identifier not in manager.sessions
                if order == "exited":
                    assert broker.owners()[resource] == "G1"
                if order in {"restore", "exited"}:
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
    manager.save_session_state = AsyncMock()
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
    await saving
    manager.save_session_state.assert_awaited_once_with({session.session_id})
    with gemini.credit_slot():
        pass


async def _check_restoration(
    coordinator: ServiceCoordinator, conversation: Conversation, session: state.SessionState, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp.types import CallToolRequestParams

    identifier = session.session_id
    params = CallToolRequestParams(name="stop", arguments={"session_id": identifier})
    resolve = session_registry.resolve
    for instance, turn in [("G3", session.turn_seq), ("G1", session.turn_seq + 1)]:
        record = session_registry.SessionResolution(
            session_registry.Resolution.TERMINAL, server_instance=instance, recorded_turn_seq=turn
        )
        monkeypatch.setattr(session_registry, "resolve", Mock(return_value=record))
        await coordinator.tick()
        assert identifier not in coordinator._moving
        assert await coordinator.owned_call("parent", conversation.caller, params) == {"move_required": True}
        coordinator._move_backoff.clear()
        await coordinator.tick()
        with pytest.raises(PermissionError, match="所有世代"):
            await coordinator._moving[identifier]
        assert identifier in coordinator._uncertain and identifier in conversation.moving
    monkeypatch.setattr(session_registry, "resolve", resolve)
    monkeypatch.setattr(session_registry, "owner_server_instance", lambda: "G1")
    with runtime_environment.bind(conversation.caller):
        session_registry.publish(
            identifier,
            state=session_registry.PublicationState.RESULT_COMPLETED,
            turn_seq=session.turn_seq,
            cwd=session.cwd,
        )
        assert session_registry.resolve(identifier).server_instance == "G1"
    await coordinator.tick()
    coordinator._move_backoff.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "newer",
        "released",
        "foreign-release",
        "foreign-newer-release",
        "older-release",
        "foreign-running",
        "foreign-owner-exited",
        "same-turn",
        "current-owner",
        "unknown-owner",
        "missing",
        "unreadable",
        "resume-pending",
        "start-ambiguous",
        "auto-resume",
        "effort-resume",
        "executor",
        "held-reply",
        "live-child",
        "unconsumed",
        "unmarked-result",
        "wrong-marker",
        "bad-marker",
        "bad-slot",
        "registry-race",
        "replacement",
        "unknown-reservation",
        "unknown-abort-result",
        "contradictory-abort",
        "contradictory-owned",
        "nonbool-abort",
        "status-no-owner",
        "release-after-eof",
    ],
)
async def test_failed_move_forgets_only_an_idle_session_with_confirmed_lost_owner(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    import dataclasses

    from agent_toolkit._agents_server import retained_results, service_coordinator, shared_layout
    from agent_toolkit._common.process_identity import ProcessIdentity

    root = tmp_path / "state"
    directory = root / "services" / "agents-server"
    old = {"generation": "G1", "epoch": 1, "process": "1:owner", "server_instance": "G1"}
    new = {"generation": "G3", "epoch": 3, "process": "3:new", "server_instance": "G3"}
    managers = ServiceManagers(state_root=root)
    coordinator = ServiceCoordinator(old, directory, managers, Mock(), Mock())
    monkeypatch.setattr(coordinator.registry, "current", lambda: new)
    monkeypatch.setattr(coordinator, "_reclaim_from_older", AsyncMock(return_value=False))
    monkeypatch.setattr(service_coordinator, "restore_generation", AsyncMock())
    coordinator.bind_runtime(service_io.Runtime("G1", old, ResourceBroker("G1")))
    manager = AgentsServerManager(None)
    identifier = "retained-session"
    finalized = "2026-12-17T04:00:00+00:00"
    session = state.SessionState(
        identifier,
        str(tmp_path),
        engine="agy",
        status="completed",
        turn_end=turn_state.TurnEnd.COMPLETED,
        turn_seq=5,
        turn_id="turn-5",
        finalized_at=finalized,
    )
    manager.sessions[identifier] = session
    conversation = Conversation(manager, CallerContext({}, tmp_path), connections=set())
    managers.conversations["parent"] = conversation
    result = shared_layout.results_directory("parent", root) / f"{identifier}.json"
    end = (session.turn_seq, finalized)
    if scenario == "unconsumed":
        retained_results.publish_result(
            result, {"session_id": identifier, "turn_seq": 5, "finalized_at": finalized, "status": "completed"}
        )
    elif scenario == "unmarked-result":
        result.parent.mkdir(parents=True, exist_ok=True)
        result.write_text(
            '{"session_id":"retained-session","status":"completed","turn_seq":5,"finalized_at":"2026-12-17T04:00:00+00:00"}',
            encoding="utf-8",
        )
        assert retained_results.result_state(result, end, inspect_only=True) == "published"
        assert not retained_results._published(result, end).exists()
    elif scenario == "wrong-marker":
        retained_results.mark_published(result, (6, finalized))
    elif scenario == "bad-marker":
        retained_results.mark_published(result, end)
        retained_results._published(result, end).write_text("damaged", encoding="utf-8")
    else:
        retained_results.mark_published(result, end)
    if scenario == "bad-slot":
        slot = result.with_suffix(f".{retained_results._suffix(end)}.json")
        slot.write_text('{"status":"completed","turn_seq":6,"finalized_at":"2026-12-17T04:00:00+00:00"}', encoding="utf-8")
    if scenario == "auto-resume":
        monkeypatch.setattr(state.SessionState, "awaiting_auto_resume", property(lambda _: True))
    if scenario == "start-ambiguous":
        monkeypatch.setattr(state.SessionState, "turn_start_ambiguous", property(lambda _: True))
    if scenario == "effort-resume":
        monkeypatch.setattr(state.SessionState, "effort_resuming", property(lambda _: True))
    if scenario == "executor":
        session.executor_process = ProcessIdentity(222, 123.0)
        monkeypatch.setattr(ProcessIdentity, "exists", lambda _: True)
    if scenario == "held-reply":
        monkeypatch.setattr(manager, "has_held_replies", lambda _: True)
    if scenario == "live-child":
        session.live_child_session_ids.add("synthetic-child")
    owner = Mock(**{"exists.return_value": True})
    record = session_registry.SessionResolution(
        session_registry.Resolution.TERMINAL,
        server_instance="G3",
        recorded_turn_seq=6,
        owner_process=owner,
        owner_root_session_id="parent",
    )
    local_result = scenario in {"unconsumed", "unmarked-result", "wrong-marker", "bad-marker", "bad-slot"}
    if local_result or scenario in {
        "released",
        "foreign-release",
        "foreign-newer-release",
        "older-release",
        "release-after-eof",
    }:
        record = session_registry.SessionResolution(
            session_registry.Resolution.RELEASED,
            server_instance="G1" if local_result or scenario in {"released", "release-after-eof"} else "G3",
            recorded_turn_seq={"foreign-newer-release": 6, "older-release": 4}.get(scenario, 5),
            released_at=finalized,
            released_reason="retention_expired",
            owner_root_session_id="parent",
        )
    elif scenario == "foreign-running":
        record = dataclasses.replace(record, state=session_registry.Resolution.RUNNING, executor_processes=(owner,))
    elif scenario == "foreign-owner-exited":
        owner.exists.return_value = False
        record = dataclasses.replace(record, inferred_terminal=True)
    elif scenario in {"missing", "unreadable"}:
        record = session_registry.SessionResolution(session_registry.Resolution(scenario))
    elif scenario == "same-turn":
        record = dataclasses.replace(record, recorded_turn_seq=5)
    elif scenario == "current-owner":
        record = dataclasses.replace(record, server_instance="G1")
    elif scenario == "unknown-owner":
        record = dataclasses.replace(record, owner_process=None)
    elif scenario == "resume-pending":
        record = dataclasses.replace(record, resume_pending=True)
    reads = 0

    def resolve(_identifier: str, *, state_root: pathlib.Path) -> session_registry.SessionResolution:
        nonlocal reads
        assert state_root == root
        # pyfltr: allow-comment 移譲前に別世代への移譲が確定するとacceptを送らない。ここでは失敗後に所有が変わる順序を試す。
        if "accept" not in wire:
            return dataclasses.replace(record, server_instance="G1", recorded_turn_seq=5)
        reads += 1
        if scenario == "registry-race" and reads > 1:
            return dataclasses.replace(record, server_instance="G1")
        return record

    wire: list[str] = []

    async def rpc(_target: dict, method: str, _packet: dict) -> dict:
        wire.append(method)
        if method == "prepare_move":
            return {"prepared": True}
        if method == "accept":
            if scenario == "release-after-eof":
                raise EOFError("隔離した受入応答喪失")
            if scenario == "replacement":
                session.turn_seq = 6
                session.turn_id = "turn-6"
            raise RuntimeError("移譲先が引き取れなかった")
        if method == "move_status" and scenario == "unknown-reservation":
            raise EOFError("隔離した応答喪失")
        if method == "move_status":
            if scenario == "status-no-owner":
                return {"prepared": True}
            return {"owned": False, "prepared": True}
        if method == "abort_move":
            return {
                "unknown-abort-result": {},
                "contradictory-abort": {"owned": False, "prepared": True},
                "contradictory-owned": {"owned": True, "prepared": True},
                "nonbool-abort": {"owned": False, "prepared": 0},
            }.get(scenario, {"owned": False})
        assert method == "move_context"
        return {}

    monkeypatch.setattr(session_registry, "resolve", resolve)
    monkeypatch.setattr(service_rpc, "request", rpc)
    before = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    try:
        if scenario in {
            "newer",
            "same-turn",
            "released",
            "foreign-release",
            "foreign-newer-release",
            "foreign-running",
            "foreign-owner-exited",
            "release-after-eof",
        }:
            coordinator._schedule_move(identifier)
            assert await coordinator._moving[identifier] == {"moved": True}
            assert identifier not in manager.sessions
            assert identifier not in coordinator._pending_restores
            assert identifier not in coordinator._uncertain
            assert not conversation.moving
            assert await coordinator.tick() is False
            assert coordinator.can_retire()
            assert wire.count("accept") == 1
        elif scenario == "held-reply":
            assert not (await coordinator.move(identifier))["moved"]
            assert not wire
        else:
            with pytest.raises((RuntimeError, ActionableError)):
                await coordinator.move(identifier)
            assert manager.sessions[identifier] is session
            assert not coordinator.can_retire()
            if scenario in {
                "unknown-reservation",
                "unknown-abort-result",
                "contradictory-abort",
                "contradictory-owned",
                "nonbool-abort",
                "status-no-owner",
            }:
                assert coordinator._uncertain
                assert coordinator._pending_restores[identifier].reservation is not None
            if scenario == "replacement":
                assert session.turn_seq == 6 and session.turn_id == "turn-6"
        assert before == {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    finally:
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "condition", ["dead", "restored", "updating", "live", "unknown", "locked", "resume", "foreign", "new-turn", "changed"]
)
async def test_reservation_after_lost_accept_response(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    from agent_toolkit._agents_server.service_coordinator_test import _coordinator
    from agent_toolkit._common import agents_generation_index, service_alive

    coordinator, session, backend = _coordinator(tmp_path, monkeypatch, current=False)
    coordinator.target["server_instance"] = "G1"
    current = {"generation": "G4", "epoch": 4, "process": "4:40", "server_instance": "G4"}
    if condition == "restored":
        current = {**coordinator.target, "epoch": 3}
    if condition == "updating":
        coordinator._updates["pending"] = Mock()
    monkeypatch.setattr(coordinator.registry, "current", lambda: current)
    manager = coordinator.managers.conversations["parent"].manager
    manager._service_paused = set()
    identifier = session.session_id
    backend._clients.clear()
    backend._writer_session_ids = {}
    session.status = "completed"
    session.record_turn_completed()
    assert session.result_available
    old = {"generation": "G3", "process": "3:30", "server_instance": "G3"}
    source = service_move_source.MoveSource(None, backend, session, reservation=(old, "ticket"))
    coordinator._pending_restores[identifier] = source
    coordinator._uncertain[identifier] = "応答喪失"
    await coordinator.gate.pause_session(identifier)
    lookup = Mock(return_value={"live": True, "unknown": None}.get(condition, False))
    monkeypatch.setattr(agents_generation_index, "_generation_process_liveness", lookup)
    monkeypatch.setattr(service_alive, "held_in_namespace", lambda *_: condition == "locked")
    reads = 0

    def resolve(*_args: Any, **_kwargs: Any) -> session_registry.SessionResolution:
        nonlocal reads
        reads += 1
        changed = condition == "changed" and reads > 1
        return session_registry.SessionResolution(
            session_registry.Resolution.TERMINAL,
            server_instance="G3" if condition == "foreign" or changed else "G1",
            recorded_turn_seq=session.turn_seq + int(condition == "new-turn"),
            resume_pending=condition == "resume",
        )

    monkeypatch.setattr(session_registry, "resolve", resolve)
    request = AsyncMock(side_effect=ConnectionRefusedError())
    monkeypatch.setattr(service_rpc, "request", request)
    if condition not in {"dead", "restored"}:
        with pytest.raises((ConnectionRefusedError, PermissionError)):
            await coordinator._move(identifier, retry=True)
        assert identifier in coordinator._uncertain and identifier in coordinator._pending_restores
        assert identifier in coordinator.gate._paused
        assert not coordinator.can_retire()
    else:
        assert await coordinator._move(identifier, retry=True) == {"moved": False}
        assert not coordinator._pending_restores and not coordinator._uncertain
        assert identifier not in coordinator.gate._paused
        assert manager.sessions[identifier] is session and session.result_available
        if condition == "restored":
            async with coordinator.gate.admit(new_turn=False, session_id=identifier):
                assert manager.sessions[identifier] is session
            assert [call.args[1] for call in request.await_args_list] == ["move_status"]
            return
        request.side_effect = [{"prepared": True}, {"owned": True}]
        assert await coordinator._move(identifier, retry=False) == {"moved": True}
        assert [call.args[1] for call in request.await_args_list] == ["move_status", "prepare_move", "accept"]
        assert request.await_args_list[-1].args[0] == current
