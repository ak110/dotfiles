import asyncio
import pathlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    antigravity,
    claude,
    claude_channels,
    runner_manager,
    session_views,
    state,
    status_rows,
    wait_summary,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.antigravity_test import _install_fake_agy
from agent_toolkit._agents_server.result_projection import with_result_next_action
from agent_toolkit._common import agents_db
from agent_toolkit._testing.agents_server_support import (
    FakeClaudeClient,
    FakeCodexClient,
    QueueClaudeClient,
    ResultMessage,
    SteerRaceClient,
    StreamEvent,
    SystemMessage,
)
from agent_toolkit._testing.codex_backend_support import _completed_turn, _InspectableAppServerManager, _overloaded_turn
from agent_toolkit._testing.runner_support import add_child

_LINE = "ユーザーへのお知らせは不要。"


def _install_agy(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    loops: int,
    answers: tuple[str, ...] = (),
    opening: str = "待機中: task-1\n",
) -> pathlib.Path:
    """`loops`回目のターンまで、止められるまで同じ行を書き続ける。 pyfltr: allow-comment(判断の理由)"""
    fake = _install_fake_agy(tmp_path, monkeypatch)
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    source = fake.read_text(encoding="utf-8")
    marker = '            update("usage_update", used=100, size=8192)\n'
    assert source.count(marker) == 1
    branch = f"""
            import pathlib
            turn = len(list(pathlib.Path({str(prompts)!r}).iterdir())) + 1
            (pathlib.Path({str(prompts)!r}) / str(turn)).write_text(prompt, encoding="utf-8")
            if turn <= {loops}:
                update("agent_message_chunk", content={{"type": "text", "text": {opening!r}}})
                while True:
                    update("agent_message_chunk", content={{"type": "text", "text": {(_LINE + chr(10) * 2) * 5!r}}})
            if turn - {loops} <= {len(answers)}:
                response = {answers!r}[turn - {loops + 1}]
"""
    fake.write_text(source.replace(marker, marker + branch.lstrip("\n")), encoding="utf-8")
    return prompts


async def _run(manager: server_manager.AgentsServerManager, session: state.SessionState) -> None:
    while not session.result_available:
        await manager._process_auto_resume()
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_reply_that_repeats_one_line_is_stopped_and_the_conversation_continues(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts = _install_agy(tmp_path, monkeypatch, loops=1)
    async with server_manager.AgentsServerManager() as manager:
        session = await manager._backend("agy").start("調べる作業", str(tmp_path))
        await _run(manager, session)

        assert (session.status, session.turn_seq, session.session_id) == ("completed", 2, "conv-1")
        assert session.error is None and _LINE not in session.agent_message
        assert "止まっていることがある" in (prompts / "2").read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("received", [True, False])
async def test_a_repeating_parent_continues_with_the_results_of_its_children(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, received: bool
) -> None:
    prompts = _install_agy(
        tmp_path, monkeypatch, loops=1, answers=() if received else ("待機中: a2-child",), opening="調べた。\n"
    )
    add_child("a2-parent", None, status="running", label="親")
    add_child("a2-child", "a2-parent", status="completed", label="調査", received=received)
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, "a2-parent")
        assert agent is not None
        async with runner_manager.RunnerManager(agent, connection) as manager:
            session = await manager._backend("agy").start("調べる作業", str(tmp_path))
            session.record_child_activity("a2-child")
            await _run(manager, session)
            assert (session.status, session.turn_seq) == ("completed", 2 if received else 3)
        assert not agents_db.pending_reports(connection, ["a2-child"])
    assert received or wait_summary.body_block("a2-child", "結果") in (prompts / "3").read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [None, "追加の依頼"])
async def test_a_result_in_the_wrong_form_is_repaired_before_the_child_result_arrives_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, prompt: str | None
) -> None:
    prompts = _install_agy(tmp_path, monkeypatch, loops=0, answers=("調べた。", "待機中: a2-child"))
    add_child("a2-parent", None, status="running", label="親")
    add_child("a2-child", "a2-parent", status="completed", label="調査")
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, "a2-parent")
        assert agent is not None
        async with runner_manager.RunnerManager(agent, connection) as manager:
            session = await manager._backend("agy").start("調べる作業", str(tmp_path))
            while not session.result_contract_recovery_pending:
                await asyncio.sleep(0.01)
            session.record_child_completion("a2-child")
            if prompt is not None:
                await manager.send_message(session.session_id, prompt, timeout=30)
            await _run(manager, session)
            assert (session.status, session.turn_seq) == ("completed", 3)
        assert not agents_db.pending_reports(connection, ["a2-child"])
    bodies = [(prompts / str(turn)).read_text(encoding="utf-8") for turn in (2, 3)]
    assert [body.count(wait_summary.body_block("a2-child", "結果")) for body in bodies] == [0, 1]


@pytest.mark.asyncio
async def test_a_reply_that_repeats_again_is_returned_as_a_failure_until_a_new_instruction(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_agy(tmp_path, monkeypatch, loops=3)
    async with server_manager.AgentsServerManager() as manager:
        session = await manager._backend("agy").start("調べる作業", str(tmp_path))
        await _run(manager, session)
        assert (session.status, session.turn_seq) == ("failed", 2)
        assert session.error["type"] == "repeated_output" and session.agent_message.count(_LINE) == 1
        result = {"session_id": "a2-agent", **state.previous_result_payload(session)}
        assert "--handoff-from a2-agent " in with_result_next_action(result, None)["next_action"]

        await manager.send_message(session.session_id, "続ける", timeout=30)
        await _run(manager, session)
        assert (session.status, session.turn_seq) == ("completed", 4)


@pytest.mark.asyncio
async def test_a_long_reply_that_contains_the_same_lines_is_not_stopped(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = "\n".join(["状態: completed", *["| 0 | 0 |"] * 150, *["ok", "| 0 | 0 |"] * 2000, *["ok"] * 150])
    _install_agy(tmp_path, monkeypatch, loops=0, answers=(answer,))
    async with server_manager.AgentsServerManager() as manager:
        session = await manager._backend("agy").start("表を書く作業", str(tmp_path))
        await _run(manager, session)
        assert (session.status, session.turn_seq, session.agent_message) == ("completed", 1, answer)


@pytest.mark.asyncio
async def test_a_kill_of_a_repeating_reply_does_not_resume_it(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_agy(tmp_path, monkeypatch, loops=9)
    stopping = asyncio.Event()
    backend_type = antigravity.AntigravityManager
    process_event = backend_type.process_event

    async def observe(self: Any, session: state.SessionState, payload: dict[str, Any], **kwargs: Any) -> bool:
        try:
            return await process_event(self, session, payload, **kwargs)
        except BaseException:
            stopping.set()
            raise

    monkeypatch.setattr(backend_type, "process_event", observe)
    async with server_manager.AgentsServerManager() as manager:
        session = await manager._backend("agy").start("調べる作業", str(tmp_path))
        await stopping.wait()
        await manager.kill(session.session_id, timeout=30)
        await manager._process_auto_resume()
        assert (session.status, session.turn_seq) == ("interrupted", 1)
        assert session.result_available


@pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")
@pytest.mark.asyncio
async def test_claude_is_stopped_from_its_partial_messages(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    delta = StreamEvent("content_block_delta", delta={"type": "text_delta", "text": _LINE + "\n"})
    nested = StreamEvent("content_block_delta", delta={"type": "text_delta", "text": _LINE + "\n"})
    nested_start = StreamEvent("message_start")
    for event in (nested, nested_start):
        vars(event)["parent_tool_use_id"] = "subagent"
    opening = [SystemMessage("claude-repeats"), StreamEvent("message_start")]
    done = ResultMessage("状態: completed\n結果: 完了")
    clients = [
        FakeClaudeClient([[*opening, *[nested_start, delta] * 1000]]),
        FakeClaudeClient([[*opening, *[nested] * 1000, done]]),
    ]
    pending = list(clients)
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    async with server_manager.AgentsServerManager() as manager:
        backend = manager._backend("claude")
        monkeypatch.setattr(backend, "_client_factory", lambda _options: pending.pop(0))
        session = await backend.start("調査", str(tmp_path))
        await _run(manager, session)
        assert (session.status, session.turn_seq) == ("completed", 2)
        assert clients[0].disconnected and "同じ行" in clients[1].queries[0]


@pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")
@pytest.mark.asyncio
async def test_a_followup_sent_to_a_repeating_claude_reaches_the_only_reopened_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    waiting = asyncio.Event()
    send = claude_channels._CommandChannel.send

    def observe(self: Any, kind: Any, prompt: str, **options: Any) -> Any:
        future = send(self, kind, prompt, **options)
        waiting.set()
        return future

    class Repeating(FakeClaudeClient):
        def receive_messages(self) -> Any:
            async def stream() -> Any:
                yield SystemMessage("claude-repeats")
                yield StreamEvent("message_start")
                while True:
                    text = _LINE if waiting.is_set() else "作業中"
                    yield StreamEvent("content_block_delta", delta={"type": "text_delta", "text": f"{text}\n"})
                    if not waiting.is_set():
                        yield StreamEvent("message_start")

            return stream()

    done = ResultMessage("状態: completed\n結果: 完了")
    reopened = QueueClaudeClient([[SystemMessage("claude-repeats"), done], [done]])
    pending = [Repeating([]), reopened]
    monkeypatch.setattr(claude_channels._CommandChannel, "send", observe)
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    async with server_manager.AgentsServerManager() as manager:
        backend = manager._backend("claude")
        monkeypatch.setattr(backend, "_client_factory", lambda _options: pending.pop(0))
        session = await backend.start("調査", str(tmp_path))
        sending = asyncio.create_task(manager.send_message(session.session_id, "追加の依頼", timeout=30))
        while not sending.done():
            await manager._process_auto_resume()
            await asyncio.sleep(0)
        await sending
        await _run(manager, session)
        assert manager.sessions[session.session_id] is session and session.status == "completed"
        assert "".join(reopened.queries).count("追加の依頼") == 1


@pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend", "codex_stable_plugin_roots")
@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["repeated", "children", "overload"])
@pytest.mark.parametrize("refused", [True, False])
async def test_codex_takes_over_the_hold_placed_while_a_followup_is_refused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, held: str, refused: bool
) -> None:
    client = SteerRaceClient()
    async with _InspectableAppServerManager() as manager:
        monkeypatch.setattr(manager, "_ensure_client", AsyncMock(return_value=client))
        session = await manager.start("調査", str(tmp_path))
        session.availability_checked = True
        session.record_child_activity("a2-running")
        session.record_child_activity("a2-ended")
        followup = manager.send_message(session, "追加の依頼")
        sending = asyncio.create_task(followup) if refused else None
        if refused:
            await client.steer_called.wait()
        finished = _overloaded_turn(session) if held == "overload" else _completed_turn(session)
        if held == "repeated":
            session.repeated_lines.stopping = True
            finished["params"]["turn"]["status"] = "interrupted"
        await manager.handle_notification(finished)
        assert session.awaiting_auto_resume
        session.live_child_session_ids.discard("a2-ended")
        session.record_child_completion("a2-ended")
        assert ((await (sending or followup))["delivery"], session.turn_seq, session.hold) == ("reply_started", 2, None)
        assert session.live_child_session_ids == {"a2-running", "a2-ended"} and not session.terminal_child_session_ids


@pytest.mark.usefixtures("codex_stable_plugin_roots")
@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["interrupted", "completed", "failed"])
async def test_codex_is_stopped_by_its_own_interrupt(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1", turn_seq=1)
    client = FakeCodexClient()
    async with _InspectableAppServerManager({session.session_id: session}) as manager:
        monkeypatch.setitem(manager._clients, session.session_id, client)
        delta = {"threadId": "thread-1", "turnId": "turn-1", "itemId": "message", "delta": _LINE + "\n"}
        session.interrupt_requested = True
        for _ in range(1000):
            await manager.handle_notification({"method": "item/agentMessage/delta", "params": delta})
        session.interrupt_requested = False
        for _ in range(1000):
            await manager.handle_notification({"method": "item/agentMessage/delta", "params": delta})
        while not (sent := [params for method, params in client.requests if method == "turn/interrupt"]):
            await asyncio.sleep(0.01)
        assert sent == [{"threadId": "thread-1", "turnId": "turn-1"}]
        shown = session_views.public_session(status_rows._serialize_session(session), compact=True)
        assert shown["repeated_output"] == shown["display_status"] == "repeating"

        finished = _completed_turn(session)
        finished["params"]["turn"]["status"] = ends
        await manager.handle_notification(finished)
        assert session.awaiting_auto_resume and not session.result_available
        assert session.pending_result and session.pending_result["error"]["type"] == "repeated_output"
        state.begin_reply(session)
        shown = session_views.public_session(status_rows._serialize_session(session), compact=True)
        assert shown["repeated_output"] == "resumed"
        await manager.close()
