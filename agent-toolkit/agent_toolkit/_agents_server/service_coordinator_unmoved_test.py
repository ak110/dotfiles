# pylint: disable=protected-access

import asyncio
import pathlib
import subprocess
import sys
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import service_io, state, turn_state
from agent_toolkit._agents_server.service_claude_io import SdkResource
from agent_toolkit._agents_server.service_context import Conversation, ServiceManagers
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_resources import ResourceBroker
from agent_toolkit._common.runtime_environment import CallerContext


def _child() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])


def _setup(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, ...]:
    target: dict[str, Any] = {"generation": "G1", "epoch": 1, "process": "1:owner"}
    managers = ServiceManagers()
    session = state.SessionState("session", str(tmp_path), engine="claude", turn_end=turn_state.TurnEnd.COMPLETED)
    backend = Mock(_clients={}, _sdk_clients={}, _archive_tasks={}, release_session=AsyncMock(), adopt_session=AsyncMock())
    manager: Any = Mock(
        sessions={session.session_id: session},
        _pending_resumes={},
        _active_sends={},
        _backends={"claude": backend},
        save_control_state=AsyncMock(),
    )
    conversation = Conversation(manager, CallerContext({}, tmp_path))
    managers.conversations["parent"] = conversation
    coordinator = ServiceCoordinator(target, tmp_path, managers, Mock(), Mock())
    monkeypatch.setattr(coordinator.registry, "current", lambda: target)
    runtime = coordinator.bind_runtime(service_io.Runtime("G1", target, ResourceBroker("G1")))
    conversation.runtime = runtime
    child = _child()

    async def close() -> None:
        child.terminate()
        await asyncio.to_thread(child.wait, 10)

    identifier = runtime.broker.register({"close": close})
    client = SdkResource(service_io.Resource(runtime, identifier, {"generation": "G1", "process": target["process"]}))
    return coordinator, session, manager, client, child


async def _tick_and_observe(coordinator: ServiceCoordinator, child: subprocess.Popen) -> bool:
    async with asyncio.timeout(10):
        await coordinator.tick()
    return child.poll() is None


@pytest.fixture(name="cleanup")
def _cleanup():
    children: list[subprocess.Popen] = []
    yield children
    for child in children:
        if child.poll() is None:
            child.kill()
            child.wait(10)


@pytest.mark.asyncio
async def test_paused_client_released_before_move_is_closed_in_origin_generation(tmp_path, monkeypatch, cleanup) -> None:
    """準備で印を付け、移さずに保持期限で会話が離れた資源のCLIを元の世代の巡回で止める。  pyfltr: allow-comment"""
    coordinator, session, manager, client, child = _setup(tmp_path, monkeypatch)
    cleanup.append(child)
    coordinator._updates["token"] = Mock()
    coordinator.boundary(session, client)
    coordinator._updates.clear()
    assert client.transferred
    manager.sessions.pop(session.session_id)

    assert not await _tick_and_observe(coordinator, child)
    assert session.session_id not in coordinator._ended
    assert session.session_id not in coordinator._ended_sdk_clients
    assert client.resource.identifier not in coordinator._runtime.broker._resources


@pytest.mark.asyncio
async def test_resource_owned_by_next_generation_is_not_closed(tmp_path, monkeypatch, cleanup) -> None:
    """所有が次の世代へ移った資源は移した先が使うため、会話が離れても元の世代は閉じない。  pyfltr: allow-comment"""
    coordinator, session, manager, client, child = _setup(tmp_path, monkeypatch)
    cleanup.append(child)
    coordinator._updates["token"] = Mock()
    coordinator.boundary(session, client)
    coordinator._updates.clear()
    assert await client.resource.operation("transfer", expected_owner="G1", new_owner="G2")
    manager.sessions.pop(session.session_id)

    assert await _tick_and_observe(coordinator, child)
    assert session.session_id not in coordinator._ended_sdk_clients


@pytest.mark.asyncio
@pytest.mark.parametrize("situation", ["retained", "moving", "not_paused"])
async def test_client_still_in_use_is_not_closed(tmp_path, monkeypatch, cleanup, situation) -> None:
    """会話が残る（実行中のturnを含む）、移送中、印の無い資源は巡回で閉じない。  pyfltr: allow-comment"""
    coordinator, session, manager, client, child = _setup(tmp_path, monkeypatch)
    cleanup.append(child)
    if situation == "not_paused":
        coordinator.boundary(session, client)
    else:
        coordinator._updates["token"] = Mock()
        coordinator.boundary(session, client)
        coordinator._updates.clear()
    blocker = asyncio.Event()
    if situation != "retained":
        manager.sessions.pop(session.session_id)
    if situation == "moving":
        coordinator._moving[session.session_id] = asyncio.create_task(blocker.wait())
    try:
        assert await _tick_and_observe(coordinator, child)
        if situation == "moving":
            assert coordinator._ended_sdk_clients[session.session_id] is client
    finally:
        blocker.set()
        await asyncio.gather(*coordinator._moving.values())
