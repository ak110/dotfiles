import contextlib
import pathlib
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import service_rpc
from agent_toolkit._agents_server.service_coordinator_test import _coordinator
from agent_toolkit._common import delivery_class, runtime_environment
from agent_toolkit._common.runtime_environment import CallerContext


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting", [True, False])
async def test_failed_move_on_owner_reports_undelivered_input_and_next_action(
    waiting: bool,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coordinator, session, _backend = _coordinator(tmp_path, monkeypatch)
    manager = coordinator.managers.conversations["parent"].manager
    manager.sessions.clear()

    @contextlib.asynccontextmanager
    async def scope(_params: CallToolRequestParams, **_kwargs: Any):
        yield manager

    monkeypatch.setattr(coordinator.managers, "scope", scope)
    monkeypatch.setattr(coordinator, "_owner", AsyncMock(return_value={"generation": "G1", "epoch": 1, "process": "1:old"}))
    monkeypatch.setattr(coordinator, "_owns", AsyncMock(return_value=True))

    async def request(_target: dict, operation: str, _arguments: dict, **_kwargs: Any) -> dict:
        if operation == "owned_call":
            return {"move_required": True}
        if waiting:
            return {"moved": False}
        raise RuntimeError("OSError: 状態の保存先へ書けない")

    monkeypatch.setattr(service_rpc, "request", request)
    params = CallToolRequestParams(name="send_message", arguments={"session_id": session.session_id, "prompt": "続ける"})
    with runtime_environment.bind(CallerContext({}, tmp_path)):
        result = await coordinator.call_tool(None, params)
    assert result.is_error
    text = result.content[0].text
    assert "未配送" in text and "次の操作" in text
    if waiting:
        assert "移譲可能な終了境界" in text
        assert delivery_class.parse(text) == delivery_class.RESENDABLE
    else:
        assert "状態の保存先へ書けない" in text
        assert delivery_class.parse(text) != delivery_class.RESENDABLE
