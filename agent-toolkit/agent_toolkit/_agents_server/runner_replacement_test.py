"""まだ新しい会話が始まらない交代の、呼出元からの見え方。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import pathlib

import pytest

from agent_toolkit._agents_server import mcp_tools, progress_agents, session_handoff
from agent_toolkit._common import agents_db, session_registry
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Hold, Place, conversation, ended, until
from agent_toolkit._testing.runner_support import _hold as _hold
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_replacement_before_its_conversation_opens_is_shown_as_unfinished_and_not_requested_twice(
    caller: pathlib.Path,
    place: Place,
    hold: Hold,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """応答を失った側が状態を見るか頼み直しても、受け付けた交代を取り消さずに待てる。  pyfltr: allow-comment"""
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda _predecessor, **_options: "前任からの引き継ぎ")
    place.release.set()
    async with conversation(tmp_path, monkeypatch):
        started = await mcp_tools.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        agent_id = started["session_id"]
        await ended(agent_id)
        assert (await asyncio.to_thread(_wait, capsys))[0] == 0
        place.release.clear()
        hold.close()
        replacing = asyncio.create_task(mcp_tools.start(handoff_from=agent_id))
        await until(hold.entered.is_set)

        try:
            listed = (await mcp_tools.list_sessions())["sessions"]
            assert [(row["session_id"], row["status"]) for row in listed] == [(agent_id, "starting")]
            assert [(agent.active, agent.row["status"]) for agent in progress_agents.read()] == [(True, "starting")]
            assert session_registry.resolve(agent_id).phase is session_registry.Phase.RUNNING
            code, _out = await asyncio.to_thread(_wait, capsys)
            assert code != 10, "始まる前の交代を、待機の対象に数えていない"
            with pytest.raises(ActionableError, match="新しい会話が始まるのを待っています") as refused:
                await mcp_tools.start(handoff_from=agent_id)
            assert refused.value.next_action is not None and "`atk agents wait`" in refused.value.next_action
        finally:
            hold.opened.set()
        assert (await replacing)["session_id"] == agent_id
        with pytest.raises(ActionableError, match="新しい会話が動いています"):
            await mcp_tools.start(handoff_from=agent_id)
        place.release.set()
        await ended(agent_id)
        assert agents_db.rows()[0]["status"] == "completed"
        code, out = await asyncio.to_thread(_wait, capsys)
    assert code == 0 and "依頼2件" in out and len(place.prompts) == 2, out
