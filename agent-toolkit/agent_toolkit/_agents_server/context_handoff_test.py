from __future__ import annotations

import asyncio
import pathlib
from types import SimpleNamespace
from typing import Any, override

import pytest

from agent_toolkit._agents_server import agent_operations, runner_manager, session_handoff, state
from agent_toolkit._agents_server import claude as claude_backend
from agent_toolkit._common import task_documents
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_resume_support import (
    ControlledClaudeClient,
    ResultMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    _await_state,
    _emit_child_start,
    _manager,
    _start,
)
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _conversation_records, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Place, conversation, ended
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")

_HANDOFF = "続行できない区分: context_handoff\n続行できない理由: 容量の区切り。記録から続ける"


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", ["task", "task_and_child", "queued_turn"])
async def test_a_handoff_is_published_while_background_work_remains(
    remaining: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    client = ControlledClaudeClient(report_state=True)
    async with _manager(client, monkeypatch) as (manager, _backend):
        session = await _start(manager, tmp_path, monkeypatch)
        client.emit(TaskStartedMessage("task-1", description="比較の試行\nの完了待ち"))
        if remaining == "task_and_child":
            _emit_child_start(client, "a2-child")
        if remaining == "queued_turn":
            client.emit(TaskNotificationMessage("task-1", "completed"))
        client.finish_turn(ResultMessage(_HANDOFF), next_turn_queued=remaining == "queued_turn")
        result = await manager_conversation.wait(manager)
        assert result["status"] == "completed" and result["agent_message"] == _HANDOFF
        stopped = {"stoppedBackgroundTasks": ["task-1: 比較の試行 の完了待ち"]}
        assert result.get("error") == (None if remaining == "queued_turn" else stopped)

        client.emit(TaskNotificationMessage("task-1", "completed"))
        client.finish_turn(ResultMessage("状態: completed\n結果: 前任の続き", origin={"kind": "task-notification"}))
        await _await_state(client.messages.empty)
        await manager._process_auto_resume()
        assert session.agent_message == _HANDOFF and session.result_available and len(client.queries) == 1


_FINISHED = "調査を終えた。\n\n状態: completed\n結果: 調査済み"


@pytest.mark.asyncio
@pytest.mark.parametrize("finished", [_FINISHED, "実装完了\n変更: なし"])
async def test_a_finished_result_is_published_while_only_a_background_shell_remains(
    finished: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    client = ControlledClaudeClient(report_state=True)
    async with _manager(client, monkeypatch) as (manager, _backend):
        session = await _start(manager, tmp_path, monkeypatch)
        if finished.startswith("実装完了"):
            document = task_documents.role_document_directory(pathlib.Path(__file__).parents[2]) / "exec.subagent.md"
            session.prompt = task_documents.task_prompt_header(document)
        client.emit(TaskStartedMessage("task-1", description="別ホストの記録の走査"))
        client.finish_turn(ResultMessage(finished))
        result = await manager_conversation.wait(manager)
        assert result["agent_message"] == finished
        assert result.get("error") == {"stoppedBackgroundTasks": ["task-1: 別ホストの記録の走査"]}

        client.emit(TaskNotificationMessage("task-1", "completed"))
        client.finish_turn(ResultMessage("状態: completed\n結果: 変更なし", origin={"kind": "task-notification"}))
        await _await_state(client.messages.empty)
        assert session.agent_message == finished and session.result_available


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", ["wait_statement", "agent", "child", "queued_turn", "classification"])
async def test_a_result_is_held_while_something_the_worker_has_to_receive_remains(
    remaining: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    client = ControlledClaudeClient(report_state=True)
    async with _manager(client, monkeypatch) as (manager, _backend):
        session = await _start(manager, tmp_path, monkeypatch)
        client.emit(TaskStartedMessage("task-1", "local_agent" if remaining == "agent" else "local_bash"))
        if remaining == "child":
            _emit_child_start(client, "a2-child")
        if remaining == "queued_turn":
            client.emit(TaskStartedMessage("task-2", "local_agent"))
            client.emit(TaskNotificationMessage("task-2", "completed"))
        last = {"wait_statement": "\n待機中: task-1", "classification": "\n続行できない区分: external_wait"}.get(remaining, "")
        message = ResultMessage(_FINISHED + last)
        client.finish_turn(message, next_turn_queued=remaining == "queued_turn")
        await _await_state(lambda: session.awaiting_auto_resume)
        await manager._process_auto_resume()
        assert session.awaiting_auto_resume and not session.result_available

        if remaining == "queued_turn":
            resumed = "状態: completed\n結果: 子の結果を反映した"
            client.finish_turn(ResultMessage(resumed, origin={"kind": "task-notification"}))
            result = await manager_conversation.wait(manager)
            assert result["agent_message"] == resumed
            assert result.get("error") == {"stoppedBackgroundTasks": ["task-1: "]}


class _Claude(ControlledClaudeClient):
    def __init__(self, clients: list[_Claude]) -> None:
        self.replaced = [client.disconnected for client in clients]
        clients.append(self)
        super().__init__(f"claude-{len(clients)}", report_state=True)

    @override
    async def query(self, prompt: str) -> None:
        await super().query(prompt)
        if self.replaced:
            self.finish_turn(ResultMessage("状態: completed\n結果: 後任の成果"))
            return
        self.emit(TaskStartedMessage("task-1", description="比較の試行"))
        self.finish_turn(ResultMessage(_HANDOFF))


@pytest.mark.asyncio
async def test_a_successor_starts_without_waiting_for_the_background_work(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    del place
    clients: list[_Claude] = []

    def backend(self: runner_manager.RunnerManager, engine: str) -> Any:
        if engine not in self._backends:
            self._backends[engine] = claude_backend.ClaudeServerManager(
                self.sessions,
                self._condition,
                client_factory=lambda _options: _Claude(clients),
                expire_session=self._expire_session,
            )
        return self._backends[engine]

    monkeypatch.setattr(runner_manager.RunnerManager, "_backend", backend)
    monkeypatch.setattr(claude_backend, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    _conversation_records(monkeypatch, tmp_path, "claude")
    async with conversation(tmp_path, monkeypatch):
        started = await agent_operations.start(
            str(caller), prompt=_REQUEST, mode="delegate", model_type=HAIKU, model_override="user_instruction"
        )
        agent_id = started["session_id"]
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
        assert code == 0 and "context_handoff" in out and "task-1: 比較の試行" in out, out

        successor = await agent_operations.start(handoff_from=agent_id, handoff_record_only=True)
        assert successor["session_id"] == agent_id
        await ended(agent_id)
        code, out = await asyncio.to_thread(_wait, capsys)
    assert code == 0 and "後任の成果" in out, out
    predecessor, replacement = clients
    assert replacement.replaced == [True], "前任のCLIが止まる前に後任が始まった"
    assert len(predecessor.queries) == 1
    assert "- task-1: 比較の試行" in replacement.queries[0]


def test_a_successor_given_the_whole_conversation_is_told_what_stopped(tmp_path: pathlib.Path) -> None:
    session = state.SessionState("previous", str(tmp_path), engine="claude", model_type="execute", prompt=_REQUEST)
    session.error = {"stoppedBackgroundTasks": ["task-1: 比較の試行"]}
    assert "\n- task-1: 比較の試行\n" in session_handoff.compose_prompt(session, tmp_path / "conversation.md", ())
