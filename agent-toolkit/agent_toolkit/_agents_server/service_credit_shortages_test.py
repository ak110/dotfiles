from __future__ import annotations

import os
import pathlib
from typing import Any

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import api_credits, mcp_tools, service_state, service_transport
from agent_toolkit._agents_server import claude as claude_backend
from agent_toolkit._agents_server.service_context import ServiceManagers
from agent_toolkit._agents_server.service_publication_test import _coordinator
from agent_toolkit._agents_server.service_session_move import _caller_payload
from agent_toolkit._atk import config
from agent_toolkit._common import runtime_environment, session_registry
from agent_toolkit._testing.agents_server_support import (
    AssistantMessage,
    FakeClaudeClient,
    ResultMessage,
    SystemMessage,
    _wait_until_terminal,
    install_backend,
)
from agent_toolkit._testing.config_support import permit_credits


@pytest.fixture(autouse=True)
def _credits_permitted(monkeypatch: pytest.MonkeyPatch) -> None:
    permit_credits(monkeypatch)


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("movement", ["none", "reclaimed", "new-context", "existing-context", "one-session"])
async def test_credit_shortage_reorders_public_starts_of_the_same_parent(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, movement: str
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CREDITS_ENV", "ANTHROPIC_API_KEY=test-only-key\n")
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [("claude", "sonnet", "high")])
    parent = "shortage-parent"
    target = {
        "generation": "current",
        "server_instance": "isolated",
        "process": service_transport.process_identity(os.getpid()),
    }
    old = _coordinator(tmp_path / "services" / "agents-server", target)
    new = _coordinator(old.directory, target)
    for coordinator in (old, new):
        monkeypatch.setattr(coordinator, "_current", lambda: target)
        coordinator.projections._codec = service_state._StateCodec()  # pylint: disable=protected-access
    observations: list[tuple[bool, str | None]] = []
    create_conversation = ServiceManagers._create_conversation  # pylint: disable=protected-access

    def client_factory(options: Any) -> FakeClaudeClient:
        observations.append((bool(options.env.get("ANTHROPIC_API_KEY")), options.resume))
        identifier = options.resume or f"credit-session-{len(observations)}"
        if len(observations) == 1:
            return FakeClaudeClient([[SystemMessage(identifier), ResultMessage("Credit balance is too low", is_error=True)]])
        return FakeClaudeClient(
            [[SystemMessage(identifier), AssistantMessage("進捗"), ResultMessage("状態: completed\n結果: 作業完了")]]
        )

    async def create(managers: ServiceManagers, *args: Any, **kwargs: Any):
        conversation = await create_conversation(managers, *args, **kwargs)
        backend = claude_backend.ClaudeServerManager(conversation.manager.sessions, client_factory=client_factory)
        await conversation.stack.enter_async_context(backend)
        install_backend(conversation.manager, "claude", backend)
        return conversation

    monkeypatch.setattr(ServiceManagers, "_create_conversation", create)

    async def call(service, owner: str, name: str, **arguments: Any) -> CallToolResult:
        monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", service.managers)
        caller = runtime_environment.CallerContext({**os.environ, "CODEX_THREAD_ID": owner}, tmp_path)
        with runtime_environment.bind(caller):
            response = await service.call_tool(None, CallToolRequestParams(name=name, arguments=arguments))
        assert isinstance(response, CallToolResult)
        assert not response.is_error, response.content
        return response

    async with old.managers, new.managers:
        options = {"mode": "explore", "prompt": "調査する", "cwd": str(tmp_path)}
        initial = await call(old, parent, "start", **options)
        assert initial.structured_content is not None
        origin = old.managers.conversations[parent]
        with runtime_environment.bind(origin.caller):
            assert (await _wait_until_terminal(origin.manager))["status"] == "completed"
            assert api_credits.shortage_active("claude")
        assert observations == [(True, None), (False, initial.structured_content["session_id"])]
        active = old
        if movement == "reclaimed":
            await old.managers.close_conversation(parent)
            assert parent not in old.managers.conversations
        elif movement != "none":
            if movement in {"existing-context", "one-session"}:
                await call(new, parent, "list")
            migrated = {"parent": parent, "caller": _caller_payload(origin.caller)}
            if movement == "one-session":
                original = origin.manager.sessions[initial.structured_content["session_id"]]
                packet = {
                    **migrated,
                    "source": {"generation": "previous", "server_instance": "old"},
                    "resource": None,
                    "transfer_id": "a" * 32,
                    "session": await service_state.snapshot(original),
                }
                monkeypatch.setattr(session_registry, "transfer_owner", lambda *_a, **_kw: True)
                assert new.prepare_move(packet)["prepared"]
                assert (await new.accept(packet))["owned"]
            else:
                await new.accept_context(
                    {
                        **migrated,
                        "source": "previous",
                        "expired": {"kind": "dict", "items": {}},
                        "stopped": {"kind": "dict", "items": {}},
                    }
                )
            active = new
        await call(active, parent, "start", **options)
        assert observations[2] == (False, None)
        await call(active, "other-parent", "start", **options)
        assert observations[3] == (True, None)
