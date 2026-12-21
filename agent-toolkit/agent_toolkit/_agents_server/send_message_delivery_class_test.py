"""`send_message`の拒否文が、送り直してよいかを示す配送区分の行を持つことを経路ごとに検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import pathlib
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    admission,
    antigravity,
    claude,
    claude_channels,
    codex,
    manager_resume,
    mcp_tools,
    opencode,
)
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

        send_timeout = 42.0
        timeout = asyncio.timeout
        deadline = timeout(None)
        entered = asyncio.Event()

        async def hang(_session: Any, _prompt: str) -> dict[str, Any]:
            entered.set()
            deadline.reschedule(asyncio.get_running_loop().time())
            await asyncio.Future()
            raise AssertionError

        monkeypatch.setattr(backend, "send_message", hang)
        with monkeypatch.context() as deadline_patch:
            deadline_patch.setattr(
                asyncio, "timeout", lambda seconds: deadline if seconds == send_timeout else timeout(seconds)
            )
            message = await _rejection(session_id=session.session_id, prompt="続行", timeout=send_timeout)
        assert entered.is_set()
        assert deadline.expired()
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


_REGISTRY_SESSION = "7c6b5a49-3827-4165-a4f3-2e1d0c9b8a76"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resolution", "owner_lost", "marker", "expected"),
    [
        (
            session_registry.SessionResolution(session_registry.Resolution.UNREADABLE),
            False,
            "error.recovery=unreadable",
            delivery_class.REJECTED,
        ),
        (
            session_registry.SessionResolution(session_registry.Resolution.TERMINAL),
            False,
            "error.recovery=no_resume_info",
            delivery_class.REJECTED,
        ),
        (
            session_registry.SessionResolution(session_registry.Resolution.RUNNING),
            False,
            "error.recovery=turn_unobserved",
            delivery_class.RESENDABLE,
        ),
        (
            session_registry.SessionResolution(session_registry.Resolution.RUNNING),
            True,
            "所有サーバーを失った",
            delivery_class.RESENDABLE,
        ),
    ],
)
async def test_registry_rejections_carry_the_delivery_class(
    monkeypatch: pytest.MonkeyPatch,
    resolution: session_registry.SessionResolution,
    owner_lost: bool,
    marker: str,
    expected: str,
) -> None:
    async with agents_server_support._manager_with_fake("claude") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        monkeypatch.setattr(session_registry, "resolve", lambda *_args, **_kwargs: resolution)
        if owner_lost:

            class _Lost:
                @staticmethod
                def message() -> str:
                    return f"所有サーバーを失った: {_REGISTRY_SESSION}"

            async def diagnose(_session_id: str, _resolution: Any) -> _Lost:
                return _Lost()

            monkeypatch.setattr(manager, "_diagnose_owner_lost", diagnose)
        message = await _rejection(session_id=_REGISTRY_SESSION, prompt="続行")
    assert marker in message
    assert delivery_class.parse(message) == expected
    assert backend.send_calls == 0


@pytest.mark.asyncio
async def test_backend_exception_is_undetermined(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    async with agents_server_support._manager_with_fake("claude") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        session = server_manager.SessionState("2f3e4d5c-6b7a-4981-8f0e-1d2c3b4a5968", str(tmp_path), engine="claude")
        agents_server_support._complete(session)
        manager.sessions[session.session_id] = session

        async def broken(_session: Any, _prompt: str) -> dict[str, Any]:
            raise RuntimeError("backend failure")

        monkeypatch.setattr(backend, "send_message", broken)
        message = await _rejection(session_id=session.session_id, prompt="続行")
    assert delivery_class.parse(message) == delivery_class.UNDETERMINED


@pytest.mark.asyncio
async def test_missing_working_directory_is_resendable(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    async with agents_server_support._manager_with_fake("claude") as (manager, backend):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        session = server_manager.SessionState("4b5c6d7e-8f90-4a1b-8c2d-3e4f5a6b7c8d", str(tmp_path / "gone"), engine="claude")
        agents_server_support._complete(session)
        manager.sessions[session.session_id] = session
        message = await _rejection(session_id=session.session_id, prompt="続行")
    assert "作業ディレクトリが存在しない" in message
    assert delivery_class.parse(message) == delivery_class.RESENDABLE
    assert backend.send_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"turn_id": "turn-1", "interrupt_requested": True}, "is being interrupted"),
        ({"turn_id": None}, "has no turn_id"),
        ({"turn_id": "turn-1"}, "unavailable for steering"),
    ],
)
async def test_codex_rejections_before_sending_are_resendable(
    tmp_path: pathlib.Path, changes: dict[str, Any], reason: str
) -> None:
    session = server_manager.SessionState("thread-1", str(tmp_path), engine="codex", status="running", **changes)
    async with codex.AppServerManager({session.session_id: session}) as backend:
        with pytest.raises(Exception, match=reason) as raised:
            await backend.send_message(session, "続行")
    assert delivery_class.classify(raised.value) == delivery_class.RESENDABLE


@pytest.mark.asyncio
async def test_claude_rejection_while_interrupting_is_resendable(tmp_path: pathlib.Path) -> None:
    session = server_manager.SessionState(
        "claude-1", str(tmp_path), engine="claude", status="running", interrupt_requested=True
    )
    backend = claude.ClaudeServerManager({session.session_id: session})
    backend._channels[session.session_id] = claude_channels._CommandChannel()  # type: ignore[assignment]
    with pytest.raises(ActionableError, match="is being interrupted") as raised:
        await backend.send_message(session, "続行")
    assert delivery_class.classify(raised.value) == delivery_class.RESENDABLE


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", [antigravity.AntigravityManager, opencode.OpenCodeManager])
async def test_unfinished_turns_of_other_engines_are_resendable(backend: Any) -> None:
    with pytest.raises(ActionableError) as raised:
        await backend.prepare_active_reply(backend.__new__(backend), None)
    assert delivery_class.classify(raised.value) == delivery_class.RESENDABLE
