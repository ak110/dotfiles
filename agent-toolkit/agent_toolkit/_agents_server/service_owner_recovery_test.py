# pylint: disable=protected-access

import pathlib
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import delegation_ownership as ownership
from agent_toolkit._agents_server import mcp_tools, service_owner_lookup, service_rpc
from agent_toolkit._agents_server.service_coordinator_test import _coordinator
from agent_toolkit._common import runtime_environment, session_registry
from agent_toolkit._common.next_action import ActionableError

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
    conversation.manager.stopped_sessions = {}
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


@pytest.mark.parametrize("boundary", ["after-delivery", "before-delivery-ended", "before-delivery-live"])
@pytest.mark.asyncio
async def test_recovery_only_falls_back_for_disconnected_ended_owner(tmp_path, monkeypatch, boundary):
    coordinator, _session, _backend = _coordinator(tmp_path, monkeypatch)
    coordinator.target["server_instance"] = "new"
    monkeypatch.setattr(coordinator.registry, "generations", lambda: {})
    monkeypatch.setattr(
        session_registry,
        "resolve",
        lambda *_args, **_kwargs: session_registry.SessionResolution(
            session_registry.Resolution.RUNNING, server_instance="old"
        ),
    )
    target = {"generation": "old", "process": "124:9", "endpoint": "old-address", "owner_endpoint": "alternate"}
    monkeypatch.setattr(service_owner_lookup, "lookup", lambda *_args: target)
    observed = []

    async def send(selected, operation, arguments, *, mark_unsent):
        assert selected["endpoint"] == "alternate" and operation == "recover_owner" and mark_unsent
        assert arguments["params"]["name"] == "send_message"
        observed.append("request")
        if boundary == "after-delivery":
            observed.append("delivered")
            raise EOFError("応答を破棄する対照")
        raise service_rpc.RequestNotSentError("接続前に失敗する対照")

    monkeypatch.setattr(service_rpc, "request", send)
    monkeypatch.setattr(service_owner_lookup, "process_ended", lambda _identity: boundary != "before-delivery-live")
    caller = runtime_environment.CallerContext({"CODEX_THREAD_ID": _PARENT}, tmp_path)
    params = CallToolRequestParams(name="send_message", arguments={"session_id": _SESSION, "prompt": "確認する"})
    if boundary == "before-delivery-ended":
        assert await coordinator._recover_unindexed_owner(caller, params, _SESSION, None) is None
    else:
        with pytest.raises(ActionableError, match="未確定" if boundary == "after-delivery" else "未配送"):
            await coordinator._recover_unindexed_owner(caller, params, _SESSION, None)
    assert observed == (["request", "delivered"] if boundary == "after-delivery" else ["request"])


@pytest.mark.parametrize("mode", ["successor", "owner-changes-during-resolution"])
@pytest.mark.asyncio
async def test_recovery_rechecks_authority_at_operation_boundary(tmp_path, monkeypatch, mode):
    coordinator, session, _backend = _coordinator(tmp_path, monkeypatch)
    coordinator.target["server_instance"] = "owner"
    conversation = coordinator.managers.conversations.pop("parent")
    coordinator.managers.conversations[_PARENT] = conversation
    conversation.manager.sessions = {_SESSION: session}
    conversation.manager.stopped_sessions = {}
    session.status = "completed"
    session.result_delivered = True
    monkeypatch.setattr(
        session_registry,
        "resolve",
        lambda *_args, **_kwargs: session_registry.SessionResolution(
            session_registry.Resolution.TERMINAL, server_instance="owner"
        ),
    )
    successor = ownership.Transfer(_SESSION, _OTHER, _PARENT, _PARENT, "root.json")
    history = iter([successor, successor] if mode == "successor" else [None, successor])
    monkeypatch.setattr(ownership, "lookup", lambda *_args: next(history))
    operation = AsyncMock(return_value=CallToolResult(content=[]))
    monkeypatch.setattr(mcp_tools.mcp, "_call_registered_tool", operation)
    caller = runtime_environment.CallerContext({"CODEX_THREAD_ID": _OTHER if mode == "successor" else _PARENT}, tmp_path)
    params = CallToolRequestParams(name="stop", arguments={"session_id": _SESSION})
    value = await coordinator.recover_owner(_PARENT, caller, params)
    if mode == "successor":
        operation.assert_awaited_once_with(None, params)
        assert not value["result"].get("isError")
    else:
        operation.assert_not_awaited()
        assert value.get("move_required")
