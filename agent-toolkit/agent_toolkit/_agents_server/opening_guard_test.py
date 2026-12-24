from __future__ import annotations

import asyncio
import pathlib
from typing import Any

import pytest

from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import opening_guard
from agent_toolkit._common import delivery_class, state_paths
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import agents_server_support


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("released", [False, True])
async def test_send_stopped_before_the_conversation_opens_is_undelivered_and_can_be_sent_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, released: bool
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    stopped = asyncio.Event()
    stopped.set()
    async with agents_server_support._manager_with_fake("claude") as (manager, backend):
        session = server_manager.SessionState("stopped-send", str(tmp_path), engine="claude")
        agents_server_support._complete(session)
        if released:
            manager.expired_sessions[session.session_id] = server_manager.SessionResumeState.from_session(session)
        else:
            manager.sessions[session.session_id] = session
        resumed: list[str] = []
        resume = backend.resume

        async def count_resume(session_id: str, *args: Any, **options: Any) -> server_manager.SessionState:
            resumed.append(session_id)
            return await resume(session_id, *args, **options)

        monkeypatch.setattr(backend, "resume", count_resume)
        with opening_guard.STOPPED.set(stopped), pytest.raises(ActionableError, match="message was not delivered") as raised:
            await manager.send_message(session.session_id, "続行", delivery_id="d-1")
        assert delivery_class.classify(raised.value) == delivery_class.RESENDABLE
        assert backend.send_calls == 0 and not resumed
        assert (session.session_id in manager.expired_sessions) is released
        receipt = manager._deliveries().receipt(session.session_id, "d-1")
        assert receipt is not None and receipt["mark"] == "not_delivered"
        assert receipt["stage"] == "before_opening" and receipt["reason"] and receipt["next_action"]

        resent = await manager.send_message(session.session_id, "続行", delivery_id="d-1")
        assert resent["delivery"] == "reply_started" and backend.send_calls + len(resumed) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_send_that_opened_the_conversation_before_the_stop_is_delivered(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    stopped = asyncio.Event()
    async with agents_server_support._manager_with_fake("claude") as (manager, backend):
        session = server_manager.SessionState("opened-send", str(tmp_path), engine="claude")
        agents_server_support._complete(session)
        manager.sessions[session.session_id] = session
        deliver = backend.send_message

        async def stop_after_opening(current: server_manager.SessionState, prompt: str) -> dict[str, Any]:
            stopped.set()
            return await deliver(current, prompt)

        monkeypatch.setattr(backend, "send_message", stop_after_opening)
        with opening_guard.STOPPED.set(stopped):
            response = await manager.send_message(session.session_id, "続行", delivery_id="d-2")
        assert response["delivery"] == "reply_started" and backend.send_calls == 1
        assert manager._deliveries().known(session.session_id, "d-2") == "accepted"
