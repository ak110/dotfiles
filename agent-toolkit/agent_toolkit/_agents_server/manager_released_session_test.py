"""資源を放した担当と、知らない識別子の扱いを検証する。  pyfltr: allow-comment"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。  # pyfltr: allow-comment
import asyncio
import dataclasses
import pathlib

import pytest

from agent_toolkit._agents_server import state
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import (
    _actionable_message,
    _complete,
    _manager_with_fake,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_stopped_result_remains_available_after_retention_deadline(
    tmp_path: pathlib.Path,
) -> None:
    """資源を放した後も保持した結果は期限到来後も最初の観測へ本文を返す。  pyfltr: allow-comment"""
    async with _manager_with_fake("codex") as (manager, _):
        session = state.SessionState("stopped", str(tmp_path), engine="codex")
        _complete(session, message="保持結果")
        manager.sessions[session.session_id] = session
        await manager_conversation.release(manager, session.session_id)
        retained = manager.expired_sessions[session.session_id]
        assert retained.retention_deadline == session.retention_deadline
        manager.expired_sessions[session.session_id] = dataclasses.replace(
            retained,
            retention_deadline=asyncio.get_running_loop().time() - 1,
        )

        response = await manager_conversation.wait(manager)
        assert response["status"] == "completed"
        assert response["agent_message"] == "保持結果"
        assert manager.expired_sessions[session.session_id].result_delivered is True


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["send_message", "kill"])
async def test_unknown_session_is_distinct_from_expired_session(
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """知らない識別子を期限切れと区別し、復旧手順を返す。  pyfltr: allow-comment"""
    async with _manager_with_fake("codex") as (manager, _):
        session_id = "3468feae-b2bf-4d67-ac55-3c40207e8b5b"
        with pytest.raises(ValueError) as exc_info:
            if operation == "send_message":
                await manager.send_message(session_id, "続行")
            else:
                await manager.kill(session_id, timeout=0)
        message = _actionable_message(exc_info.value)
        assert message.startswith(f"unknown session: {session_id}")
        assert "restarted" not in message
        next_action = message.split(f"\n{NEXT_ACTION_PREFIX}", 1)[1]
        assert "`list`" in next_action
        assert "atk agents wait" in next_action
