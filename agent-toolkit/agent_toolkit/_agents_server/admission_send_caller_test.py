# 依頼元の切断は、管理サービスの受付が設定するCALLER_GONEの事象で模す。  pyfltr: allow-comment
# pylint: disable=protected-access
from __future__ import annotations

import asyncio
import pathlib
from typing import Any

import pytest

from agent_toolkit._agents_server import admission
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._common import delivery_class, state_paths
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import agents_server_support


async def _send_as_caller(
    manager: server_manager.AgentsServerManager, gone: asyncio.Event, session_id: str, delivery_id: str
) -> dict[str, Any]:
    admission.CALLER_GONE.set(gone)
    return await manager.send_message(session_id, "続行", timeout=30, delivery_id=delivery_id)


async def _leave_before_admission(
    manager: server_manager.AgentsServerManager, state_root: pathlib.Path, session_id: str, delivery_id: str
) -> None:
    holder = await admission.acquire("other", state_root=state_root)
    gone = asyncio.Event()
    acquire = admission.acquire

    def disconnect(_delay: float) -> None:
        assert not gone.is_set(), "依頼元の切断後も起動枠を待ち続けた"
        assert admission.observe(state_root).waiting == 1
        gone.set()

    async def register(*args: Any, **kwargs: Any) -> admission.Admission:
        return await acquire(*args, **kwargs, sleep=disconnect)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(admission, "acquire", register)
            with pytest.raises(ActionableError, match="message was not delivered") as raised:
                sending = asyncio.create_task(_send_as_caller(manager, gone, session_id, delivery_id))
                await asyncio.wait_for(sending, timeout=30)
            assert gone.is_set(), "追送が待ち行列に入る前に終了した"
            assert delivery_class.classify(raised.value) == delivery_class.RESENDABLE
    finally:
        holder.release()


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_send_message_dropped_when_caller_leaves_before_admission(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_root)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY", "1")
    monkeypatch.setattr(admission, "POLL_SECONDS", 0.02)
    async with agents_server_support._manager_with_fake("claude") as (manager, backend):
        session = server_manager.SessionState("stopped-send", str(tmp_path), engine="claude")
        agents_server_support._complete(session)
        manager.sessions[session.session_id] = session
        await _leave_before_admission(manager, state_root, session.session_id, "d-1")
        await asyncio.sleep(0.1)
        assert backend.send_calls == 0
        receipt = manager._deliveries().receipt(session.session_id, "d-1")
        assert receipt is not None and receipt["mark"] == "not_delivered"
        assert receipt["stage"] == "before_admission" and receipt["reason"] and receipt["next_action"]

        resent = await manager.send_message(session.session_id, "続行", delivery_id="d-1")
        again = await manager.send_message(session.session_id, "続行", delivery_id="d-1")
    assert resent["delivery"] == "reply_started"
    assert again["delivery"] == "reply_duplicate"
    assert backend.send_calls == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_send_message_admitted_before_caller_leaves_is_delivered(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_root)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY", "1")
    async with agents_server_support._manager_with_fake("claude") as (manager, backend):
        session = server_manager.SessionState("admitted-send", str(tmp_path), engine="claude")
        agents_server_support._complete(session)
        manager.sessions[session.session_id] = session
        gone = asyncio.Event()
        deliver = backend.send_message

        async def leave_after_admission(current: server_manager.SessionState, prompt: str) -> dict[str, Any]:
            gone.set()
            return await deliver(current, prompt)

        monkeypatch.setattr(backend, "send_message", leave_after_admission)
        response = await _send_as_caller(manager, gone, session.session_id, "d-2")
        assert response["delivery"] == "reply_started"
        assert backend.send_calls == 1
        assert manager._deliveries().known(session.session_id, "d-2") == "accepted"


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_send_message_to_released_session_dropped_when_caller_leaves_before_admission(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_root)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY", "1")
    monkeypatch.setattr(admission, "POLL_SECONDS", 0.02)
    async with agents_server_support._manager_with_fake("claude") as (manager, backend):
        session = server_manager.SessionState("released-send", str(tmp_path), engine="claude")
        agents_server_support._complete(session)
        manager.expired_sessions[session.session_id] = server_manager.SessionResumeState.from_session(session)
        resumed = 0
        resume = backend.resume

        async def count_resume(*args: Any, **kwargs: Any) -> server_manager.SessionState:
            nonlocal resumed
            resumed += 1
            return await resume(*args, **kwargs)

        monkeypatch.setattr(backend, "resume", count_resume)
        await _leave_before_admission(manager, state_root, session.session_id, "d-3")
        await asyncio.sleep(0.1)
        assert resumed == 0
        assert session.session_id in manager.expired_sessions
        receipt = manager._deliveries().receipt(session.session_id, "d-3")
        assert receipt is not None and receipt["mark"] == "not_delivered" and receipt["stage"] == "before_admission"
