import asyncio
import pathlib
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import (
    codex,
    retained_results,
    service_coordinator,
    service_io,
    service_move_pacing,
    service_rpc,
    shared_layout,
    state,
    turn_state,
)
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.service_context import Conversation, ServiceManagers
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_resources import ResourceBroker
from agent_toolkit._common import agents_generation_index, runtime_environment, session_registry
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.runtime_environment import CallerContext


@pytest.mark.asyncio
@pytest.mark.parametrize("registry", ["owned", "released"])
@pytest.mark.parametrize("released_by", ["before-move", "after-target-exit"])
async def test_move_settles_after_the_raw_resource_was_closed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, released_by: str, registry: str
) -> None:
    """生I/Oが閉じた後の会話は、移譲が`KeyError`で失敗し続けず、所有の記録に従って移すか手放す。  pyfltr: allow-comment"""
    clock = 0.0
    monkeypatch.setattr(service_move_pacing, "now", lambda: clock)
    old = {"generation": "G1", "epoch": 1, "process": "1:owner", "server_instance": "G1"}
    current: dict[str, Any] = {"generation": "G3", "epoch": 3, "process": "3:30", "server_instance": "G3"}
    managers = ServiceManagers(state_root=tmp_path)
    coordinator = ServiceCoordinator(old, tmp_path / "services" / "agents-server", managers, Mock(), Mock())
    monkeypatch.setattr(coordinator.registry, "current", lambda: current)
    monkeypatch.setattr(coordinator, "_reclaim_from_older", AsyncMock(return_value=False))
    monkeypatch.setattr(service_coordinator, "restore_generation", AsyncMock())
    monkeypatch.setattr(agents_generation_index, "observe_generation_process", lambda *_: False)
    broker = ResourceBroker("G1")
    runtime = coordinator.bind_runtime(service_io.Runtime("G1", old, broker))
    identifier, finalized = "session", "2026-12-18T04:00:00+00:00"
    session = state.SessionState(
        identifier,
        str(tmp_path),
        engine="codex",
        status="completed",
        turn_end=turn_state.TurnEnd.COMPLETED,
        turn_seq=2,
        finalized_at=finalized,
    )
    result = shared_layout.results_directory("parent", tmp_path) / f"{identifier}.json"
    retained_results.mark_published(result, (2, finalized))
    manager = AgentsServerManager(None)
    manager.sessions[identifier] = session
    caller = CallerContext({"AGENT_TOOLKIT_STORAGE_ROOT": str(tmp_path)}, tmp_path)
    conversation = managers.conversations["parent"] = Conversation(manager, caller, runtime)
    backend = manager._backends["codex"] = codex.AppServerManager(manager.sessions)
    resource = broker.register({"close": AsyncMock(), "shutdown": AsyncMock(return_value=[])})
    descriptor = {"identifier": resource, "sequence": 0, "origin": runtime.target, "pid": None, "environment": {}}
    with service_io.bind(runtime):
        await backend.adopt_session(session, descriptor, {})
    record = session_registry.SessionResolution(
        session_registry.Resolution.TERMINAL if registry == "owned" else session_registry.Resolution.RELEASED,
        server_instance="G1",
        recorded_turn_seq=2,
        released_at=None if registry == "owned" else "2026-12-18T15:00:00+00:00",
        released_reason=None if registry == "owned" else "stopped",
        owner_root_session_id="parent",
    )
    monkeypatch.setattr(session_registry, "resolve", Mock(return_value=record))
    packets: list[dict] = []

    async def request(target: dict, operation: str, arguments: dict) -> dict:
        if released_by == "after-target-exit" and target["process"] == "3:30" and operation != "prepare_move":
            raise ConnectionRefusedError
        if operation == "prepare_move":
            packets.append(arguments)
            return {"prepared": True}
        if operation == "accept":
            return {"owned": True}
        if operation == "move_status":
            return {"owned": False, "prepared": True}
        return {"owned": False}

    monkeypatch.setattr(service_rpc, "request", request)
    if released_by == "before-move":
        await broker.release(resource, "G1")
    failures: list[str] = []
    try:
        with runtime_environment.bind(caller):
            for step in range(4):
                clock = step * 100.0
                await coordinator.tick()
                if (task := coordinator._moving.get(identifier)) is not None:
                    try:
                        await task
                    except (ActionableError, OSError, KeyError) as error:
                        failures.append(type(error).__name__)
                if step == 0 and released_by == "after-target-exit":
                    # 移譲先の終了後、回収役が参照のない資源を閉じる。  pyfltr: allow-comment
                    assert broker.owners()[resource] == "G3"
                    await broker.reclaim(resource, "G3")
                    current = {"generation": "G4", "epoch": 4, "process": "4:40", "server_instance": "G4"}
                if identifier not in manager.sessions:
                    break
        assert identifier not in manager.sessions, failures
        assert len(failures) <= 1, failures
        assert not coordinator._uncertain and not coordinator._pending_restores and not conversation.moving
        # 所有を保つ会話は生I/Oなしで移し、登録から外れた会話は渡さず手放す。  pyfltr: allow-comment
        assert [packet["resource"] is None for packet in packets] == ([False, True] if registry == "owned" else [False])
    finally:
        await asyncio.gather(*coordinator._moving.values(), return_exceptions=True)


@pytest.mark.asyncio
async def test_missing_broker_registration_without_descriptor_recovers_without_key_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """detach前にbroker登録が消えて`descriptor is None`でも`KeyError`なく移譲できる。  pyfltr: allow-comment"""
    clock = 0.0
    monkeypatch.setattr(service_move_pacing, "now", lambda: clock)
    old = {"generation": "G1", "epoch": 1, "process": "1:owner", "server_instance": "G1"}
    current: dict[str, Any] = {"generation": "G3", "epoch": 3, "process": "3:30", "server_instance": "G3"}
    managers = ServiceManagers(state_root=tmp_path)
    coordinator = ServiceCoordinator(old, tmp_path / "services" / "agents-server", managers, Mock(), Mock())
    monkeypatch.setattr(coordinator.registry, "current", lambda: current)
    monkeypatch.setattr(coordinator, "_reclaim_from_older", AsyncMock(return_value=False))
    monkeypatch.setattr(service_coordinator, "restore_generation", AsyncMock())
    broker = ResourceBroker("G1")
    runtime = coordinator.bind_runtime(service_io.Runtime("G1", old, broker))
    identifier = "fc3d406a-0000-4000-8000-000000000001"
    session = state.SessionState(
        identifier,
        str(tmp_path),
        engine="codex",
        status="completed",
        turn_end=turn_state.TurnEnd.COMPLETED,
        turn_seq=1,
    )
    manager = AgentsServerManager(None)
    manager.sessions[identifier] = session
    caller = CallerContext({"AGENT_TOOLKIT_STORAGE_ROOT": str(tmp_path)}, tmp_path)
    managers.conversations["parent"] = Conversation(manager, caller, runtime)
    backend = manager._backends["codex"] = codex.AppServerManager(manager.sessions)
    resource = broker.register({"close": AsyncMock(), "shutdown": AsyncMock(return_value=[])})
    descriptor = {"identifier": resource, "sequence": 0, "origin": runtime.target, "pid": None, "environment": {}}
    with service_io.bind(runtime):
        await backend.adopt_session(session, descriptor, {})
    client: Any = backend._clients[identifier]
    original_detach = client.detach
    detach_calls = 0

    async def detach_closing_broker_first() -> dict[str, Any]:
        nonlocal detach_calls
        detach_calls += 1
        if detach_calls == 1:
            await broker.release(resource, "G1")
            raise RuntimeError("detach interrupted right as broker closed resource")
        return await original_detach()

    monkeypatch.setattr(client, "detach", detach_closing_broker_first)
    monkeypatch.setattr(
        service_rpc,
        "request",
        AsyncMock(side_effect=lambda _target, op, _args: {"prepared": True} if op == "prepare_move" else {"owned": True}),
    )
    try:
        with runtime_environment.bind(caller):
            await coordinator.tick()
            with pytest.raises(RuntimeError, match="detach interrupted"):
                await coordinator._moving[identifier]
            assert identifier not in coordinator._uncertain
            clock = 1.0
            await coordinator.tick()
            clock = 10.0
            await coordinator.tick()
            assert await coordinator._moving[identifier] == {"moved": True}
            assert identifier not in manager.sessions
    finally:
        await asyncio.gather(*coordinator._moving.values(), return_exceptions=True)


@pytest.mark.asyncio
async def test_vanished_destination_still_listed_as_current_cancels_reservation_and_stops_probing_dead_target(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`current`が消滅先を指したままでも生存・登録簿照合で予約を取り消し接続拒否の反復を止める。  pyfltr: allow-comment"""
    clock = 0.0
    monkeypatch.setattr(service_move_pacing, "now", lambda: clock)
    old = {"generation": "G1", "epoch": 1, "process": "1:owner", "server_instance": "G1"}
    dead_current: dict[str, Any] = {"generation": "G3", "epoch": 3, "process": "3:30", "server_instance": "G3"}
    current: dict[str, Any] = dead_current
    managers = ServiceManagers(state_root=tmp_path)
    coordinator = ServiceCoordinator(old, tmp_path / "services" / "agents-server", managers, Mock(), Mock())
    monkeypatch.setattr(coordinator.registry, "current", lambda: current)
    monkeypatch.setattr(coordinator, "_reclaim_from_older", AsyncMock(return_value=False))
    monkeypatch.setattr(service_coordinator, "restore_generation", AsyncMock())
    monkeypatch.setattr(
        agents_generation_index,
        "observe_generation_process",
        lambda _dir, proc: proc != "3:30",
    )
    broker = ResourceBroker("G1")
    runtime = coordinator.bind_runtime(service_io.Runtime("G1", old, broker))
    identifier = "b9d6d793-0000-4000-8000-000000000002"
    session = state.SessionState(
        identifier,
        str(tmp_path),
        engine="codex",
        status="completed",
        turn_end=turn_state.TurnEnd.COMPLETED,
        turn_seq=2,
        finalized_at="2026-12-21T12:50:00+00:00",
    )
    manager = AgentsServerManager(None)
    manager.sessions[identifier] = session
    caller = CallerContext({"AGENT_TOOLKIT_STORAGE_ROOT": str(tmp_path)}, tmp_path)
    managers.conversations["parent"] = Conversation(manager, caller, runtime)
    backend = manager._backends["codex"] = codex.AppServerManager(manager.sessions)
    resource = broker.register({"close": AsyncMock(), "shutdown": AsyncMock(return_value=[])})
    descriptor = {"identifier": resource, "sequence": 0, "origin": runtime.target, "pid": None, "environment": {}}
    with service_io.bind(runtime):
        await backend.adopt_session(session, descriptor, {})
    record = session_registry.SessionResolution(
        session_registry.Resolution.TERMINAL,
        server_instance="G1",
        recorded_turn_seq=2,
        owner_root_session_id="parent",
    )
    monkeypatch.setattr(session_registry, "resolve", Mock(return_value=record))
    rpc_calls: list[tuple[str, str]] = []

    async def request(target: dict, operation: str, _arguments: dict) -> dict:
        rpc_calls.append((target["generation"], operation))
        if target["process"] == "3:30":
            if len(rpc_calls) == 1 and operation == "prepare_move":
                return {"prepared": True}
            raise ConnectionRefusedError("vanished G3")
        if operation == "prepare_move":
            return {"prepared": True}
        return {"owned": True}

    monkeypatch.setattr(service_rpc, "request", request)
    try:
        with runtime_environment.bind(caller):
            await coordinator.tick()
            with pytest.raises(ActionableError):
                await coordinator._moving[identifier]
            assert identifier in coordinator._uncertain
            assert coordinator._pending_restores[identifier].reservation is not None

            # currentが死んだ3:30のままでも予約を取り消して所有をG1へ戻し再送を止める。  pyfltr: allow-comment
            clock = 1.0
            await coordinator.tick()
            clock = 10.0
            await coordinator.tick()
            assert await coordinator._moving[identifier] == {"moved": False}
            assert identifier not in coordinator._uncertain
            assert identifier not in coordinator._pending_restores
            assert broker.owners()[resource] == "G1"

            calls_after_cancel = list(rpc_calls)
            for next_clock in (20.0, 120.0, 1041.0, 3600.0):
                clock = next_clock
                await coordinator.tick()
                assert identifier not in coordinator._moving
            assert rpc_calls == calls_after_cancel

            # 新しい生存世代G4へ切り替われば正常に移譲が完了する。  pyfltr: allow-comment
            current = {"generation": "G4", "epoch": 4, "process": "4:40", "server_instance": "G4"}
            clock = 3610.0
            await coordinator.tick()
            assert await coordinator._moving[identifier] == {"moved": True}
            assert identifier not in manager.sessions
    finally:
        await asyncio.gather(*coordinator._moving.values(), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["rotated-confirmed", "rotated-uncertain", "transferred-same-turn"])
async def test_move_distinguishes_conversation_rotation_from_confirmed_ownership_transfer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    """後任起動済みの交代は所有を解放せず再試行を止め、移譲確定は旧側から手放す。  pyfltr: allow-comment"""
    clock = 0.0
    monkeypatch.setattr(service_move_pacing, "now", lambda: clock)
    old = {"generation": "G1", "epoch": 1, "process": "1:owner", "server_instance": "G1"}
    current: dict[str, Any] = {"generation": "G3", "epoch": 3, "process": "3:30", "server_instance": "G3"}
    managers = ServiceManagers(state_root=tmp_path)
    coordinator = ServiceCoordinator(old, tmp_path / "services" / "agents-server", managers, Mock(), Mock())
    monkeypatch.setattr(coordinator.registry, "current", lambda: current)
    monkeypatch.setattr(coordinator, "_reclaim_from_older", AsyncMock(return_value=False))
    monkeypatch.setattr(service_coordinator, "restore_generation", AsyncMock())
    monkeypatch.setattr(agents_generation_index, "observe_generation_process", lambda *_: True)
    broker = ResourceBroker("G1")
    runtime = coordinator.bind_runtime(service_io.Runtime("G1", old, broker))
    identifier = "11111111-1111-4111-8111-111111111111"
    successor = "22222222-2222-4222-8222-222222222222"
    session = state.SessionState(
        identifier,
        str(tmp_path),
        engine="codex",
        status="completed",
        turn_end=turn_state.TurnEnd.COMPLETED,
        turn_seq=3,
        finalized_at="2026-12-21T12:00:00+00:00",
    )
    manager = AgentsServerManager(None)
    manager.sessions[identifier] = session
    caller = CallerContext({"AGENT_TOOLKIT_STORAGE_ROOT": str(tmp_path)}, tmp_path)
    managers.conversations["parent"] = Conversation(manager, caller, runtime)
    manager._backends["codex"] = codex.AppServerManager(manager.sessions)

    if case == "transferred-same-turn":
        record = session_registry.SessionResolution(
            session_registry.Resolution.TERMINAL,
            server_instance="G3",
            recorded_turn_seq=3,
            owner_process=Mock(),
            owner_root_session_id="parent",
        )
        monkeypatch.setattr(session_registry, "resolve", Mock(return_value=record))
        monkeypatch.setattr(session_registry, "handoff_successor", lambda *_a, **_kw: None)
    else:
        record = session_registry.SessionResolution(
            session_registry.Resolution.TERMINAL,
            server_instance="G1",
            recorded_turn_seq=3,
            owner_process=Mock(),
            owner_root_session_id="parent",
        )
        monkeypatch.setattr(session_registry, "resolve", Mock(return_value=record))
        monkeypatch.setattr(session_registry, "handoff_successor", lambda *_a, **_kw: successor)

    move_requests = 0

    async def rpc_request(_target: dict, operation: str, _arguments: dict) -> dict:
        nonlocal move_requests
        if operation == "move_context":
            return {}
        move_requests += 1
        raise ConnectionRefusedError("unreachable G3")

    monkeypatch.setattr(service_rpc, "request", rpc_request)
    if case == "rotated-uncertain":
        from agent_toolkit._agents_server.service_move_source import MoveSource

        pending = MoveSource(None, manager._backends["codex"], session)
        pending.reservation = (current, "transfer" * 4)
        coordinator._pending_restores[identifier] = pending
        coordinator._uncertain[identifier] = "accept response lost"

    try:
        with runtime_environment.bind(caller):
            await coordinator.tick()
            task = coordinator._moving[identifier]
            if case == "rotated-uncertain":
                with pytest.raises(ConnectionRefusedError):
                    await task
                assert identifier in coordinator._uncertain
                assert identifier in coordinator._pending_restores
                assert identifier in manager.sessions
            elif case == "rotated-confirmed":
                assert await task == {"moved": False}
                assert move_requests == 0
                assert identifier in manager.sessions
                assert identifier not in coordinator._uncertain
            else:
                assert await task == {"moved": True}
                assert move_requests == 0
                assert identifier not in manager.sessions

            if case.startswith("rotated"):
                logs = [r.message for r in caplog.records if "会話の移譲の自動再試行を停止します" in r.message]
                assert len(logs) == 1
                assert f"reason=handoff_succeeded:{successor}" in logs[0]
                expected_owner = "ownership=uncertain(" if case == "rotated-uncertain" else "ownership=local_confirmed("
                assert expected_owner in logs[0]

            # 停止後は従来の15分再確認時刻（900秒）以降も再試行しない。  pyfltr: allow-comment
            prior_calls = move_requests
            for next_clock in (10.0, 900.0, 1041.0, 3600.0):
                clock = next_clock
                await coordinator.tick()
                assert identifier not in coordinator._moving
            assert move_requests == prior_calls
    finally:
        await asyncio.gather(*coordinator._moving.values(), return_exceptions=True)
