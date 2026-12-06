from __future__ import annotations

import json
import pathlib

import pytest
from mcp.client.client import Client
from mcp.server import Server

from agent_toolkit._agents_server import logging_config, mcp_transport, tool_call_metrics
from agent_toolkit._testing import mcp_eval_client

# pylint: disable=protected-access

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_isolated_client_rates_follow_known_series(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    instance = logging_config.ServerInstance("eval-instance", logging_config.instance_path("eval-instance", tmp_path))
    monkeypatch.setattr(logging_config, "current_server_instance", lambda: instance)
    monkeypatch.setattr(tool_call_metrics, "_LOG", tool_call_metrics._Log())
    metrics = tmp_path / tool_call_metrics.FILE_NAME
    server = mcp_transport.AgentsServerMCP("agents_server", instructions="")

    @server.tool()
    def lookup(session_id: str) -> str:
        return "found"

    @server.tool()
    def page(limit: int = 10) -> int:
        return limit

    @server.tool()
    def guarded() -> None:
        raise PermissionError("denied")

    entrance = Server("agents_server", on_list_tools=server._list_registered_tools, on_call_tool=server._call_registered_tool)
    async with Client(entrance) as session:
        client = mcp_eval_client.EvalClient(session, metrics)
        await client.call("first-success", "lookup", {"session_id": "a"})
        await client.call("wrong-field", "lookup", {"sessionid": "a"})
        await client.call("wrong-field", "lookup", {"session_id": "a"})
        await client.call("unrecovered", "lookup", {})
        await client.call("ignored", "lookup", {"session_id": "a", "verbose": "token-secret"})
        await client.call(None, "lookup", {"session_id": "secret-value"})
        await client.call("wrong-type", "page", {"limit": {"nested": "secret-value"}})
        await client.call("wrong-type", "page", {"limit": 1})
        await client.call("denied", "guarded", {})
        await client.call("no-tool", "missing-tool", {"token": "secret-value"})

    rates = mcp_eval_client.rates(client.attempts)
    assert rates["lookup"] == {
        "series": 4,
        "first_success": 2,
        "first_input_error": 2,
        "first_input_error_kinds": {"missing_required": 2},
        "recovered": 1,
        "first_authorization_denied": 0,
        "unknown_series": 1,
        "first_success_rate": 0.5,
        "recovery_rate": 0.5,
    }
    assert rates["page"]["first_input_error_kinds"] == {"type_mismatch": 1}
    assert (rates["page"]["recovered"], rates["page"]["recovery_rate"]) == (1, 1.0)
    assert (rates["guarded"]["first_authorization_denied"], rates["guarded"]["first_success_rate"]) == (1, 0.0)
    assert rates["missing-tool"]["first_input_error_kinds"] == {"unknown_tool": 1}
    assert rates["missing-tool"]["recovery_rate"] == 0.0

    ends = [row for row in map(json.loads, metrics.read_text(encoding="utf-8").splitlines()) if row["phase"] == "end"]
    assert [row.get("ignored_fields", 0) for row in ends] == [0, 1, 0, 0, 1, 0, 0, 0, 0, 0]
    saved = metrics.read_text(encoding="utf-8") + json.dumps(rates, ensure_ascii=False)
    assert "secret" not in saved
    assert "sessionid" not in saved and "verbose" not in saved
