from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._agents_server import state
from agent_toolkit._testing.agents_server_support import _manager_with_fake

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_kill_retry_after_interruption_confirms_stopped_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:gpt-6-sol/medium")
    async with _manager_with_fake("codex") as (manager, backend):
        started = await manager.start("execute", "中断対象", str(tmp_path))
        sid = started["session_id"]
        session = manager.sessions[sid]
        session.record_turn_started("turn-1")

        async def interrupt_and_finish(target: state.SessionState) -> None:
            target.status = "interrupted"
            target.record_turn_completed()
            target.touch()
            async with manager._condition:
                manager._condition.notify_all()

        monkeypatch.setattr(backend, "interrupt", interrupt_and_finish)

        first_kill = await manager.kill(sid, timeout=5)
        assert first_kill["status"] == "interrupted"
        assert session.terminal is True

        retry_kill = await manager.kill(sid, timeout=5)
        assert retry_kill["status"] in {"interrupted", "expired"}
        assert retry_kill["kill_requested"] is False
