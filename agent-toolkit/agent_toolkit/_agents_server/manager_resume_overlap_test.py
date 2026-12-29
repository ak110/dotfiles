from __future__ import annotations

import asyncio
import pathlib
from typing import Any, override

import pytest

from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import resume_waits, state, state_publication, turn_state
from agent_toolkit._testing.agents_server_support import FakeBackend, _install_backend

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_FAILED = {"status": "failed", "agent_message": "", "error": {"message": "中断した"}}
_WAITING = {"status": "completed", "agent_message": "待機中: child", "error": None}
_WAITS = {
    "overload": turn_state.OverloadWait(_FAILED, 0.0),
    "usage-limit": turn_state.UsageLimitWait(_FAILED, 0.0),
    "children": turn_state.BackgroundWait(_WAITING, None),
    "contract": turn_state.ResultContractWait({**_WAITING, "agent_message": "形式の違う返却"}, "形式が違う"),
    "repeated-output": turn_state.RepeatedOutputWait(_FAILED),
    "connection": turn_state.ClaudeConnectionWait(_FAILED),
    "effort": None,
}


class _Engine(FakeBackend):
    """`agent-toolkit/agent_toolkit/_agents_server/codex_replies.py`と同じく、保留の引き取りとターンの開始を排他の中で行う。
    pyfltr: allow-comment(連動先)
    """

    def __init__(self, manager: server_manager.AgentsServerManager, engine: str) -> None:
        super().__init__(manager.sessions, engine)
        self.condition = manager._condition
        self.opening = asyncio.Event()
        self.release = asyncio.Event()

    @override
    async def send_message(self, session: state.SessionState, prompt: str) -> dict[str, Any]:
        async with session.turn_control_lock:
            resume_waits.claim_hold(session)
            if session.pending_result is not None and not resume_waits.is_observation_preserving_reply(session):
                resume_waits.finalize_pending_result(session, touch=False)
            self.opening.set()
            await self.release.wait()
            response = await super().send_message(session, prompt)
            session.record_turn_started("turn")
            return {"previous_result": {}, **response}

    @override
    async def resume(self, *args: Any, existing_session: state.SessionState | None = None, **kwargs: Any) -> state.SessionState:
        if existing_session is None:
            return await super().resume(*args, **kwargs)
        self.opening.set()
        await self.release.wait()
        existing_session.clear_hold()
        state.begin_reply(existing_session)
        return existing_session

    @override
    async def interrupt(self, session: state.SessionState) -> None:
        await super().interrupt(session)
        session.clear_hold()
        session.status = "interrupted"
        session.record_turn_completed()
        session.touch()
        async with self.condition:
            self.condition.notify_all()


def _waiting(
    manager: server_manager.AgentsServerManager, tmp_path: pathlib.Path, wait: str
) -> tuple[state.SessionState, _Engine]:
    engine = "claude" if wait == "connection" else "codex"
    backend = _Engine(manager, engine)
    _install_backend(manager, engine, backend)
    session = state.SessionState("waiting", str(tmp_path), engine=engine, turn_seq=1, turn_id="turn")
    manager.sessions[session.session_id] = session
    if (hold := _WAITS[wait]) is not None:
        session.hold_result(hold)
        if wait == "children":
            session.record_child_completion("child")
    else:
        session.status = "completed"
        session.agent_message = "終えた"
        session.reserve_effort_resume(session.turn_seq)
    session.record_turn_completed()
    session.touch()
    return session, backend


def _pause(monkeypatch: pytest.MonkeyPatch, manager: server_manager.AgentsServerManager, wait: str) -> asyncio.Event:
    """自動再開が、始めた後で排他を取る前に止まる。 pyfltr: allow-comment(判断の理由)"""
    name = "_reopen_claude" if wait == "connection" else "_send_with_resources"
    proceed = getattr(manager, name)
    reached, release = asyncio.Event(), asyncio.Event()

    async def paused(*args: Any, **kwargs: Any) -> Any:
        if turn_state.AUTO_RESUME.get() is not None:
            reached.set()
            await release.wait()
        return await proceed(*args, **kwargs)

    monkeypatch.setattr(manager, name, paused)
    monkeypatch.setattr(manager, "release_paused", release.set, raising=False)
    return reached


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", _WAITS)
@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("stage", ["before-lock", "in-lock"])
async def test_a_kill_during_an_automatic_resume_leaves_no_turn_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, wait: str, force: bool, stage: str
) -> None:
    async with server_manager.AgentsServerManager() as manager:
        session, backend = _waiting(manager, tmp_path, wait)
        archived: list[bool] = []
        monkeypatch.setattr(manager, "_schedule_archive", lambda ended: archived.append(ended.result_available))
        reached = _pause(monkeypatch, manager, wait) if stage == "before-lock" else backend.opening
        resuming = asyncio.create_task(manager._process_auto_resume())
        await reached.wait()
        assert not session.result_available

        killing = asyncio.create_task(manager.kill(session.session_id, timeout=5, force=force))
        for _ in range(20):
            await asyncio.sleep(0)
        if stage == "before-lock":
            vars(manager)["release_paused"]()
        backend.release.set()
        killed = await killing
        await resuming
        await manager._process_auto_resume()

        assert killed["kill_requested"] is True
        assert session.result_available and session.auto_resume is None
        assert force or archived == ([True] if stage == "before-lock" else []), "取り消した会話を片付けていない"
        assert session.turn_seq == (2 if stage == "in-lock" and not force else 1), "止めた後に次のターンが始まった"


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", _WAITS)
async def test_a_message_sent_before_an_automatic_resume_takes_its_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, wait: str
) -> None:
    async with server_manager.AgentsServerManager() as manager:
        session, backend = _waiting(manager, tmp_path, wait)
        backend.release.set()
        reached = _pause(monkeypatch, manager, wait)
        resuming = asyncio.create_task(manager._process_auto_resume())
        await reached.wait()

        await manager.send_message(session.session_id, "追送", timeout=5)
        vars(manager)["release_paused"]()
        await resuming

        assert session.status == "running" and session.error is None
        assert session.turn_seq == 2 and backend.send_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", _WAITS)
async def test_a_message_sent_while_an_automatic_resume_opens_the_turn_reaches_that_turn(
    tmp_path: pathlib.Path, wait: str
) -> None:
    async with server_manager.AgentsServerManager() as manager:
        session, backend = _waiting(manager, tmp_path, wait)
        resuming = asyncio.create_task(manager._process_auto_resume())
        await backend.opening.wait()
        sending = asyncio.create_task(manager.send_message(session.session_id, "追送", timeout=5))
        while not session.turn_control_lock._waiters:
            await asyncio.sleep(0.001)
        backend.release.set()

        assert (await sending)["delivery"] == "steered"
        await resuming
        assert session.status == "running" and session.turn_seq == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("superseded", [False, True])
async def test_failed_effort_resume_publishes_only_its_own_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, superseded: bool
) -> None:
    async with server_manager.AgentsServerManager() as manager:
        session, backend = _waiting(manager, tmp_path, "effort")
        ended: list[str] = []

        def record(current: state.SessionState) -> None:
            if current is session:
                ended.append(current.status)

        async def fail(current: state.SessionState, _prompt: str) -> dict[str, Any]:
            if superseded:
                state.begin_reply(current)
            return {"delivery": "reply_failed"}

        monkeypatch.setattr(backend, "send_message", fail)
        state_publication.add_terminal_listener(record)
        try:
            await manager._process_auto_resume()
        finally:
            state_publication.remove_terminal_listener(record)
        if superseded:
            assert not ended and session.status == "running" and session.error is None
        else:
            assert ended == ["failed"] and session.error["message"]


@pytest.mark.asyncio
async def test_a_child_that_ends_while_its_parent_is_resumed_is_kept_for_the_next_turn(tmp_path: pathlib.Path) -> None:
    async with server_manager.AgentsServerManager() as manager:
        session, backend = _waiting(manager, tmp_path, "children")
        resuming = asyncio.create_task(manager._process_auto_resume())
        await backend.opening.wait()
        session.record_child_completion("late-child")
        backend.release.set()
        await resuming
        assert session.status == "running" and session.terminal_child_session_ids == {"late-child"}


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", _WAITS)
@pytest.mark.parametrize("force", [False, True])
async def test_a_kill_before_an_automatic_resume_leaves_nothing_to_start(
    tmp_path: pathlib.Path, wait: str, force: bool
) -> None:
    async with server_manager.AgentsServerManager() as manager:
        session, backend = _waiting(manager, tmp_path, wait)
        backend.release.set()
        await manager.kill(session.session_id, timeout=5, force=force)
        await manager._process_auto_resume()
        assert session.turn_seq == 1 and session.result_available, "止めた後に次のターンが始まった"


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["by-itself", "by-the-kill"])
async def test_a_kill_of_a_running_turn_drops_the_resume_that_the_turn_reserved(tmp_path: pathlib.Path, ends: str) -> None:
    async with server_manager.AgentsServerManager() as manager:
        session, backend = _waiting(manager, tmp_path, "effort")
        backend.release.set()
        session.status = "running"
        session.record_turn_running()
        await session.turn_control_lock.acquire()
        killing = asyncio.create_task(manager.kill(session.session_id, timeout=5))
        while not session.turn_control_lock._waiters:
            await asyncio.sleep(0.001)
        session.reserve_effort_resume(session.turn_seq)
        if ends == "by-itself":
            session.status = "completed"
            session.record_turn_completed()
            session.touch()
        session.turn_control_lock.release()
        await killing
        session.interrupt_requested = False
        await manager._process_auto_resume()
        assert session.turn_seq == 1 and session.result_available, "止めた後に次のターンが始まった"


@pytest.mark.asyncio
async def test_claude_reopens_an_ended_conversation_under_the_turn_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    async with server_manager.AgentsServerManager() as manager:
        session = state.SessionState("ended", str(tmp_path), engine="claude", turn_seq=1, status="completed")
        session.record_turn_completed()
        manager.sessions[session.session_id] = session
        backend = manager._backend("claude")
        opening, release = asyncio.Event(), asyncio.Event()

        async def restart(*_args: Any) -> dict[str, Any]:
            opening.set()
            await release.wait()
            state.begin_reply(session)
            return {"delivery": "reply_started", "previous_result": None}

        async def interrupt(_session: state.SessionState) -> None:
            session.status = "interrupted"
            session.record_turn_completed()
            session.touch()

        monkeypatch.setattr(backend, "_restart_for_reply", restart)
        monkeypatch.setattr(backend, "interrupt", interrupt)
        sending = asyncio.create_task(backend.send_message(session, "追送"))
        await opening.wait()
        killing = asyncio.create_task(manager.kill(session.session_id, timeout=5))
        for _ in range(20):
            await asyncio.sleep(0)
        assert not killing.done(), "始め直す間に、終了済みと答えた"
        release.set()
        await sending
        assert (await killing)["kill_requested"] is True
        assert session.turn_seq == 2 and session.status == "interrupted"


@pytest.mark.asyncio
@pytest.mark.parametrize("force", [False, True])
async def test_a_kill_while_claude_reopens_for_a_child_leaves_no_turn_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, force: bool
) -> None:
    async with server_manager.AgentsServerManager() as manager:
        session = state.SessionState("parent", str(tmp_path), engine="claude", turn_seq=1, status="completed")
        session.hold_result(turn_state.BackgroundWait(_WAITING, None))
        session.record_child_completion("child")
        session.record_turn_completed()
        manager.sessions[session.session_id] = session
        backend = manager._backend("claude")
        opening, release = asyncio.Event(), asyncio.Event()
        running: list[str] = []

        async def resume(*_args: Any, **_kwargs: Any) -> state.SessionState:
            opening.set()
            await release.wait()
            session.clear_hold()
            state.begin_reply(session)
            running.append("cli")
            return session

        async def stop(_session: state.SessionState) -> None:
            running.clear()
            session.status = "interrupted"
            session.record_turn_completed()
            session.touch()

        monkeypatch.setattr(backend, "resume", resume)
        monkeypatch.setattr(backend, "interrupt", stop)
        monkeypatch.setattr(backend, "release_session", stop if force else backend.release_session)
        await manager._process_auto_resume()
        assert session.claude_child_resume_retry_turn == 1
        resuming = asyncio.create_task(manager._process_auto_resume())
        await opening.wait()
        killing = asyncio.create_task(manager.kill(session.session_id, timeout=5, force=force))
        for _ in range(20):
            await asyncio.sleep(0)
        release.set()
        assert (await killing)["status"] == "interrupted"
        await resuming
        turn = session.turn_seq
        await manager._process_auto_resume()
        assert not running and session.turn_seq == turn and session.result_available
