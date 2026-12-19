import pathlib
from typing import Any

import pytest

from agent_toolkit._agents_server import service_rpc, service_state, service_transport, state
from agent_toolkit._agents_server.service_context import Conversation
from agent_toolkit._agents_server.service_coordinator_test import _coordinator
from agent_toolkit._common.runtime_environment import CallerContext


@pytest.mark.parametrize("field", ["stopped", "expired"])
@pytest.mark.asyncio
async def test_abandoned_claude_moves_before_resume_context(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    from agent_toolkit._agents_server import manager as server_manager
    from agent_toolkit._agents_server.claude import ClaudeServerManager
    from agent_toolkit._testing.agents_server_support import _install_backend

    old, _, _ = _coordinator(tmp_path, monkeypatch, current=False)
    old.projections._codec = service_state._StateCodec()
    monkeypatch.setattr(service_transport, "process_alive", lambda _process: True)
    manager = server_manager.AgentsServerManager(None)
    old.managers.conversations["parent"] = Conversation(manager, CallerContext({}, tmp_path))
    _install_backend(manager, "claude", ClaudeServerManager(manager.sessions))
    session = state.SessionState("idle", str(tmp_path), engine="claude", turn_seq=2, publish_registry=False)
    session.status = "running"
    session.updated_at = "2026-01-01T00:00:00+00:00"
    manager.sessions["idle"] = session
    prior = state.SessionResumeState("prior", str(tmp_path), None, None, "claude", status="completed", result_delivered=True)
    getattr(manager, field + "_sessions")["prior"] = prior
    sent: list[str] = []

    async def request(_target: dict, operation: str, arguments: dict, **_kwargs: Any) -> dict:
        sent.append(operation)
        if operation == "move_context":
            assert old.projections._codec.decode(arguments[field]) == {"prior": prior}
        elif operation == "accept":
            moved = service_state.restore(arguments["session"])
            assert moved.status == "interrupted"
            assert not moved.result_delivered
        return {"prepared": True, "owned": True}

    monkeypatch.setattr(service_rpc, "request", request)
    for held, key in (
        (session.live_child_session_ids, "child"),
        (manager._auto_resume_in_flight, "idle"),
        (manager._outgoing_moves, "idle"),
    ):
        held.add(key)
        assert not await old.tick()
        assert not old.can_retire()
        assert session.status == "running"
        assert not old._moving
        held.clear()
    assert not await old.tick()
    assert not old.can_retire()
    assert await old._moving["idle"] == {"moved": True}
    assert not old.can_retire()
    assert not await old.tick()
    assert sent == ["prepare_move", "accept", "move_context"]
    assert old.can_retire()
