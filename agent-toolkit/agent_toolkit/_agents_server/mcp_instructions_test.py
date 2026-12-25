import json
import pathlib

import pytest
from mcp.types import ClientCapabilities, Implementation, InitializeRequestParams

from agent_toolkit._agents_server import mcp_tools
from agent_toolkit._atk.loop_state import orchestrator_identity, state_file
from agent_toolkit._common import agents_db, delegated_session


def test_instructions_follow_the_connecting_conversation() -> None:
    delegated = mcp_tools.instructions_for({delegated_session.DELEGATED_SESSION_ENV: "1"})
    assert "atk agents wait" in delegated and "--handoff-from" not in delegated
    assert "--handoff-from" in mcp_tools.instructions_for({})


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [delegated_session.DELEGATED_SESSION_ENV, delegated_session.OWNER_SESSION_ENV])
async def test_delegated_conversation_is_not_offered_tools_it_cannot_call(marker: str) -> None:
    codex = _client("codex-mcp-client")
    everything = {tool.name for tool in (await mcp_tools.list_tools_for({}, codex)).tools}
    offered = {tool.name for tool in (await mcp_tools.list_tools_for({marker: "1"}, codex)).tools}
    assert everything == {tool.name for tool in await mcp_tools.mcp.list_tools()}
    assert everything - offered == {
        "send_to_user",
        "send_to_user_preflight",
        "compact_conversation",
        "apply_runtime_changes",
        "atk_agents",
    }


@pytest.mark.asyncio
async def test_only_codex_is_offered_the_command_outside_the_sandbox() -> None:
    async def offered(client: InitializeRequestParams | None) -> set[str]:
        return {tool.name for tool in (await mcp_tools.list_tools_for({}, client)).tools}

    others = [await offered(None), await offered(_client("claude-code"))]
    assert await offered(_client("codex-mcp-client")) - others[0] == {"atk_agents"}
    assert others[0] == others[1]


def _client(name: str) -> InitializeRequestParams:
    return InitializeRequestParams(
        protocol_version="2025-06-18", capabilities=ClientCapabilities(), client_info=Implementation(name=name, version="1")
    )


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize(
    ("caller", "running", "waits"),
    [("orchestrator", True, False), ("orchestrator", False, True), ("lane", True, True)],
)
def test_only_the_orchestrator_of_a_running_supervisor_is_not_told_to_wait(
    monkeypatch: pytest.MonkeyPatch, caller: str, running: bool, waits: bool
) -> None:
    directory: pathlib.Path = orchestrator_identity.supervisor_directory()
    directory.mkdir(parents=True)
    (directory / state_file.NAME).write_text(
        json.dumps({"supervisor_id": "supervisor", "orchestrator": "orchestrator"}), encoding="utf-8"
    )
    monkeypatch.setattr(state_file, "is_running", lambda _directory: running)
    environment = {delegated_session.DELEGATED_SESSION_ENV: "1", "CLAUDE_CODE_SESSION_ID": caller}
    text = mcp_tools.instructions_for(environment)
    assert ("`wait`で終了を受け取るか" in text) is waits
    assert ("スーパーバイザーが本文つきの伝言で届ける" in text) is not waits
    assert agents_db.AGENT_ENV not in environment
