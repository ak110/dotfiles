from __future__ import annotations

import asyncio
import contextlib
import io
import json
import pathlib
import subprocess
from types import SimpleNamespace

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    agents_wait,
    claude,
    mcp_tools,
    record_paths,
    resume_waits,
    session_errors,
    session_handoff,
    state,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.claude_channels import ChildCompletionDelivery
from agent_toolkit._atk import config
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import (
    AssistantMessage,
    QueueClaudeClient,
    ResultMessage,
    SystemMessage,
    install_backend,
)


async def _call(name: str, arguments: dict[str, str]) -> CallToolResult:
    result = await mcp_tools.mcp._call_registered_tool(None, CallToolRequestParams(name=name, arguments=arguments))
    assert isinstance(result, CallToolResult)
    return result


def _read_wait(root_session_id: str) -> list[dict[str, object]]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
        atk.main(["agents", "wait", "--root-session-id", root_session_id])
    return [json.loads(line) for line in out.getvalue().splitlines() if line.startswith("{")]


def _fake_transcript(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, predecessor: str) -> list[pathlib.Path]:
    record = tmp_path / "predecessor.jsonl"
    record.write_text('{"type": "assistant"}', encoding="utf-8")

    extracted: list[pathlib.Path] = []

    def locate(identifier: str, **_kwargs: object) -> record_paths.SessionRecord:
        assert identifier == predecessor
        return record_paths.SessionRecord("claude", (record,))

    def extract(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command[command.index("--transcript") + 1] == str(record)
        directory = pathlib.Path(command[command.index("--work-dir") + 1])
        output = directory / "conversation.md"
        output.write_text("前任が残した進捗", encoding="utf-8")
        extracted.append(output)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(record_paths, "find_session_record", locate)
    monkeypatch.setattr(session_handoff.process_tree, "run_with_timeout", extract)
    return extracted


@pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")
@pytest.mark.cpu_limit(1.5, reason="実MCPとローカルのwaitで、2つのturnの書き込みと結果回収を通す。")
@pytest.mark.parametrize("action", ["send_message", "stop", "start"])
@pytest.mark.asyncio
async def test_ended_claude_reply_without_init_can_be_waited_for_and_recovered(
    action: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    predecessor = "claude-reply-predecessor"
    successor = "claude-reply-successor" if action == "start" else predecessor
    clients = [
        QueueClaudeClient(
            [[SystemMessage(predecessor), AssistantMessage("最初の応答"), ResultMessage("状態: completed\n結果: 初回完了")]]
        ),
        QueueClaudeClient([[]]),
        QueueClaudeClient(
            [[SystemMessage(successor), AssistantMessage("再開後の応答"), ResultMessage("状態: completed\n結果: 再開完了")]]
        ),
    ]
    attempts = iter(clients)
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "sonnet", "medium")])
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda *_args: 0.5)
    async with (
        server_manager.AgentsServerManager() as manager,
        claude.ClaudeServerManager(
            manager.sessions,
            manager._condition,
            client_factory=lambda _options: next(attempts),
            expire_session=manager._expire_session,
            publish_registry=True,
        ) as backend,
    ):
        install_backend(manager, "claude", backend)
        manager_conversation.WAIT_SECONDS[manager] = 1
        writer = manager._status_writer
        assert writer is not None
        await writer.activate_async()
        session = await backend.start("最初の指示", str(tmp_path), model="sonnet", effort="medium", model_type="execute")
        session.announced = True
        async with manager._condition:
            await manager._condition.wait_for(lambda: session.result_available)
        await writer.flush_async()
        opened = await asyncio.to_thread(_read_wait, writer.root_session_id)
        assert [row["status"] for row in opened] == ["completed"]

        session.effort = "high"
        manager_conversation.use(monkeypatch, manager)
        token = mcp_tools._SELECTED_MANAGER.set(manager)
        try:
            with monkeypatch.context() as scoped:
                scoped.setattr(state, "SESSION_INITIALIZATION_TIMEOUT", 0.1)
                failed = await _call("send_message", {"session_id": predecessor, "prompt": "再開する"})
            assert failed.is_error and "did not reach init" in str(failed.content)
            assert "undetermined" in str(failed.content)
            assert clients[1].disconnected
            assert session.turn_seq == 2 and session.turn_completed and session.status == "failed"
            await writer.flush_async()
            rows = await asyncio.to_thread(_read_wait, writer.root_session_id)
            assert [row["status"] for row in rows] == ["failed"]

            arguments = (
                {"handoff_from": predecessor}
                if action == "start"
                else {"session_id": predecessor, "prompt": "再開する"}
                if action == "send_message"
                else {"session_id": predecessor}
            )
            with monkeypatch.context() as scoped:
                extracted = _fake_transcript(scoped, tmp_path, predecessor) if action == "start" else []
                recovered = await _call(action, arguments)
            assert not recovered.is_error, recovered.content
            if action == "start":
                assert recovered.structured_content is not None
                assert recovered.structured_content["session_id"] == successor
                assert len(extracted) == 1 and str(extracted[0]) in clients[2].queries[0]
            elif action == "send_message":
                assert recovered.structured_content is not None
                assert recovered.structured_content["delivery"] == "reply_started"
            else:
                assert predecessor not in manager.sessions
        finally:
            mcp_tools._SELECTED_MANAGER.reset(token)


class _ConnectingClaudeClient(QueueClaudeClient):
    async def connect(self) -> None:
        await asyncio.Event().wait()


@pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")
@pytest.mark.asyncio
async def test_child_completion_before_sdk_connect_restores_previous_hold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(state, "SESSION_INITIALIZATION_TIMEOUT", 0.1)
    client = _ConnectingClaudeClient([])
    async with claude.ClaudeServerManager(client_factory=lambda _options: client) as backend:
        session = state.SessionState("parent", str(tmp_path), engine="claude", turn_seq=2)
        body = {"status": "completed", "agent_message": "子の終了待ち", "error": None}
        resume_waits.begin_auto_resume_wait(session, body)
        session.record_child_completion("child")
        held = resume_waits.HeldTurn.capture(session)
        assert held is not None
        delivery = ChildCompletionDelivery(held, dict(session.claude_child_completion_tokens))

        with pytest.raises(session_errors.SessionInitializationTimeoutError):
            await backend._resume_next_turn(session, "子が終了した", child_delivery=delivery)

        assert not client.queries
        assert delivery.outcome == "not_sent"
        assert session.turn_seq == 2 and session.pending_result == body and session.awaiting_auto_resume
