from __future__ import annotations

import asyncio
import contextlib
import os
import pathlib
import types
from collections.abc import Iterator
from typing import Any

import pytest
from claude_agent_sdk import SystemMessage

from agent_toolkit._agents_server import claude, claude_diagnostics, resume_waits, session_errors, state
from agent_toolkit._common import state_paths
from agent_toolkit._testing import late_descendant
from agent_toolkit._testing.agents_server_claude_support import _SilentClient
from agent_toolkit._testing.agents_server_support import AssistantMessage, QueueClaudeClient


def test_prepare_debug_file_tolerates_disappearance(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    directory = tmp_path / claude._DEBUG_LOG_DIR_NAME
    directory.mkdir()
    missing = directory / "vanished.log"
    original = pathlib.Path.glob

    def disappear(path: pathlib.Path, pattern: str, **kwargs: Any) -> Iterator[pathlib.Path]:
        if path == directory:
            return iter([missing])
        return original(path, pattern, **kwargs)

    monkeypatch.setattr(pathlib.Path, "glob", disappear)
    prepared = claude._prepare_debug_file("delegate")
    assert prepared is not None
    assert prepared.parent == directory
    assert prepared.name.endswith("-delegate.log")


def test_prepare_debug_file_disables_debug_when_directory_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    (tmp_path / claude._DEBUG_LOG_DIR_NAME).write_text("not a directory", encoding="utf-8")
    assert claude._prepare_debug_file("delegate") is None


pytestmark = pytest.mark.usefixtures("subscription_only_backend")


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_resume_without_debug_file_reaches_sdk(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(claude, "_prepare_debug_file", lambda _kind: None)
    options: list[Any] = []

    def factory(value: Any) -> QueueClaudeClient:
        options.append(value)
        return QueueClaudeClient([[SystemMessage("init", {"session_id": "without-debug"}), AssistantMessage("開始")]])

    async with claude.ClaudeServerManager(client_factory=factory) as backend:
        session = await backend.start("開始", str(tmp_path))
        prompt = state.ResumePrompt("再開")
        try:
            resumed = await backend.resume(session.session_id, prompt, str(tmp_path), existing_session=session)
        finally:
            prompt.close()
        assert resumed.session_id == session.session_id
    assert len(options) == 2
    assert all("debug-file" not in (value.extra_args or {}) for value in options)


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_failure_keeps_cli_writes_after_init(tmp_path: pathlib.Path) -> None:
    class Client(QueueClaudeClient):
        async def receive_messages(self):
            yield SystemMessage("init", {"session_id": "debug-failure"})
            await release.wait()
            with path.open("a", encoding="utf-8") as stream:
                stream.write("last")
            raise RuntimeError("crashed")

    def factory(options: Any) -> Client:
        nonlocal path
        path = pathlib.Path(options.extra_args["debug-file"])
        path.write_text("first", encoding="utf-8")
        return Client([[]])

    path = tmp_path
    release = asyncio.Event()
    async with claude.ClaudeServerManager(client_factory=factory) as backend:
        session = await backend.start("開始", str(tmp_path))
        release.set()
        async with backend._condition:
            await backend._condition.wait_for(lambda: session.terminal)
        assert session.status == "failed"
        assert session.error and session.error["debugFile"] == str(path)
    assert path.read_text(encoding="utf-8") == "firstlast"


def test_retention_protects_running_and_failed_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_diagnostics, "_DEBUG_LOG_BYTES", 8)
    directory = state_paths.state_dir() / claude._DEBUG_LOG_DIR_NAME
    directory.mkdir(parents=True, exist_ok=True)
    failed = directory / "failed.log"
    lock = claude_diagnostics.debug_lock(failed)
    lock.acquire()
    failed.write_bytes(b"before failure!")
    claude_diagnostics.finish_debug_log(failed, lock, True)
    with contextlib.ExitStack() as stack:
        running = [directory / f"active-{index}.log" for index in range(12)]
        for path in running:
            stack.enter_context(claude_diagnostics.debug_lock(path))
            path.write_bytes(b"active")
        for index in range(25):
            (directory / f"success-{index}.log").write_bytes(b"ok")
        assert claude._prepare_debug_file("delegate") is not None
        assert all(path.read_bytes() == b"active" for path in running)
        assert failed.read_bytes() == b"failure!"
    assert claude._prepare_debug_file("delegate") is not None
    assert sum(path.stat().st_size for path in directory.glob("*.log")) <= 8


def test_assistant_message_without_text_advances_activity_time() -> None:
    session = state.SessionState("session-1", "/tmp")
    session.updated_at = "2000-01-01T00:00:00+00:00"
    message = types.SimpleNamespace(
        content=[types.SimpleNamespace(id="toolu_1", name="Bash", input={"command": "ls"})],
    )

    claude.consume_assistant_message(session, message)

    assert session.updated_at != "2000-01-01T00:00:00+00:00"
    assert session.output_updated_at is None
    assert next(iter(session.pending_tool_uses.values()))[0] == "Bash"
    assert next(iter(session.pending_tool_uses.values()))[2] == "command=ls"
    assert session.last_action == "Bash: command=ls"


def test_assistant_message_with_text_updates_both_activity_and_output() -> None:
    session = state.SessionState("session-1", "/tmp")
    session.updated_at = "2000-01-01T00:00:00+00:00"
    message = types.SimpleNamespace(content=[types.SimpleNamespace(text="調査を続ける")])

    claude.consume_assistant_message(session, message)

    assert session.updated_at != "2000-01-01T00:00:00+00:00"
    assert session.output_updated_at is not None
    assert session.agent_message == "調査を続ける"
    assert session.last_action == "調査を続ける"


def test_api_error_does_not_advance_activity() -> None:
    session = state.SessionState("session-1", "/tmp")
    session.updated_at = "2000-01-01T00:00:00+00:00"
    failure = types.SimpleNamespace(
        content=[types.SimpleNamespace(text="API Error: 429 rate limit")],
        error="rate_limit",
    )

    claude.consume_assistant_message(session, failure)
    claude.consume_assistant_message(session, failure)

    assert not session.model_output_observed
    assert session.updated_at == "2000-01-01T00:00:00+00:00"
    assert session.output_updated_at is None
    assert session.api_error is not None
    assert session.api_error["count"] == 2
    assert session.api_error["type"] == "rate_limit_error"
    assert session.api_error["http_status"] == 429

    claude.consume_assistant_message(session, types.SimpleNamespace(content=[], error="rate_limit"))
    assert session.api_error["http_status"] == 429
    assert session.api_error["count"] == 3

    claude.consume_assistant_message(session, types.SimpleNamespace(content=[], error=None))

    assert session.api_error is None
    assert session.model_output_observed
    assert session.updated_at != "2000-01-01T00:00:00+00:00"


def test_initialization_diagnostic_identifies_received_messages() -> None:
    diagnostic = claude._InitializationDiagnostic()

    diagnostic.record_message(types.SimpleNamespace(subtype="SessionStart"))
    diagnostic.record_message(types.SimpleNamespace(subtype="PreToolUse"))

    public = diagnostic.public()
    assert public["received_messages"] == ["SimpleNamespace: SessionStart", "SimpleNamespace: PreToolUse"]
    assert public["received_message_types"] == {"SimpleNamespace": 2}
    assert "received_message_count" not in public
    assert not public["child_processes"]


def test_initialization_diagnostic_lists_child_processes(tmp_path: pathlib.Path) -> None:
    diagnostic = claude._InitializationDiagnostic()
    with late_descendant.held_process(tmp_path) as child:
        try:
            diagnostic.child_pid = os.getpid()
            children = diagnostic.public()["child_processes"]
        finally:
            child.terminate()
    assert any(entry.startswith(f"{child.pid}: ") for entry in children), children


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_start_aborts_when_init_message_never_arrives(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setattr(state, "SESSION_INITIALIZATION_TIMEOUT", 0.05)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    client = _SilentClient()
    async with claude.ClaudeServerManager(client_factory=lambda _options: client) as manager:
        with pytest.raises(session_errors.SessionInitializationTimeoutError) as timeout:
            await manager.start("調査する", str(tmp_path))

        assert timeout.value.uncreated

        assert not manager.sessions
        await manager.close()
        assert client.terminated is True


@pytest.mark.asyncio
async def test_auto_resume_deadline_is_independent_from_result_retention(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resume_waits, "AUTO_RESUME_DEADLINE_SECONDS", 5.0)
    monkeypatch.setattr(state, "RESULT_RETENTION_SECONDS", 0.0)
    session = state.SessionState("claude-session", "/tmp", engine="claude")
    before = asyncio.get_running_loop().time()

    deadline = resume_waits.begin_auto_resume_wait(
        session,
        {"status": "completed", "agent_message": "完了", "error": None},
    )

    assert deadline is not None
    assert before + 5.0 <= deadline <= asyncio.get_running_loop().time() + 5.0
    assert session.auto_resume_deadline == deadline
    assert session.awaiting_auto_resume is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_timeout_during_registration_does_not_prove_no_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    from agent_toolkit._agents_server import session_identity

    registering = asyncio.Event()

    async def pause_registration(*args):
        registering.set()
        await asyncio.Future()

    wait_for = asyncio.wait_for

    async def expire_during_registration(fut, timeout):
        if timeout == state.SESSION_INITIALIZATION_TIMEOUT and isinstance(fut, asyncio.Future):
            await registering.wait()
            timeout = 0
        return await wait_for(fut, timeout)

    monkeypatch.setattr(session_identity, "validate_identity", pause_registration)
    monkeypatch.setattr(asyncio, "wait_for", expire_during_registration)
    client = QueueClaudeClient([[SystemMessage("init", {"session_id": "registering"})]])
    async with claude.ClaudeServerManager(client_factory=lambda _options: client) as manager:
        with pytest.raises(session_errors.SessionInitializationTimeoutError) as timeout:
            await manager.start("調査する", str(tmp_path))
        assert registering.is_set() and not timeout.value.uncreated
