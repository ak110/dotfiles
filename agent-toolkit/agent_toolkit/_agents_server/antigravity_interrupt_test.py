import asyncio
from textwrap import indent

import pytest

from agent_toolkit._agents_server import (
    antigravity,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.antigravity_test import _install_fake_agy


@pytest.mark.asyncio
async def test_reply_to_an_interrupted_turn_preserves_the_previous_turn(tmp_path, monkeypatch):
    _install_fake_agy(tmp_path, monkeypatch)
    async with antigravity.AntigravityManager() as backend:
        session = await backend.start("中断する作業", str(tmp_path))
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
        while not session.model_output_observed:
            await asyncio.sleep(0.01)
        with pytest.raises(TimeoutError, match="delivered but the turn did not terminate"):
            await manager.kill(session.session_id, timeout=0.3)
        while not signal.exists():
            await asyncio.sleep(0.01)
        assert not session.terminal
        finish.touch()
        while not session.terminal:
            await asyncio.sleep(0.01)
        assert session.status == "interrupted"


@pytest.mark.asyncio
@pytest.mark.parametrize("force", [False, True])
async def test_kill_after_the_result_keeps_the_completed_turn(tmp_path, monkeypatch, force):
    fake = _install_fake_agy(tmp_path, monkeypatch)
    answered = tmp_path / "answered"
    with fake.open("a", encoding="utf-8") as script:
        script.write(f"import pathlib, time\npathlib.Path({str(answered)!r}).touch()\ntime.sleep(600)\n")
    async with server_manager.AgentsServerManager() as manager:
        session = await manager._backend("agy").start("完了する作業", str(tmp_path))
        while not answered.exists():
            await asyncio.sleep(0.01)
        assert not session.terminal
        killed = await manager.kill(session.session_id, force=force)
        assert killed["status"] == "completed", killed
        assert session.status == "completed" and session.agent_message.endswith("完了する作業")


@pytest.mark.asyncio
async def test_force_kill_before_the_result_interrupts_the_turn(tmp_path, monkeypatch):
    _install_fake_agy(tmp_path, monkeypatch)
    async with server_manager.AgentsServerManager() as manager:
        session = await manager._backend("agy").start("中断する作業", str(tmp_path))
        while not session.model_output_observed:
            await asyncio.sleep(0.01)
        killed = await manager.kill(session.session_id, force=True)
        assert killed["status"] == "interrupted", killed
