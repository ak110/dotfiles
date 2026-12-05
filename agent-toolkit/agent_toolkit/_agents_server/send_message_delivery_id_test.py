"""send_messageの配送IDが、同じIDの再送を配送せずに受理済みと答えることを検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._agents_server import mcp_tools
from agent_toolkit._testing.agents_server_support import _manager_with_fake, _observed_input_params, _recording_candidates

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_same_delivery_id_is_accepted_once(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        started = await mcp_tools.start(
            str(tmp_path), subagent_md_path="exec", extra_params=_observed_input_params("exec.subagent.md", tmp_path)
        )
        session_id = started["session_id"]
        permit = {"instruction": "統合許可", "supplement": "承認HEAD: " + "a" * 40, "delivery_id": "lane-01-u-9-1"}
        first = await mcp_tools.send_message(session_id, **permit)
        sent = backend.send_calls
        again = await mcp_tools.send_message(session_id, **permit)
        assert first["delivery"] != "reply_duplicate"
        assert again["delivery"] == "reply_duplicate" and "next_action" in again
        assert backend.send_calls == sent
        assert "配送ID: lane-01-u-9-1" in backend.prompts[-1]
        assert len(manager.sessions[session_id].followup_prompts) == 1
        other = await mcp_tools.send_message(session_id, **{**permit, "delivery_id": "lane-01-u-9-2"})
        assert other["delivery"] != "reply_duplicate"
        assert len(manager.sessions[session_id].followup_prompts) == 2
