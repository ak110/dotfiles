import json
import pathlib

import pytest

from agent_toolkit._agents_server import mcp_tools, tool_descriptions
from agent_toolkit._atk.loop_state import orchestrator_identity, state_file
from agent_toolkit._common import agents_db, delegated_session


def test_instructions_follow_the_connecting_conversation() -> None:
    delegated = mcp_tools.instructions_for({delegated_session.DELEGATED_SESSION_ENV: "1"})
    assert "atk agents wait" in delegated and "start(handoff_from=" not in delegated
    assert "start(handoff_from=" in mcp_tools.instructions_for({})


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [delegated_session.DELEGATED_SESSION_ENV, delegated_session.OWNER_SESSION_ENV])
async def test_delegated_conversation_is_not_offered_tools_it_cannot_call(marker: str) -> None:
    everything = {tool.name for tool in (await mcp_tools.list_tools_for({})).tools}
    offered = {tool.name for tool in (await mcp_tools.list_tools_for({marker: "1"})).tools}
    assert everything == {tool.name for tool in await mcp_tools.mcp.list_tools()}
    assert everything - offered == {
        "send_to_user",
        "send_to_user_preflight",
        "compact_conversation",
        "apply_runtime_changes",
    }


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


def test_tool_descriptions_leave_how_to_receive_results_to_the_instructions() -> None:
    for text in (tool_descriptions.START_DESCRIPTION, tool_descriptions.SEND_MESSAGE_DESCRIPTION):
        assert "atk agents wait" not in text and "このサーバーの説明に従う" in text
    assert "`atk agents wait`で受け取る" in mcp_tools.instructions_for({})
