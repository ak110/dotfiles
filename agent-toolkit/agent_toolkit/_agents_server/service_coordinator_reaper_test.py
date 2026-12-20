# 受付先でない世代が、どの世代も参照しない資源を閉じて退役できることを検証する。  pyfltr: allow-comment

import pathlib
import types
from typing import Any

import pytest

from agent_toolkit._agents_server import service_coordinator, service_resource_reaper
from agent_toolkit._agents_server.service_coordinator_test import _coordinator


def _register(coordinator: Any, closed: list[str]) -> str:
    async def close() -> None:
        closed.append("cli")

    return coordinator._runtime.broker.register({"close": close})


@pytest.mark.asyncio
async def test_resource_held_reports_clients_packets_and_unsettled_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator, session, backend = _coordinator(tmp_path, monkeypatch)
    coordinator.start_requests.tasks = {}
    backend._unassigned_clients = {}
    assert not coordinator.resource_held("resource-1")
    backend._sdk_clients = {session.session_id: types.SimpleNamespace(resource=types.SimpleNamespace(identifier="resource-1"))}
    assert coordinator.resource_held("resource-1")
    backend._sdk_clients = {}
    coordinator._ended_sdk_clients["ended"] = types.SimpleNamespace(resource=types.SimpleNamespace(identifier="resource-1"))
    assert coordinator.resource_held("resource-1")
    coordinator._ended_sdk_clients.clear()
    coordinator._incoming["moving"] = {"resource": {"identifier": "resource-1"}}
    assert coordinator.resource_held("resource-1")
    coordinator._incoming.clear()
    coordinator._pending_adoptions["adopting"] = {"resource": {"identifier": "resource-1"}}
    assert coordinator.resource_held("resource-1")
    coordinator._pending_adoptions.clear()
    coordinator._uncertain["unknown"] = "応答を失った"
    assert coordinator.resource_held("resource-1")


@pytest.mark.parametrize("current", [False, True])
@pytest.mark.asyncio
async def test_superseded_generation_closes_unreferenced_resource_and_can_retire(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, current: bool
) -> None:
    """子のCLIを持たない旧世代が「移管か回収を待つ資源」を保持して残らない。  pyfltr: allow-comment

    2026-12-08、euryaleで旧世代3つが約10時間残った。
    """
    coordinator, _session, backend = _coordinator(tmp_path, monkeypatch, current=current)
    backend._unassigned_clients = {}
    del coordinator.managers.conversations["parent"]
    coordinator.start_requests.tasks = {}
    closed: list[str] = []
    _register(coordinator, closed)
    moments = iter([0.0, service_resource_reaper.SWEEP_SECONDS])

    async def restore_generation(_registry: Any) -> None:
        return None

    monkeypatch.setattr(service_coordinator, "restore_generation", restore_generation)
    monkeypatch.setattr(coordinator.registry, "generations", dict)
    monkeypatch.setattr(coordinator.gate, "observe_current", _noop)
    monkeypatch.setattr(
        service_coordinator.asyncio, "get_running_loop", lambda: types.SimpleNamespace(time=lambda: next(moments))
    )
    for _ in range(2):
        await coordinator.tick()
    if current:
        assert closed == []
        assert any("移管か回収を待つ資源" in item for item in coordinator._handover_holdings())
    else:
        assert closed == ["cli"]
        assert not any("移管か回収を待つ資源" in item for item in coordinator._handover_holdings())


async def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


@pytest.mark.parametrize("engine", ["claude", "agy", "codex"])
@pytest.mark.asyncio
async def test_running_turn_survives_move_and_sweeps(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    from agent_toolkit._agents_server import turn_state

    coordinator, session, backend = _coordinator(tmp_path, monkeypatch, current=False)
    manager = coordinator.managers.conversations["parent"].manager
    manager._backends = {engine: backend}
    session.engine = engine
    session.status = "running"
    session.turn_end = turn_state.TurnEnd.IN_PROGRESS
    coordinator.start_requests.tasks = {}
    backend._clients = {}
    backend._unassigned_clients = {}
    broker = coordinator._runtime.broker
    closed: list[str] = []
    # pyfltr: allow-comment agyのCLIはSDKやApp Serverの資源を登録せず、実行中のtaskが旧世代に残る。
    identifier = None if engine == "agy" else _register(coordinator, closed)
    if identifier is not None:
        client = types.SimpleNamespace(resource=types.SimpleNamespace(identifier=identifier))
        clients = backend._sdk_clients if engine == "claude" else backend._clients
        clients[session.session_id] = client
    reaper = service_resource_reaper.ResourceReaper(broker, broker.owner_identity, dict, coordinator.resource_held)
    for now in (0, service_resource_reaper.SWEEP_SECONDS):
        assert await coordinator.move(session.session_id) == {"moved": False}
        assert await reaper.sweep(now) == []
    assert manager.sessions[session.session_id] is session
    assert session.status == "running" and not session.turn_completed and not closed
    if identifier is not None:
        await broker.emit(identifier, {"continued": True})
        assert await broker.events(identifier, broker.owner_identity, 0) == [{"sequence": 1, "payload": {"continued": True}}]
        await broker.acknowledge(identifier, broker.owner_identity, 1)
        await broker.release(identifier, broker.owner_identity)
