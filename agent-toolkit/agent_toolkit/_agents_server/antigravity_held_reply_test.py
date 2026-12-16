import asyncio
import json
import pathlib
from textwrap import indent
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    antigravity,
    service_context,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import state as shared_state
from agent_toolkit._agents_server.antigravity_test import _install_fake_agy
from agent_toolkit._common import process_identity
from agent_toolkit._common.runtime_environment import CallerContext


def _record_acp_requests(fake: pathlib.Path, log: pathlib.Path, gate: pathlib.Path) -> None:
    source = fake.read_text(encoding="utf-8")
    loop_marker = '    params = message.get("params", {})\n'
    prompt_marker = '            if prompt == "中断する作業":\n'
    assert source.count(loop_marker) == 1 and source.count(prompt_marker) == 1
    recording = (
        f"    with open({str(log)!r}, 'a', encoding='utf-8') as recorded:\n"
        "        text = params['prompt'][0]['text'] if message['method'] == 'session/prompt' else None\n"
        "        recorded.write(json.dumps([message['method'], text], ensure_ascii=False) + '\\n')\n"
    )
    long_turn = (
        '            if prompt == "長い作業":\n'
        '                update("agent_message_chunk", content={"type": "text", "text": "途中の出力"})\n'
        "                import pathlib, time\n"
        f"                while not pathlib.Path({str(gate)!r}).exists():\n"
        "                    time.sleep(0.01)\n"
        '                update("agent_message_chunk", content={"type": "text", "text": "\\n状態: completed"})\n'
        '                emit(id=message["id"], result={"stopReason": "end_turn"})\n'
        "                continue\n"
    )
    cancel_marker = "                cancel = json.loads(sys.stdin.readline())\n"
    assert source.count(cancel_marker) == 1
    cancel_recording = (
        f"                with open({str(log)!r}, 'a', encoding='utf-8') as recorded:\n"
        "                    recorded.write(json.dumps([cancel['method'], None]) + '\\n')\n"
    )
    fake.write_text(
        source.replace(loop_marker, loop_marker + recording)
        .replace(prompt_marker, long_turn + prompt_marker)
        .replace(cancel_marker, cancel_marker + cancel_recording),
        encoding="utf-8",
    )


def _requests(log: pathlib.Path) -> list[list[str | None]]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


@pytest.mark.asyncio
async def test_reply_to_an_interrupted_turn_preserves_the_previous_turn(tmp_path, monkeypatch):
    _install_fake_agy(tmp_path, monkeypatch)
    async with antigravity.AntigravityManager() as backend:
        session = await backend.start("中断する作業", str(tmp_path))
        async with asyncio.timeout(10):
            while not session.model_output_observed:
                await asyncio.sleep(0.01)
            await backend.interrupt(session)
            while not session.terminal:
                await asyncio.sleep(0.01)
            assert session.status == "interrupted" and session.agent_message == "途中の出力"
            result = await backend.send_message(session, "次の作業")
            assert result["delivery"] == "reply_started"
            previous = result["previous_result"]
            assert previous["status"] == "interrupted" and previous["agent_message"] == "途中の出力"
            while not session.terminal:
                await asyncio.sleep(0.01)
        assert session.turn_seq == 2 and session.session_id == "conv-1"
        assert session.agent_message.endswith("次の作業")
        assert session.context_tokens == 100 and session.context_window == 8192


@pytest.mark.asyncio
async def test_reply_to_a_running_turn_is_held_until_the_turn_ends(tmp_path, monkeypatch):
    fake = _install_fake_agy(tmp_path, monkeypatch)
    log, gate = tmp_path / "requests.jsonl", tmp_path / "finish"
    _record_acp_requests(fake, log, gate)
    retained: list[tuple[int, str, str]] = []
    async with antigravity.AntigravityManager() as backend:

        async def retain(session: shared_state.SessionState) -> None:
            retained.append((session.turn_seq, session.status, session.agent_message))

        backend.before_held_reply = retain
        session = await backend.start("長い作業", str(tmp_path))
        async with asyncio.timeout(10):
            while not session.model_output_observed:
                await asyncio.sleep(0.01)
            first = await backend.send_message(session, "追送1")
            second = await backend.send_message(session, "追送2")
            assert (first["delivery"], second["delivery"]) == ("queued", "queued")
            assert not session.terminal and session.turn_seq == 1
            gate.touch()
            while not (session.terminal and session.turn_seq == 2):
                await asyncio.sleep(0.01)
    methods = [method for method, _text in _requests(log)]
    prompts = [text for method, text in _requests(log) if method == "session/prompt"]
    assert "session/cancel" not in methods
    assert prompts == ["長い作業", "追送1\n\n追送2"]
    assert retained == [(1, "completed", "途中の出力\n状態: completed")]
    assert session.status == "completed" and session.agent_message.endswith("追送1\n\n追送2"[-20:])


@pytest.mark.asyncio
async def test_held_reply_that_cannot_start_is_reported_on_the_session(tmp_path, monkeypatch):
    fake = _install_fake_agy(tmp_path, monkeypatch)
    log, gate = tmp_path / "requests.jsonl", tmp_path / "finish"
    _record_acp_requests(fake, log, gate)
    async with antigravity.AntigravityManager() as backend:

        async def refuse(_session: shared_state.SessionState, _prompt: str) -> dict[str, Any]:
            raise RuntimeError("起動できない")

        session = await backend.start("長い作業", str(tmp_path))
        async with asyncio.timeout(10):
            while not session.model_output_observed:
                await asyncio.sleep(0.01)
            assert (await backend.send_message(session, "追送"))["delivery"] == "queued"
            monkeypatch.setattr(backend, "_send_now", refuse)
            gate.touch()
            while not (isinstance(session.error, dict) and "heldRepliesNotDelivered" in session.error):
                await asyncio.sleep(0.01)
    assert session.error["heldRepliesNotDelivered"] == 1
    assert "再送" in session.error["nextAction"]
    assert session.turn_seq == 1 and session.status == "completed"


@pytest.mark.asyncio
async def test_kill_ends_the_running_turn_and_the_held_reply_starts_next(tmp_path, monkeypatch):
    fake = _install_fake_agy(tmp_path, monkeypatch)
    log = tmp_path / "requests.jsonl"
    _record_acp_requests(fake, log, tmp_path / "unused")
    retained: list[tuple[int, str, str]] = []
    async with antigravity.AntigravityManager() as backend:

        async def retain(session: shared_state.SessionState) -> None:
            retained.append((session.turn_seq, session.status, session.agent_message))

        backend.before_held_reply = retain
        session = await backend.start("中断する作業", str(tmp_path))
        async with asyncio.timeout(10):
            while not session.model_output_observed:
                await asyncio.sleep(0.01)
            assert (await backend.send_message(session, "追送"))["delivery"] == "queued"
            await asyncio.sleep(0.2)
            assert not session.terminal
            assert "session/cancel" not in [method for method, _text in _requests(log)]
            await backend.interrupt(session)
            while not (session.terminal and session.turn_seq == 2):
                await asyncio.sleep(0.01)
    methods = [method for method, _text in _requests(log)]
    prompts = [text for method, text in _requests(log) if method == "session/prompt"]
    assert methods.count("session/cancel") == 1
    assert prompts == ["中断する作業", "追送"]
    assert retained == [(1, "interrupted", "途中の出力")]
    assert session.status == "completed" and session.agent_message.endswith("追送")


@pytest.mark.asyncio
async def test_kill_distinguishes_acp_cancel_delivery_from_terminal_result(tmp_path, monkeypatch):
    fake = _install_fake_agy(tmp_path, monkeypatch)
    signal = tmp_path / "received"
    finish = tmp_path / "finish"
    marker = '                emit(id=message["id"], result={"stopReason": "cancelled"})'
    source = fake.read_text(encoding="utf-8")
    assert source.count(marker) == 1
    fake.write_text(
        source.replace(
            marker,
            indent(
                f"import pathlib, time\n"
                f"pathlib.Path({str(signal)!r}).touch()\n"
                f"while not pathlib.Path({str(finish)!r}).exists():\n    time.sleep(0.01)\n",
                " " * 16,
            )
            + marker,
        ),
        encoding="utf-8",
    )
    async with server_manager.AgentsServerManager() as manager:
        backend = manager._backend("agy")
        session = await backend.start("中断する作業", str(tmp_path))
        async with asyncio.timeout(10):
            while not session.model_output_observed:
                await asyncio.sleep(0.01)
            with pytest.raises(TimeoutError, match="delivered but the turn did not terminate"):
                await manager.kill(session.session_id, timeout=0.3)
            while not signal.exists():
                await asyncio.sleep(0.01)
            assert not session.terminal
            assert (await manager.send_message(session.session_id, "次の作業"))["delivery"] == "queued"
            assert session.turn_seq == 1
            finish.touch()
            while not (session.terminal and session.turn_seq == 2):
                await asyncio.sleep(0.01)
        assert "次の作業" in session.agent_message


@pytest.mark.asyncio
async def test_disconnected_conversation_is_not_retired_while_held_replies_wait(tmp_path, monkeypatch):
    fake = _install_fake_agy(tmp_path, monkeypatch)
    log, gate = tmp_path / "requests.jsonl", tmp_path / "finish"
    _record_acp_requests(fake, log, gate)
    managers = service_context.ServiceManagers(state_root=tmp_path)
    key = "cli-parent-1"
    try:
        conversation = service_context.Conversation(server_manager.AgentsServerManager(), CallerContext({}, tmp_path))
        managers.conversations[key] = conversation
        # 親CLIが既に終了し、MCP接続も空になった状態を再現する。  # pyfltr: allow-comment
        conversation.hosts[999999] = process_identity.ProcessIdentity(pid=999999, create_time=1.0)
        backend = conversation.manager._backend("agy")
        assert isinstance(backend, antigravity.AntigravityManager)
        before_delivery = asyncio.Event()
        allow_delivery = asyncio.Event()

        async def hold_before_delivery(current: shared_state.SessionState) -> None:
            assert current.terminal and current.turn_seq == 1
            assert conversation.manager.has_held_replies(current.session_id)
            before_delivery.set()
            await allow_delivery.wait()

        backend.before_held_reply = hold_before_delivery
        session = await backend.start("長い作業", str(tmp_path))
        async with asyncio.timeout(10):
            while not session.model_output_observed:
                await asyncio.sleep(0.01)
            first = await conversation.manager.send_message(session.session_id, "追送A", delivery_id="held-a")
            second = await conversation.manager.send_message(session.session_id, "追送B", delivery_id="held-b")
            assert (first["delivery"], second["delivery"]) == ("queued", "queued")
            assert conversation.manager.has_held_replies(session.session_id)
            assert managers.holds_work(conversation)
            gate.touch()
            await before_delivery.wait()
            # 先行turn完了後・預かり配送開始前に会話回収が実行されても、預かりが残る間は回収されない。  # pyfltr: allow-comment
            await managers.close_conversation(key, disconnected_only=True)
            assert key in managers.conversations
            allow_delivery.set()
            while not (session.terminal and session.turn_seq == 2):
                await asyncio.sleep(0.01)
        assert not conversation.manager.has_held_replies(session.session_id)
        prompts = [text for method, text in _requests(log) if method == "session/prompt"]
        assert len(prompts) == 2
        assert prompts[1] is not None and "追送A" in prompts[1] and "追送B" in prompts[1]
        assert session.status == "completed"
        await managers.close_conversation(key)
        for delivery_id in ("held-a", "held-b"):
            receipt = conversation.manager._deliveries().receipt(session.session_id, delivery_id)
            assert receipt is not None and receipt["mark"] == "accepted"
        assert session.error is None
    finally:
        await managers.close_conversation(key)


@pytest.mark.asyncio
async def test_held_replies_record_not_delivered_on_cancel(tmp_path, monkeypatch):
    fake = _install_fake_agy(tmp_path, monkeypatch)
    log, gate = tmp_path / "requests.jsonl", tmp_path / "finish"
    _record_acp_requests(fake, log, gate)
    manager = server_manager.AgentsServerManager()
    backend = manager._backend("agy")
    session = await backend.start("長い作業", str(tmp_path))
    async with asyncio.timeout(10):
        while not session.model_output_observed:
            await asyncio.sleep(0.01)
        result = await manager.send_message(session.session_id, "取消される追送", delivery_id="cancel-1")
        assert result["delivery"] == "queued"
        assert manager._deliveries().known(session.session_id, "cancel-1") == "accepted"
        await manager.close()
    receipt = manager._deliveries().receipt(session.session_id, "cancel-1")
    assert receipt is not None
    assert receipt["mark"] == "not_delivered"
    assert receipt["stage"] == "held_cancelled"
    assert "取り消された" in receipt["reason"]
    assert isinstance(session.error, dict) and session.error["heldRepliesNotDelivered"] == 1
    assert manager._deliveries().reserve(session.session_id, "cancel-1") is None


@pytest.mark.asyncio
async def test_held_replies_record_not_delivered_on_session_release(tmp_path, monkeypatch):
    fake = _install_fake_agy(tmp_path, monkeypatch)
    log, gate = tmp_path / "requests.jsonl", tmp_path / "finish"
    _record_acp_requests(fake, log, gate)
    async with server_manager.AgentsServerManager() as manager:
        backend = manager._backend("agy")
        session = await backend.start("長い作業", str(tmp_path))
        async with asyncio.timeout(10):
            while not session.model_output_observed:
                await asyncio.sleep(0.01)
            result = await manager.send_message(session.session_id, "解放される追送", delivery_id="release-1")
            assert result["delivery"] == "queued"
            manager.sessions.pop(session.session_id, None)
            gate.touch()
            while manager.has_held_replies(session.session_id):
                await asyncio.sleep(0.01)
        receipt = manager._deliveries().receipt(session.session_id, "release-1")
        assert receipt is not None
        assert receipt["mark"] == "not_delivered"
        assert receipt["stage"] == "held_session_released"
        assert "解放された" in receipt["reason"]
        assert isinstance(session.error, dict) and session.error["heldRepliesNotDelivered"] == 1
        assert manager._deliveries().reserve(session.session_id, "release-1") is None
