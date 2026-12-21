"""仮の予約を持つオーケストレーターの起動と、起動記録を使う後任の状態共有。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
from typing import Any

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import (
    claude,
    launch_admission,
    manager,
    mcp_tools,
    record_paths,
    service_projection,
    shared_roots,
)
from agent_toolkit._agents_server.payg_turns_test import _budget
from agent_toolkit._agents_server.payg_turns_test import _spending_fixture as _spending_fixture
from agent_toolkit._atk import claude_connection, config_resolution, payg_launch
from agent_toolkit._atk.loop import supervisor
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps
from agent_toolkit._common import payg_spending
from agent_toolkit._testing.agents_server_support import _complete, install_backend
from agent_toolkit._testing.agents_server_support_claude import BlockingContinuationClaudeClient, SystemMessage
from agent_toolkit._testing.status_file_checkpoints import StartedBackend


async def _start(**arguments: Any) -> str:
    response = await mcp_tools.mcp._call_registered_tool(None, CallToolRequestParams(name="start", arguments=arguments))
    assert isinstance(response, CallToolResult)
    assert not response.is_error, response.content
    assert response.structured_content is not None
    identifier = response.structured_content["session_id"]
    assert isinstance(identifier, str)
    return identifier


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("handoff", [False, True], ids=["supervisor", "handoff"])
async def test_payg_orchestrator_start_shares_running_turn(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, spending: payg_spending.Spending, handoff: bool
) -> None:
    """初回はスーパーバイザーの起動引数、交代は明示的な引き継ぎを受けるstartを使う。  pyfltr: allow-comment

    スーパーバイザー自身の交代は新規起動であり、handoff_fromとpayg_only_enginesは同時には渡せない。
    どちらも起動が返った時点で、仮計上を別の会話状態として復元できなければならない。
    """
    _budget(monkeypatch, 10.0)
    monkeypatch.setattr(record_paths, "find_session_record", lambda _id: record_paths.SessionRecord("claude", ()))
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_ORCHESTRATE_MODEL", "claude:test/medium")
    monkeypatch.setattr(payg_launch, "available", lambda engine, _role: engine == "claude")
    monkeypatch.setattr(config_resolution, "allocation_kinds", lambda _engine: ("payg",))
    monkeypatch.setattr(config_resolution, "prefer_metered", lambda *_: False)
    monkeypatch.setattr(launch_admission, "check_claude_quota", lambda _role, **_kwargs: None)
    ops = FakeOps(tmp_path)
    controller = supervisor.Supervisor(tmp_path / "supervisor", ops)
    controller.state.rejected_engines = {"claude": NOW + 3600}
    assert controller.step(NOW, "gen-1") == "continue"
    arguments = dict(ops.arguments[-1])
    assert arguments["payg_only_engines"] == ["claude"]
    assert "claude" not in arguments.get("excluded_engines", [])
    pathlib.Path(arguments["cwd"]).mkdir(exist_ok=True)
    client = BlockingContinuationClaudeClient()
    client.streams = [[SystemMessage("orchestrator-next")]]
    modes: list[str] = []

    def connections(role: str, **kwargs: Any) -> claude_connection.Candidates:
        mode = kwargs.get("payg_mode") or config_resolution.PAYG_MODE.get()
        modes.append(mode)
        choices = (claude_connection.Connection("payg"),) if mode == "only" else ()
        return claude_connection.Candidates(choices, role=role)

    monkeypatch.setattr(claude_connection, "candidates", connections)
    hub = service_projection.ProjectionHub("source", tmp_path / "state/services/agents-server")
    identity = shared_roots.StatusFileIdentity("parent", "root.json", None)
    # 集約タイマーでの保存を遅らせ、開始処理で共有し忘れた場合を検出する。  pyfltr: allow-comment
    writer = service_projection.ServiceStatusWriter({}, identity, hub, aggregate_seconds=3600)
    try:
        async with manager.AgentsServerManager(writer) as server:
            monkeypatch.setattr(mcp_tools, "_MANAGER", server)
            backend = claude.ClaudeServerManager(server.sessions, client_factory=lambda _: client)
            await server.activate_async()
            if handoff:
                install_backend(server, "claude", StartedBackend(server.sessions, "claude", "reply_started"))
                record = tmp_path / "handoff.md"
                record.write_text("残りの確認", encoding="utf-8")
                arguments.pop("payg_only_engines")
                arguments["prompt"] += f"\n引き継ぎ記録先: {record}"
                predecessor = await _start(**arguments)
                _complete(server.sessions[predecessor])
                install_backend(server, "claude", backend)
                identifier = await _start(handoff_from=predecessor, handoff_record_only=True)
                assert predecessor != identifier
                assert f"前任session: {predecessor}" in client.queries[0]
                assert f"引き継ぎ記録: {record}" in client.queries[0]
            else:
                install_backend(server, "claude", backend)
                identifier = await _start(**arguments)
                assert modes == ["only"]
            assert identifier == "orchestrator-next"
            session = server.sessions[identifier]
            shared = hub.writers["parent", "root.json"].sessions[identifier]
            assert session is not shared
            assert shared.claude_connection == "payg"
            assert shared.model_type == "orchestrate"
            assert shared.status == session.status == "running"
            assert session.payg_turn is not None
            assert shared.payg_turn == session.payg_turn
            assert shared.payg_turn is not session.payg_turn
            assert spending.reserved_usd("claude", "") == 10.0
    finally:
        await hub.close()
