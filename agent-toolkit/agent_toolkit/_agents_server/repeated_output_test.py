import asyncio
import pathlib
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._agents_server import antigravity, claude, session_views, state, status_rows
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.antigravity_test import _install_fake_agy
from agent_toolkit._agents_server.result_projection import with_result_next_action
from agent_toolkit._testing.agents_server_support import (
    FakeClaudeClient,
    FakeCodexClient,
    ResultMessage,
    StreamEvent,
    SystemMessage,
)
from agent_toolkit._testing.codex_backend_support import _completed_turn, _InspectableAppServerManager

_LINE = "ユーザーへのお知らせは不要。"


def _install_agy(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, loops: int, answer: str = "") -> pathlib.Path:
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
                update("agent_message_chunk", content={{"type": "text", "text": "待機中: task-1\\n"}})
                while True:
                    update("agent_message_chunk", content={{"type": "text", "text": {(_LINE + chr(10) * 2) * 5!r}}})
            if {answer!r}:
                response = {answer!r}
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
        assert "同じ行" in (prompts / "2").read_text(encoding="utf-8")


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
        assert "--handoff-from" in with_result_next_action(state.previous_result_payload(session), None)["next_action"]

        await manager.send_message(session.session_id, "続ける", timeout=30)
        await _run(manager, session)
        assert (session.status, session.turn_seq) == ("completed", 4)


@pytest.mark.asyncio
async def test_a_long_reply_that_contains_the_same_lines_is_not_stopped(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = "\n".join(["状態: completed", *["| 0 | 0 |"] * 150, *["ok", "| 0 | 0 |"] * 2000, *["ok"] * 150])
    _install_agy(tmp_path, monkeypatch, loops=0, answer=answer)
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
    vars(nested)["parent_tool_use_id"] = "subagent"
    opening = [SystemMessage("claude-repeats"), StreamEvent("message_start")]
    done = ResultMessage("状態: completed\n結果: 完了")
    clients = [FakeClaudeClient([[*opening, *[delta] * 1000]]), FakeClaudeClient([[*opening, *[nested] * 1000, done]])]
    pending = list(clients)
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    async with server_manager.AgentsServerManager() as manager:
        backend = manager._backend("claude")
        monkeypatch.setattr(backend, "_client_factory", lambda _options: pending.pop(0))
        session = await backend.start("調査", str(tmp_path))
        await _run(manager, session)
        assert (session.status, session.turn_seq) == ("completed", 2)
        assert clients[0].disconnected and "同じ行" in clients[1].queries[0]


@pytest.mark.usefixtures("codex_stable_plugin_roots")
@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["interrupted", "completed"])
async def test_codex_is_stopped_by_its_own_interrupt(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1", turn_seq=1)
    client = FakeCodexClient()
    async with _InspectableAppServerManager({session.session_id: session}) as manager:
        monkeypatch.setitem(manager._clients, session.session_id, client)
        delta = {"threadId": "thread-1", "turnId": "turn-1", "itemId": "message", "delta": _LINE + "\n"}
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
        assert session.awaiting_auto_resume == (ends == "interrupted")
        assert session.result_available == (ends == "completed")
        state.begin_reply(session)
        shown = session_views.public_session(status_rows._serialize_session(session), compact=True)
        assert shown.get("repeated_output") == ("resumed" if ends == "interrupted" else None)
        await manager.close()
