from __future__ import annotations

import asyncio
import logging
import pathlib
from typing import Any

import claude_agent_sdk
import pytest

from agent_toolkit._agents_server import claude, claude_plugins, claude_stream, state
from agent_toolkit._agents_server.session_errors import SessionInitializationTimeoutError
from agent_toolkit._testing.agents_server_support import QueueClaudeClient

pytestmark = pytest.mark.usefixtures("subscription_only_backend")


def _single_turn_client(session_id: str) -> type[QueueClaudeClient]:
    class Client(QueueClaudeClient):
        def __init__(self, options: Any) -> None:
            del options
            super().__init__(
                [
                    [
                        claude_agent_sdk.SystemMessage("init", {"session_id": session_id}),
                        claude_agent_sdk.SystemMessage("session_state_changed", {"state": "running"}),
                        claude_agent_sdk.ResultMessage("success", 1, 1, False, 1, session_id, result="ok"),
                    ]
                ]
            )

    return Client


@pytest.mark.asyncio
async def test_slow_plugin_prepare_does_not_trigger_init_timeout_for_start_and_resume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    loop = asyncio.get_running_loop()
    clock = loop.time
    offset = 0.0
    monkeypatch.setattr(loop, "time", lambda: clock() + offset)
    monkeypatch.setattr(state, "SESSION_INITIALIZATION_TIMEOUT", 15.0)
    monkeypatch.setattr(claude_plugins, "PLUGIN_PREPARATION_TIMEOUT", 60.0)

    class SlowPrepareReloader(claude_plugins.ClaudePluginReloader):
        async def prepare(self) -> None:
            nonlocal offset
            self.prepare_stage = "plugin_list"
            offset += 20
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.prepare_stage = "done"
            self._prepared = True

    monkeypatch.setattr(claude_stream, "ClaudePluginReloader", SlowPrepareReloader)
    sessions: dict[str, state.SessionState] = {}
    condition = asyncio.Condition()
    async with claude.ClaudeServerManager(sessions, condition, client_factory=_single_turn_client("prep-start")) as backend:
        started = await backend.start("hello", str(tmp_path))
        assert started.session_id == "prep-start"

    async with claude.ClaudeServerManager(sessions, condition, client_factory=_single_turn_client("prep-resume")) as backend:
        resumed = await backend.resume("prep-resume", state.ResumePrompt("follow"), str(tmp_path), turn_seq=1)
        assert resumed.session_id == "prep-resume"

    class HangingInitClient(QueueClaudeClient):
        def __init__(self, options: Any) -> None:
            del options
            super().__init__([[]])

        async def connect(self, prompt: Any = None) -> None:
            nonlocal offset
            del prompt
            offset += 20
            await asyncio.Event().wait()

    async with claude.ClaudeServerManager(sessions, condition, client_factory=HangingInitClient) as backend:
        with pytest.raises(SessionInitializationTimeoutError):
            await backend.start("hang", str(tmp_path))


@pytest.mark.asyncio
async def test_plugin_prepare_failure_reports_stage_and_is_not_recorded_as_connection_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(claude_plugins, "PLUGIN_PREPARATION_TIMEOUT", 2.0)

    class FailingPrepareReloader(claude_plugins.ClaudePluginReloader):
        async def prepare(self) -> None:
            self.prepare_stage = "stage"
            raise OSError("disk busy")

    monkeypatch.setattr(claude_stream, "ClaudePluginReloader", FailingPrepareReloader)
    sessions: dict[str, state.SessionState] = {}
    condition = asyncio.Condition()
    with caplog.at_level(logging.INFO, logger="agent-toolkit.agents-server.claude"):
        async with claude.ClaudeServerManager(sessions, condition, client_factory=_single_turn_client("unused")) as backend:
            with pytest.raises(claude_plugins.PluginPreparationError) as raised:
                await backend.start("hello", str(tmp_path))
            assert raised.value.stage == "stage"
            assert "段=stage" in str(raised.value)

    assert not any("claude_connection_failed" in record.getMessage() for record in caplog.records)
    assert any("Claude起動前準備失敗: stage=stage" in record.getMessage() for record in caplog.records)
