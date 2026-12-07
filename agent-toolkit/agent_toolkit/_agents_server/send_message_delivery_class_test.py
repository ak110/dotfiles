"""`send_message`の拒否文が、送り直してよいかを示す配送区分の行を持つことを経路ごとに検証する。  pyfltr: allow-comment"""

# pylint: disable=protected-access
from __future__ import annotations

import asyncio
import pathlib
from typing import Any

import pytest

from agent_toolkit._agents_server import admission, manager_resume, mcp_tools
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._common import delivery_class, session_registry, state_paths
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import agents_server_support

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_UNKNOWN = "3468feae-b2bf-4d67-ac55-3c40207e8b5b"


async def _rejection(**arguments: Any) -> str:
    with pytest.raises(ActionableError) as raised:
        await mcp_tools.send_message(**arguments)
    return raised.value.message


@pytest.mark.asyncio
async def test_rejections_carry_the_delivery_class(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    async with agents_server_support._manager_with_fake("claude") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        session = server_manager.SessionState("8e1c6f0a-2b3d-4c5e-9f70-1a2b3c4d5e6f", str(tmp_path), engine="claude")
        agents_server_support._complete(session)
        manager.sessions[session.session_id] = session
        cases = {
            "unknown session": ({"session_id": _UNKNOWN, "prompt": "続行"}, delivery_class.REJECTED),
            "identifier scheme": ({"session_id": "agent-session", "prompt": "続行"}, delivery_class.REJECTED),
            "prompt and message": (
                {"session_id": session.session_id, "prompt": "続行", "message": "続行"},
                delivery_class.REJECTED,
            ),
        }
        for name, (arguments, expected) in cases.items():
            message = await _rejection(**arguments)
            assert delivery_class.parse(message) == expected, name
            assert message.index(delivery_class.PREFIX) < message.index("次の操作: "), name

        running = session_registry.SessionResolution(session_registry.Resolution.RUNNING)
        elsewhere = await manager._running_elsewhere_error(session.session_id, running, next_action="終了を待つ")
        assert delivery_class.classify(elsewhere) == delivery_class.RESENDABLE

        manager._force_stopping.add(session.session_id)
        message = await _rejection(session_id=session.session_id, prompt="続行")
        assert delivery_class.parse(message) == delivery_class.RESENDABLE
        manager._force_stopping.discard(session.session_id)

        session.interrupt_requested = True
        session.status = "running"
        message = await _rejection(session_id=session.session_id, prompt="続行")
        assert delivery_class.parse(message) == delivery_class.RESENDABLE
        session.interrupt_requested = False
        agents_server_support._complete(session)

        async def hang(_session: Any, _prompt: str) -> dict[str, Any]:
            await asyncio.Future()
            raise AssertionError

        monkeypatch.setattr(backend, "send_message", hang)
        message = await _rejection(session_id=session.session_id, prompt="続行", timeout=0.2)
        assert delivery_class.parse(message) == delivery_class.UNDETERMINED


@pytest.mark.asyncio
async def test_admission_timeout_is_resendable(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    state_root = tmp_path / "state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_root)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY", "1")
    monkeypatch.setattr(admission, "POLL_SECONDS", 0.02)
    async with agents_server_support._manager_with_fake("claude") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        session = server_manager.SessionState("5d3c2b1a-0f9e-4d8c-b7a6-958473625140", str(tmp_path), engine="claude")
        agents_server_support._complete(session)
        manager.sessions[session.session_id] = session
        holder = await admission.acquire("other", state_root=state_root)
        try:
            message = await _rejection(session_id=session.session_id, prompt="続行", timeout=0.5)
        finally:
            holder.release()
    assert "waiting for a slot" in message
    assert delivery_class.parse(message) == delivery_class.RESENDABLE
    assert backend.send_calls == 0


def test_unclassified_and_deferred_errors() -> None:
    deferred = manager_resume.ResumeDeferred("別の処理で再開中", next_action="終了を待つ")
    assert delivery_class.classify(deferred) == delivery_class.RESENDABLE
    plain = ActionableError("想定外", next_action="確かめる")
    assert delivery_class.parse(delivery_class.annotate(plain).message) == delivery_class.UNDETERMINED
    assert delivery_class.annotate(plain).message.count(delivery_class.PREFIX) == 1
    assert delivery_class.parse("配送区分: 不明な値") is None
