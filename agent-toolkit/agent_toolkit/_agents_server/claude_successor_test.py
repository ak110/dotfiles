from __future__ import annotations

import pathlib
from types import SimpleNamespace

import pytest

from agent_toolkit._agents_server import claude, runner_manager, state_publication
from agent_toolkit._atk import config
from agent_toolkit._common import agents_db
from agent_toolkit._testing.agents_server_support import FakeBackend, install_backend
from agent_toolkit._testing.agents_server_support_claude import OpenStreamClaudeClient, ResultMessage, SystemMessage
from agent_toolkit._testing.runner_support import add_child

pytestmark = pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")


@pytest.mark.parametrize(
    ("message", "status"),
    [("API Error: 429", 429), ("API Error: 404 not_found_error: model: claude-unknown", 404)],
)
@pytest.mark.asyncio
async def test_a_refused_successor_with_children_moves_to_the_next_candidate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, message: str, status: int
) -> None:
    add_child("a2-parent", None, status="running", label="親")
    add_child("a2-child", "a2-parent", status="running", label="調査")
    candidates = [("claude", "first", "high"), ("codex", "second", "medium")]
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda _model_type, **_options: candidates)
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_options: SimpleNamespace())
    refusal = ResultMessage(message, is_error=True, api_error_status=status)
    client = OpenStreamClaudeClient([[SystemMessage("refused"), refusal]])
    working: list[bool] = []
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, "a2-parent")
        assert agent is not None
        async with runner_manager.RunnerManager(agent, connection) as manager:

            def track(identifier: str) -> None:
                manager.track_children(manager.sessions[identifier])
                working.append("a2-child" in manager.sessions[identifier].children.working)

            def listener() -> None:
                pass

            backend = claude.ClaudeServerManager(manager.sessions, manager._condition, client_factory=lambda _options: client)
            successor = FakeBackend(manager.sessions, "codex")
            install_backend(manager, "claude", backend)
            install_backend(manager, "codex", successor)
            state_publication.add_touch_listener(listener, sessions=manager.sessions, on_session=track)
            try:
                response = await manager.start("plan", "残りの工程", str(tmp_path))
            finally:
                state_publication.remove_touch_listener(listener)
    assert working and working[0], "断られる前に、子を数えていない"
    assert (response["engine"], successor.prompts != []) == ("codex", True), "断られた後任を起動したと返した"
