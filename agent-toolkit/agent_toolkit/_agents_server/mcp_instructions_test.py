import pytest

from agent_toolkit._agents_server import mcp_tools
from agent_toolkit._common import delegated_session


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
