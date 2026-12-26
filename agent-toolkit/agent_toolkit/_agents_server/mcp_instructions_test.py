import json
import os
import pathlib
import subprocess
import sys

import pytest
from mcp.types import ClientCapabilities, Implementation, InitializeRequestParams

from agent_toolkit._agents_server import mcp_tools
from agent_toolkit._atk.loop_state import state_file
from agent_toolkit._common import delegated_session, process_identity, storage_locations

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_delegated_conversation_is_not_offered_tools_it_cannot_call() -> None:
    codex = _client("codex-mcp-client")
    everything = {tool.name for tool in (await mcp_tools.list_tools_for(codex, delegated=False)).tools}
    offered = {tool.name for tool in (await mcp_tools.list_tools_for(codex, delegated=True)).tools}
    assert everything == {tool.name for tool in await mcp_tools.mcp.list_tools()}
    assert everything - offered == {
        "send_to_user",
        "compact_conversation",
        "apply_runtime_changes",
        "atk_agents",
    }


@pytest.mark.asyncio
async def test_only_codex_is_offered_the_command_outside_the_sandbox() -> None:
    async def offered(client: InitializeRequestParams | None) -> set[str]:
        return {tool.name for tool in (await mcp_tools.list_tools_for(client, delegated=False)).tools}

    others = [await offered(None), await offered(_client("claude-code"))]
    assert await offered(_client("codex-mcp-client")) - others[0] == {"atk_agents"}
    assert others[0] == others[1]


def _client(name: str) -> InitializeRequestParams:
    return InitializeRequestParams(
        protocol_version="2025-06-18", capabilities=ClientCapabilities(), client_info=Implementation(name=name, version="1")
    )


_ORCHESTRATOR, _LANE = "orchestrator", "lane"


def _opened(storage: pathlib.Path, session_id: str | None) -> str:
    """会話を開いたホストに届く説明。保存した応答の使い回しも含めるため、中継と実装の両方を実物で動かす。
    pyfltr: allow-comment(判断の理由)
    """
    code = (
        "import pathlib, sys; from agent_toolkit._agents_server import mcp_door; "
        "sys.exit(mcp_door.run([sys.executable, '-m', 'agent_toolkit._agents_server.mcp_worker'], pathlib.Path(sys.argv[1])))"
    )
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("AGENT_TOOLKIT_", "CLAUDE_CODE_", "CODEX_", "ANTIGRAVITY_"))
    }
    environment |= {storage_locations.STORAGE_ROOT_ENV: str(storage), "PYTHONPATH": str(_PLUGIN_ROOT)}
    if session_id is not None:
        environment |= {delegated_session.DELEGATED_SESSION_ENV: "1", "CLAUDE_CODE_SESSION_ID": session_id}
    params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "claude-code", "version": "1"}}
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}
    with subprocess.Popen(
        [sys.executable, "-c", code, str(_PLUGIN_ROOT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=environment
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(json.dumps(request).encode() + b"\n")
        process.stdin.flush()
        return json.loads(process.stdout.readline())["result"]["instructions"]


@pytest.mark.real_host
@pytest.mark.timeout(180)
@pytest.mark.parametrize("order", [(_ORCHESTRATOR, _LANE, None), (None, _LANE, _ORCHESTRATOR)])
def test_each_conversation_reads_its_own_way_to_receive_results(tmp_path: pathlib.Path, order: tuple[str | None, ...]) -> None:
    directory = tmp_path / "state" / "agent-toolkit" / "process-loop" / "supervisor"
    directory.mkdir(parents=True)
    (directory / state_file.NAME).write_text(
        json.dumps({"supervisor_id": "supervisor", "orchestrator": _ORCHESTRATOR}), encoding="utf-8"
    )
    supervisor = process_identity.ProcessIdentity.of(os.getpid())
    assert supervisor is not None
    (directory / state_file.HEARTBEAT).write_text(json.dumps({"process": supervisor.payload()}), encoding="utf-8")
    delivered = {session_id: _opened(tmp_path, session_id) for session_id in order}
    assert "オーケストレーターだけは" in delivered[_ORCHESTRATOR] and "待たずにターンを終える" in delivered[_ORCHESTRATOR]
    assert "`atk agents wait`で受け取ってからターンを終える" in delivered[_LANE]
    assert "--handoff-from" in delivered[None] and "オーケストレーター" not in delivered[None]
    assert "--handoff-from" not in delivered[_LANE] + delivered[_ORCHESTRATOR]
