from __future__ import annotations

import asyncio
import pathlib
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import admission, antigravity, mcp_tools
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.session_errors import ActionableTimeoutError
from agent_toolkit._common import state_paths
from agent_toolkit._testing import agents_server_support, manager_conversation


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_public_start_waits_for_free_slot_and_reports_wait(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_FAST_MODEL", "claude:test/medium")
    monkeypatch.setattr(admission, "POLL_SECONDS", 0.05)
    busy = {"working": 1}
    original = admission.observe

    def observe(state_root: pathlib.Path | None = None, *, now: float | None = None) -> admission.Observation:
        observed = original(state_root, now=now)

        return admission.Observation(observed.working + busy["working"], observed.admitted, observed.waiting)

    monkeypatch.setattr(admission, "observe", observe)
    async with server_manager.AgentsServerManager(None) as current:
        backend = agents_server_support.FakeBackend(current.sessions, "claude")
        agents_server_support.install_backend(current, "claude", backend)
        manager_conversation.use(monkeypatch, current)
        launch = asyncio.create_task(mcp_tools.start(mode="explore", cwd=str(tmp_path), prompt="依頼"))
        deadline = asyncio.get_running_loop().time() + 10
        while original(tmp_path / "state").waiting != 1:
            assert asyncio.get_running_loop().time() < deadline, "起動待ちとして登録されない"
            await asyncio.sleep(0.02)
        assert not launch.done() and not backend.start_calls
        busy["working"] = 0
        response = await asyncio.wait_for(launch, timeout=10)
    assert len(backend.start_calls) == 1
    assert response["admission_wait_seconds"] >= admission.POLL_SECONDS
    assert response["admission_limit"].startswith("agents_concurrency=1")


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_send_message_timeout_waiting_for_slot_reports_not_delivered(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_root)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY", "1")
    async with agents_server_support._manager_with_fake("claude") as (manager, backend):
        session = server_manager.SessionState("completed-send", str(tmp_path), engine="claude")
        agents_server_support._complete(session)
        manager.sessions[session.session_id] = session
        ticket = await admission.acquire("other", state_root=state_root)
        try:
            with pytest.raises(
                ActionableTimeoutError, match="send_message timed out: completed-send; message was not delivered"
            ) as raised:
                await manager.send_message(session.session_id, "続行", timeout=0.5)
            assert "`send_message`を再送できる" in raised.value.next_action
            assert not backend.prompts
            assert admission.observe(state_root).waiting == 0
        finally:
            ticket.release()

        response = await manager.send_message(session.session_id, "続行")
        assert response["delivery"] == "reply_started"
        assert backend.send_calls == 1


def test_resume_wait_is_recorded_in_last_action() -> None:
    from agent_toolkit._agents_server import manager_resume
    from agent_toolkit._agents_server.state import SessionState

    session = SessionState.__new__(SessionState)
    session.last_action = ""
    manager_resume.note_admission_wait(session, admission.Admission(None, 3.2, admission.Limit(1, "agents_concurrency=1")))
    assert "3.2秒" in session.last_action and "agents_concurrency=1" in session.last_action
    manager_resume.note_admission_wait(session, admission.Admission(None, 0.0, admission.Limit(1, "x")))
    assert "3.2秒" in session.last_action


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_orchestrator_send_and_start_do_not_wait_for_full_slots(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """枠が埋まり先行の待ちがあっても、オーケストレーターへの追送と起動は待たず、通常の起動は待つ。pyfltr: allow-comment"""
    state_root = tmp_path / "state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_root)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_ORCHESTRATE_MODEL", "claude:test/medium")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "claude:test/medium")
    monkeypatch.setattr(admission, "POLL_SECONDS", 0.05)
    async with agents_server_support._manager_with_fake("claude") as (manager, backend):
        session = server_manager.SessionState("orchestrator", str(tmp_path), engine="claude", model_type="orchestrate")
        agents_server_support._complete(session)
        manager.sessions[session.session_id] = session
        held = await admission.acquire("other", state_root=state_root)
        queued = asyncio.create_task(admission.acquire("queued", state_root=state_root))
        try:
            deadline = asyncio.get_running_loop().time() + 10
            while admission.observe(state_root).waiting != 1:
                assert asyncio.get_running_loop().time() < deadline, "先行の待ちが登録されない"
                await asyncio.sleep(0.02)
            response = await manager.send_message(session.session_id, "起こし", timeout=5)
            assert response["delivery"] == "reply_started" and "admission_wait_seconds" not in response
            started = await asyncio.wait_for(
                manager._start_with_admission("orchestrate", "起動", str(tmp_path), launch_kind="delegate", label=None),
                timeout=10,
            )
            assert "admission_wait_seconds" not in started
            ordinary = asyncio.create_task(
                manager._start_with_admission("chores", "通常の委譲", str(tmp_path), launch_kind="delegate", label=None)
            )
            await asyncio.sleep(0.5)
            assert not ordinary.done()
            ordinary.cancel()
            with pytest.raises(asyncio.CancelledError):
                await ordinary
        finally:
            held.release()
            queued.cancel()


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_result_recovery_uses_the_slot_the_session_already_holds(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """返却の形式を直させる会話は、保留の間も動作中と数えるため、満杯でも空きを待たない。  pyfltr: allow-comment"""
    state_root = tmp_path / "state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_root)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY", "1")
    async with agents_server_support._manager_with_fake("claude") as (manager, _backend):
        session = server_manager.SessionState("held", str(tmp_path), engine="antigravity", status="running")
        cli = Mock(spec=antigravity.AntigravityManager)
        cli.recover_result_contract = AsyncMock(return_value={"delivery": "reply_started", "previous_result": None})
        monkeypatch.setattr(manager, "_backend", Mock(return_value=cli))
        occupied = await admission.acquire("other", state_root=state_root)
        try:
            async with asyncio.timeout(3):
                await manager._send_with_resources(session, "形式を直す", result_recovery=True)
        finally:
            occupied.release()
    cli.recover_result_contract.assert_awaited_once()
