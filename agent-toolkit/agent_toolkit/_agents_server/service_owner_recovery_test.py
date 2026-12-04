# pylint: disable=protected-access

import pathlib
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import delegation_ownership as ownership
from agent_toolkit._agents_server import mcp_tools
from agent_toolkit._agents_server.service_coordinator_test import _coordinator
from agent_toolkit._common import runtime_environment, session_registry

_PARENT = "609066e3-b28d-4020-bb9a-836fa2e71dbb"
_OTHER = "5bdb3844-7c55-4ed6-876e-270fdc8f1bec"
_SESSION = "4bfe0c48-f9cb-483b-8cf5-8ab18b3950e2"


@pytest.mark.parametrize(
    ("status", "consumed", "requester", "recorded_owner", "permitted"),
    [
        ("completed", True, _PARENT, "owner", True),
        ("running", False, _PARENT, "owner", False),
        ("completed", False, _PARENT, "owner", False),
        ("completed", True, _OTHER, "owner", False),
        ("completed", True, _PARENT, "moved", False),
    ],
    ids=["collected", "running", "not-collected", "foreign-parent", "moved-owner"],
)
@pytest.mark.asyncio
async def test_recovery_stop_requires_current_owner_and_collected_terminal_result(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    consumed: bool,
    requester: str,
    recorded_owner: str,
    permitted: bool,
) -> None:
    coordinator, session, _backend = _coordinator(tmp_path, monkeypatch)
    coordinator.target["server_instance"] = "owner"
    conversation = coordinator.managers.conversations.pop("parent")
    coordinator.managers.conversations[_PARENT] = conversation
    conversation.manager.sessions = {_SESSION: session}
    session.status = status
    session.result_delivered = False
    conversation.manager._status_writer.result_state_async = AsyncMock(return_value="consumed" if consumed else "published")
    resolution = session_registry.SessionResolution(session_registry.Resolution.TERMINAL, server_instance=recorded_owner)
    monkeypatch.setattr(session_registry, "resolve", lambda *_args, **_kwargs: resolution)
    monkeypatch.setattr(ownership, "lookup", lambda *_args: None)
    operation = AsyncMock(return_value=CallToolResult(content=[]))
    monkeypatch.setattr(mcp_tools.mcp, "_call_registered_tool", operation)
    caller = runtime_environment.CallerContext({"CODEX_THREAD_ID": requester}, tmp_path)
    params = CallToolRequestParams(name="stop", arguments={"session_id": _SESSION})

    value = await coordinator.recover_owner(_PARENT, caller, params)

    if permitted:
        operation.assert_awaited_once_with(None, params)
        assert not value["result"].get("isError")
    else:
        operation.assert_not_awaited()
        assert value.get("move_required") or value["result"]["isError"]
