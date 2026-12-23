"""`_agents_server/manager_registry.py`の振る舞いを検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
import asyncio
import dataclasses
import datetime
import pathlib

import pytest

from agent_toolkit._agents_server import state
from agent_toolkit._common import session_registry
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import (
    _actionable_message,
    _complete,
    _manager_with_fake,
    strip_released_resume_info,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["wait", "kill"])
async def test_stopped_result_remains_available_after_retention_deadline(
    operation: str,
    tmp_path: pathlib.Path,
) -> None:
    """stop=trueで保持した結果は期限到来後も最初の観測へ本文を返す。"""
    async with _manager_with_fake("codex") as (manager, _):
        session = state.SessionState(f"stopped-{operation}", str(tmp_path), engine="codex")
        _complete(session, message="保持結果")
        manager.sessions[session.session_id] = session
        await manager.kill(session.session_id, timeout=0, stop=True)
        retained = manager.stopped_sessions[session.session_id]
        assert retained.retention_deadline == session.retention_deadline
        manager.stopped_sessions[session.session_id] = dataclasses.replace(
            retained,
            retention_deadline=asyncio.get_running_loop().time() - 1,
        )

        if operation == "wait":
            response = await manager_conversation.wait(manager)
            assert response["status"] == "completed"
            assert response["agent_message"] == "保持結果"
        else:
            response = await manager.kill(session.session_id, timeout=0)
            assert response["status"] == "completed"
            assert response["kill_requested"] is False
            assert response["agent_message"] == "保持結果"
        assert manager.stopped_sessions[session.session_id].result_delivered is True


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["send_message", "kill"])
async def test_unknown_session_is_distinct_from_expired_session(
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """未登録のUUIDを期限切れ識別子と区別し、記録が無いことと復旧手順を返す。

    登録簿のレコードは再起動では削除されないため、再起動を原因として案内しない。
    """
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
        assert "no agents_server on this host has a record" in message
        next_action = message.split(f"\n{NEXT_ACTION_PREFIX}", 1)[1]
        assert "`list`" in next_action
        assert "atk agents wait" in next_action


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["send_message", "kill", "stop"])
@pytest.mark.parametrize(("release", "reason_text"), [("expire", "retention expired"), ("stop", "stopped")])
async def test_session_released_by_another_server_is_reported_as_released(
    operation: str,
    release: str,
    reason_text: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    session_id = "7f0c2b8e-5d1a-4e3b-9c6f-2a8d4e1b7c90"
    async with _manager_with_fake("codex") as (owner, _):
        session = state.SessionState(session_id, str(tmp_path), engine="codex", publish_registry=True)
        _complete(session)
        owner.sessions[session_id] = session
        if release == "expire":
            owner._expire_session(session_id)
            await owner.close()
        else:
            await owner.stop(session_id)
        strip_released_resume_info(session_id)
        async with _manager_with_fake("codex") as (observer, _):
            with pytest.raises(ValueError) as exc_info:
                if operation == "send_message":
                    await observer.send_message(session_id, "続行")
                elif operation == "kill":
                    await observer.kill(session_id, timeout=0)
                else:
                    await observer.stop(session_id)
            message = _actionable_message(exc_info.value)
            assert "atk agents wait" in message.split(NEXT_ACTION_PREFIX, 1)[1]
            released_at = session_registry.resolve(session_id).released_at
            assert released_at is not None
            assert message.startswith(f"unknown session: {session_id}")
            released = datetime.datetime.fromisoformat(released_at)
            assert released.utcoffset() == datetime.timedelta(0)
            shown = released.astimezone().strftime("%Y-%m-%d %H:%M")
            assert f"released by the owning agents_server ({reason_text}, {shown})" in message
            assert "restarted" not in message
            assert "no agents_server on this host has a record" not in message
            await owner.close()
            await observer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["send_message", "kill", "stop"])
async def test_non_uuid_session_id_reports_identifier_scheme_mismatch(operation: str) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        with pytest.raises(ValueError) as exc_info:
            if operation == "send_message":
                await manager.send_message("agent-session", "続行")
            elif operation == "kill":
                await manager.kill("agent-session", timeout=0)
            else:
                await manager.stop("agent-session")
        message = _actionable_message(exc_info.value)
        assert message.startswith("session identifier scheme mismatch: agent-session")
        assert "unknown session" not in message
        assert "`list`" in message.split(NEXT_ACTION_PREFIX, 1)[1]


@pytest.mark.asyncio
async def test_identifier_resolution_precedes_scheme_classification(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, _):
        registered = state.SessionState("agent-session", str(tmp_path), engine="codex")
        _complete(registered, message="登録済み")
        manager.sessions[registered.session_id] = registered

        assert (await manager.kill(registered.session_id, timeout=0))["agent_message"] == "登録済み"

        manager.sessions.pop(registered.session_id)
        with pytest.raises(ValueError) as mismatch_exc:
            await manager.kill(registered.session_id, timeout=0)
        assert "identifier scheme mismatch" in str(mismatch_exc.value)
        assert "unknown session" not in str(mismatch_exc.value)
