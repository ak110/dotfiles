from agent_toolkit._agents_server import mcp_tools
from agent_toolkit._common import delegated_session


def test_instructions_follow_the_connecting_conversation() -> None:
    delegated = mcp_tools.instructions_for({delegated_session.DELEGATED_SESSION_ENV: "1"})
    assert "atk agents wait" in delegated and "start(handoff_from=" not in delegated
    assert "start(handoff_from=" in mcp_tools.instructions_for({})
