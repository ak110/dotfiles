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
