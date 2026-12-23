"""ツールの関数を、runnerを通さずに試験のプロセスの担当の管理へつなぐ。  pyfltr: allow-comment

製品では担当ごとのプロセスが担当の管理を持つため、模擬エンジンの担当をツールから操作する試験だけが使う。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from agent_toolkit._agents_server import direct_context, mcp_tools, responses, result_projection, runner_client, session_listing
from agent_toolkit._agents_server.manager_types import Started


class ManagerConversation:
    def __init__(self, manager: Any) -> None:
        self.manager = manager

    async def adopt(self, session_id: str) -> None:
        del session_id

    async def start(self, mode: str, prompt: str, cwd: str, *, model_type: str | None, **options: Any) -> Started:
        if (accepted := runner_client.ON_ACCEPTED.get(None)) is not None:
            accepted()
        return await self.manager.start(model_type, prompt, cwd, launch_kind=mode, **options)

    async def forward(self, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        given = {key: value for key, value in arguments.items() if value is not None}
        if tool == "start":
            names = {"handoff_record_only": "record_only", "prompt": "instruction"}
            options = {names.get(key, key): value for key, value in given.items() if key != "handoff_from"}
            response = await self.manager.start_handoff(given["handoff_from"], **{"model_type": None, **options})
            return {
                **responses.public_start_response(response),
                "cwd": response["cwd"],
                "model_type": response["model_type"],
            }
        assert tool == "send_message"
        given.pop("previous_result_body", None)
        session_id, prompt, timeout = given.pop("session_id"), given.pop("prompt", None), given.pop("timeout")
        response = await self.manager.send_message(session_id, prompt, timeout, **given)
        public = responses.public_send_message_response(response)
        if previous := response.get("previous_result"):
            # 製品のrunnerは、前のturnの結果を応答に載せず、結果として残す。  # pyfltr: allow-comment
            public["previous_result"] = result_projection.public_result(previous)
        return public

    async def kill(self, session_id: str, timeout: float, *, stop: bool, force: bool) -> dict[str, Any]:
        result = await self.manager.kill(session_id, timeout, stop, **({"force": True} if force else {}))
        if result_projection.is_finalized_wait_statement(result) or (
            not stop and result_projection.has_unobserved_children(result)
        ):
            return result_projection.with_result_next_action(result, result.get("label"))
        return result

    async def release(self, session_id: str) -> dict[str, Any]:
        return dict(await self.manager.stop(session_id))

    async def listing(self, include_terminated: bool) -> dict[str, Any]:
        response = await self.manager.list_sessions(include_terminated=include_terminated)
        session_listing.add_activity_summary(response, session_listing.activity_summary(response["sessions"]))
        return response

    async def show(self, session_id: str, delivery_id: str | None, *, verbose: bool = False) -> dict[str, Any]:
        await self.manager.take_over_orphaned_session(session_id)
        given = {} if delivery_id is None else {"delivery_id": delivery_id}
        return await self.manager.show_session(session_id, verbose=verbose, **given)


def use(monkeypatch: pytest.MonkeyPatch, manager: Any) -> None:
    """この後のツールの呼び出しを、渡した担当の管理へつなぐ。  pyfltr: allow-comment"""
    monkeypatch.setattr(mcp_tools, "_manager", lambda: mcp_tools._SELECTED_MANAGER.get() or manager)
    monkeypatch.setattr(direct_context, "current", lambda: direct_context.CURRENT.get(None) or ManagerConversation(manager))
