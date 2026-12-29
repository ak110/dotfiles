import asyncio
from textwrap import indent
from typing import Any, cast

import pytest

from agent_toolkit._agents_server import (
    antigravity,
    state,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.antigravity_test import _install_fake_agy


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ending", ["sys.exit(1)", 'emit(id=message["id"], error={"code": -1, "message": "cancelled"})'], ids=["eof", "error"]
)
async def test_acp_failure_after_cancel_is_an_interruption(tmp_path, monkeypatch, ending):
    fake = _install_fake_agy(tmp_path, monkeypatch)
    marker = 'emit(id=message["id"], result={"stopReason": "cancelled"})'
    source = fake.read_text(encoding="utf-8")
    assert source.count(marker) == 1
    fake.write_text(source.replace(marker, ending), encoding="utf-8")
    async with server_manager.AgentsServerManager() as manager:
        session = await manager._backend("agy").start("中断する作業", str(tmp_path))
        async with manager._condition:
            await manager._condition.wait_for(lambda: session.model_output_observed)
        result = await manager.kill(session.session_id, timeout=20)
        assert result["status"] == "interrupted" and session.agent_message == "途中の出力"
        assert not session.interrupt_requested and session.error is None


@pytest.mark.asyncio
async def test_failed_user_rules_release_the_api_key_process(tmp_path, monkeypatch):
    _install_fake_agy(tmp_path, monkeypatch)
    monkeypatch.setattr(antigravity.gemini, "acquire", lambda *_args: antigravity.gemini.Connection("credits", "dummy"))

    def fail() -> str:
        raise OSError("規範を読めない")

    monkeypatch.setattr(antigravity, "_user_rules", fail)
    async with antigravity.AntigravityManager() as backend:
        with pytest.raises(OSError, match="規範を読めない"):
            await backend.start("開始", str(tmp_path))
        assert not backend._api_key_processes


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
        loop = asyncio.get_running_loop()
        clock, interrupt = loop.time, backend.interrupt
        offset = 0.0

        async def deliver_then_expire(target: state.SessionState) -> None:
            nonlocal offset
            await interrupt(target)
            offset = 60.0

        with monkeypatch.context() as patch:
            patch.setattr(loop, "time", lambda: clock() + offset)
            patch.setattr(backend, "interrupt", deliver_then_expire)
            with pytest.raises(TimeoutError, match="delivered but the turn did not terminate"):
                await manager.kill(session.session_id, timeout=60)
        while not signal.exists():
            await asyncio.sleep(0.01)
        assert not session.terminal and session.interrupt_requested
        with pytest.raises(ValueError, match="being interrupted"):
            await manager.send_message(session.session_id, "割り込む追送")
        finish.touch()
        while not session.terminal:
            await asyncio.sleep(0.01)
        assert session.status == "interrupted" and not session.interrupt_requested


class _Acp:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.cancelled = 0

    async def cancel(self) -> None:
        self.cancelled += 1
        if self.error is not None:
            raise self.error


def _running(backend: antigravity.AntigravityManager, acp: _Acp) -> state.SessionState:
    session = state.SessionState(session_id="conv-1", cwd=".", engine="agy", status="running", turn_seq=1)
    state.initialize_turn(session)
    backend.sessions[session.session_id] = session
    backend._acp[session.session_id] = cast(Any, acp)
    return session


@pytest.mark.asyncio
async def test_undelivered_interrupt_can_be_requested_again():
    async with antigravity.AntigravityManager() as backend:
        session = _running(backend, _Acp(ConnectionError("closed")))
        with pytest.raises(ValueError, match="中断要求の到達を確認できない"):
            await backend.interrupt(session)
        assert not session.terminal and not session.interrupt_requested


@pytest.mark.asyncio
async def test_turn_that_ends_after_the_interrupt_request_is_not_held():
    async with antigravity.AntigravityManager() as backend:
        acp = _Acp()
        session = _running(backend, acp)
        await backend.interrupt(session)
        assert acp.cancelled == 1 and session.interrupt_requested
        session.live_child_session_ids.add("child")
        session.agent_message = "待機中: child"
        await backend.process_event(session, {"result": {"stopReason": "end_turn"}})
        assert session.terminal and not session.awaiting_auto_resume and not session.interrupt_requested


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


@pytest.mark.asyncio
async def test_rules_are_resent_when_interrupted_at_ready(monkeypatch):
    prompts = []

    class Acp:
        session_id = "existing"

        def __init__(self, _process):
            self.turn_done = asyncio.Event()

        async def open(self, *_args, **_kwargs):
            return self.session_id

        async def prompt(self, text):
            prompts.append(text)
            yield {"method": "session/update"}

        async def close_input(self):
            pass

    monkeypatch.setattr(antigravity, "AcpSession", Acp)
    monkeypatch.setattr(antigravity, "_user_rules", lambda: "更新後の規範")
    async with antigravity.AntigravityManager() as backend:

        def events():
            return backend.events(cast(Any, object()), ".", "追送", None, None, "existing", "delegate")

        interrupted = events()
        assert (await anext(interrupted))["method"] == "session/ready"
        await interrupted.aclose()
        for _ in range(2):
            async for _event in events():
                pass
    assert prompts == ["更新後の規範\n\n追送", "追送"]
