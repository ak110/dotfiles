from __future__ import annotations

import asyncio
import pathlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import claude as claude_backend
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import shared_roots, state
from agent_toolkit._common import connection_limit
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import legacy_status_files, manager_conversation
from agent_toolkit._testing.agents_server_support import (
    BlockingResultClaudeClient,
    BlockingResumeBackend,
    BlockingResumeClaudeClient,
    ConcurrentOwnerGoneBackend,
    FakeClaudeClient,
    ResultMessage,
    SystemMessage,
    _blocking_resume_claude_manager,
    _complete,
    install_backend,
)
from agent_toolkit._testing.helpers import delivery_payload

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_pending_resume_does_not_block_another_session(tmp_path: pathlib.Path) -> None:
    async with server_manager.AgentsServerManager() as manager:
        backend = BlockingResumeBackend(manager.sessions, "claude")
        install_backend(manager, "claude", backend)
        expired = state.SessionState("claude-expired", str(tmp_path), engine="claude")
        active = state.SessionState("claude-active", str(tmp_path), engine="claude")
        _complete(expired)
        manager.expired_sessions[expired.session_id] = state.SessionResumeState.from_session(expired)
        manager.sessions[active.session_id] = active

        pending = asyncio.create_task(manager.send_message(expired.session_id, "再開"))
        try:
            await backend.resume_started.wait()
            reply = await manager.send_message(active.session_id, "割り込み", timeout=2)
            assert reply["delivery"] == "steered"
            assert backend.send_calls == 1 and not backend.resume_finished.is_set()
        finally:
            backend.release_resume.set()
            resumed = await pending
        assert resumed["delivery"] == "reply_started"
        assert backend.resume_calls == [expired.session_id]


@pytest.mark.asyncio
async def test_concurrent_followup_takes_over_a_cancelled_resume(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with server_manager.AgentsServerManager() as manager:
        backend = BlockingResumeBackend(manager.sessions, "claude")
        install_backend(manager, "claude", backend)
        session = state.SessionState("expired", str(tmp_path), engine="claude")
        _complete(session)
        manager.expired_sessions[session.session_id] = state.SessionResumeState.from_session(session)
        first = asyncio.create_task(manager.send_message(session.session_id, "先行"))
        try:
            await backend.resume_started.wait()
            prompt = manager._pending_resumes[session.session_id].prompt
            submit = prompt.submit_or_observe

            def submit_then_cancel_first(body: str) -> tuple[int | None, asyncio.Event | None]:
                ticket, changed = submit(body)
                if changed is not None:
                    first.cancel()
                if ticket is not None:
                    backend.release_resume.set()
                return ticket, changed

            monkeypatch.setattr(prompt, "submit_or_observe", submit_then_cancel_first)
            response = await manager.send_message(session.session_id, "後続", timeout=5)
            assert response["delivery"] == "reply_started"
            assert first.cancelled() and backend.resume_calls == [session.session_id]
            assert manager.sessions[session.session_id].followup_prompts == ("後続",)
        finally:
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["kill", "kill-after-delivery", "failure"])
async def test_waiting_followup_is_delivered_after_the_earlier_resume_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    async with server_manager.AgentsServerManager() as manager:
        backend = BlockingResumeBackend(manager.sessions, "claude")
        install_backend(manager, "claude", backend)
        session = state.SessionState("expired", str(tmp_path), engine="claude")
        _complete(session)
        manager.expired_sessions[session.session_id] = state.SessionResumeState.from_session(session)
        resume = backend.resume
        fail_first = asyncio.Event()

        async def resume_or_fail(*args: Any, **kwargs: Any) -> state.SessionState:
            if backend.resume_started.is_set():
                backend.release_resume.set()
                return await resume(*args, **kwargs)
            if ending == "kill-after-delivery":
                await args[1].deliver(AsyncMock())
            backend.resume_started.set()
            await fail_first.wait()
            raise RuntimeError("先行の再開に失敗")

        monkeypatch.setattr(backend, "resume", resume_or_fail)
        first = asyncio.create_task(manager.send_message(session.session_id, "先行"))
        await backend.resume_started.wait()
        pending = manager._pending_resumes[session.session_id]
        observed = asyncio.Event()
        submit = pending.prompt.submit_or_observe

        def observe(body: str) -> tuple[int | None, asyncio.Event | None]:
            observed.set()
            return submit(body)

        monkeypatch.setattr(pending.prompt, "submit_or_observe", observe)
        second = asyncio.create_task(manager.send_message(session.session_id, "後続", timeout=5))
        await observed.wait()
        if ending.startswith("kill"):
            with pytest.raises(ActionableError, match="中断要求は未配送"):
                await manager.kill(session.session_id, timeout=1)
        else:
            # 終わりかけの再開を見た追送も、先行の失敗を受け取らない。 pyfltr: allow-comment(判断の理由)
            pending.prompt.close()
            fail_first.set()
        assert (await second)["delivery"] == "reply_started"
        with pytest.raises(RuntimeError if ending == "failure" else asyncio.CancelledError):
            await first
        assert session.session_id not in manager.expired_sessions
        assert manager.sessions[session.session_id].followup_prompts == ("後続",)


@pytest.mark.asyncio
async def test_waiting_followup_does_not_reopen_the_session_while_the_manager_closes(tmp_path: pathlib.Path) -> None:
    async with server_manager.AgentsServerManager() as manager:
        backend = BlockingResumeBackend(manager.sessions, "claude")
        install_backend(manager, "claude", backend)
        session = state.SessionState("expired", str(tmp_path), engine="claude")
        _complete(session)
        manager.expired_sessions[session.session_id] = state.SessionResumeState.from_session(session)
        first = asyncio.create_task(manager.send_message(session.session_id, "先行"))
        await backend.resume_started.wait()
        backend.resume_started.clear()
        second = asyncio.create_task(manager.send_message(session.session_id, "後続", timeout=5))
        while len(manager._active_sends[session.session_id]) < 2:
            await asyncio.sleep(0)
        await manager.close()
        with pytest.raises(ActionableError, match="未配送"):
            await second
        assert not backend.resume_started.is_set()
        await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_kill_interrupts_the_turn_started_before_resume_returns(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with server_manager.AgentsServerManager() as manager:
        backend = BlockingResumeBackend(manager.sessions, "claude")
        install_backend(manager, "claude", backend)
        session = state.SessionState("expired", str(tmp_path), engine="claude")
        _complete(session)
        backend.release_resume.set()
        resume = backend.resume

        async def hold_after_start(*args: Any, **kwargs: Any) -> state.SessionState:
            current = await resume(*args, **kwargs)
            current.record_turn_started("active")
            await asyncio.Event().wait()
            return current

        monkeypatch.setattr(backend, "resume", hold_after_start)
        pending, _ = manager._start_resume(state.SessionResumeState.from_session(session), "再開", None)
        await backend.resume_finished.wait()
        result = await manager.kill(session.session_id, timeout=0)
        assert backend.interrupt_calls == 1
        assert result["kill_requested"] and pending.task.cancelled()
        assert not manager.sessions[session.session_id].terminal


@pytest.mark.asyncio
async def test_failed_scope_check_releases_the_pending_resume(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with server_manager.AgentsServerManager() as manager:
        backend = BlockingResumeBackend(manager.sessions, "claude")
        install_backend(manager, "claude", backend)
        session = state.SessionState("expired", str(tmp_path), engine="claude")
        _complete(session)
        manager.expired_sessions[session.session_id] = state.SessionResumeState.from_session(session)
        connection_limit.bind_session(session.session_id, {connection_limit.ENV: "claude:subscription"})
        monkeypatch.setattr(connection_limit, "current", lambda: None)
        with pytest.raises(ActionableError, match="claude:subscription"):
            await manager.send_message(session.session_id, "再開")
        assert not backend.resume_started.is_set()
        monkeypatch.setattr(connection_limit, "current", lambda: connection_limit.ConnectionLimit("claude", "subscription"))
        backend.release_resume.set()
        assert (await manager.send_message(session.session_id, "やり直し"))["delivery"] == "reply_started"


@pytest.mark.asyncio
async def test_send_message_timeout_covers_resume(tmp_path: pathlib.Path) -> None:
    async with server_manager.AgentsServerManager() as manager:
        backend = BlockingResumeBackend(manager.sessions, "claude")
        install_backend(manager, "claude", backend)
        session = state.SessionState("claude-expired", str(tmp_path), engine="claude")
        _complete(session)
        manager.expired_sessions[session.session_id] = state.SessionResumeState.from_session(session)

        manager._start_resume(state.SessionResumeState.from_session(session), "準備指示", None)
        await backend.resume_started.wait()
        with pytest.raises(TimeoutError, match="send_message timed out: claude-expired"):
            await manager.send_message(session.session_id, "追加指示", timeout=0.01)

        assert not backend.resume_calls

    assert not manager._pending_resumes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_id",
    ["3468feae-b2bf-4d67-ac55-3c40207e8b5b", "claude-expired"],
)
async def test_kill_cancels_pending_resume_without_followup_message(
    session_id: str,
    tmp_path: pathlib.Path,
) -> None:
    async with server_manager.AgentsServerManager() as manager:
        backend = BlockingResumeBackend(manager.sessions, "claude")
        install_backend(manager, "claude", backend)
        session = state.SessionState(session_id, str(tmp_path), engine="claude")
        _complete(session)
        manager.expired_sessions[session.session_id] = state.SessionResumeState.from_session(session)

        manager._start_resume(state.SessionResumeState.from_session(session), "準備指示", None)
        await backend.resume_started.wait()
        with pytest.raises(TimeoutError, match=f"send_message timed out: {session_id}"):
            await manager.send_message(session.session_id, "追加指示", timeout=0.01)

        with pytest.raises(ActionableError, match="中断要求は未配送"):
            await manager.kill(session.session_id, timeout=1)

        assert session.status == "completed"
        assert not manager._pending_resumes
        assert backend.resume_finished.is_set()
        assert backend.interrupt_calls == 0


@pytest.mark.asyncio
async def test_concurrent_owner_gone_send_messages_resume_once(tmp_path: pathlib.Path) -> None:
    async with server_manager.AgentsServerManager() as manager:
        backend = ConcurrentOwnerGoneBackend(manager.sessions, "claude")
        install_backend(manager, "claude", backend)
        session = state.SessionState("claude-race", str(tmp_path), engine="claude")
        manager.sessions[session.session_id] = session
        backend.owner_gone_session = session

        first, second = await asyncio.gather(
            manager.send_message(session.session_id, "先行指示", timeout=1),
            manager.send_message(session.session_id, "後続指示", timeout=1),
        )

        assert backend.resume_calls == [session.session_id]
        assert {first["delivery"], second["delivery"]} == {"reply_started", "steered"}


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["manager-one", "manager-two"])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_each_manager_delivers_its_root_to_claude_start_and_resume(
    root: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "other-environment-root")
    writer = legacy_status_files.StatusFile({}, shared_roots.StatusFileIdentity(root, "root.json", None), state_root=tmp_path)
    async with legacy_status_files.serving(writer) as manager:
        backend = manager._backend("claude")
        options_received: list[Any] = []

        def client_factory(options: Any) -> FakeClaudeClient:
            options_received.append(options)
            return FakeClaudeClient([[SystemMessage("claude-root-test"), ResultMessage("状態: completed\n結果: 完了")]])

        monkeypatch.setattr(backend, "_client_factory", client_factory)
        session = await backend.start("新規", str(tmp_path))
        await backend.resume(session.session_id, state.ResumePrompt("再開"), str(tmp_path))
        assert len(options_received) == 2
        assert [options.env["AGENT_TOOLKIT_OWNER_SESSION"] for options in options_received] == [root, root]
        assert options_received[0].resume is None
        assert options_received[1].resume == session.session_id


@pytest.mark.asyncio
@pytest.mark.parametrize("query_started_before_timeout", [False, True])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_claude_resume_timeout_drops_prompt_without_duplicate_resume(
    query_started_before_timeout: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    client = BlockingResumeClaudeClient()
    async with _blocking_resume_claude_manager(monkeypatch, client) as (manager, _):
        session_id = "claude-pending"
        manager.expired_sessions[session_id] = state.SessionResumeState(
            session_id=session_id,
            cwd=str(tmp_path),
            model=None,
            effort=None,
            engine="claude",
        )

        pending = None
        initial_ticket = 0
        send_timeout = 0.01
        release_connect = asyncio.Event()
        connect_entered = asyncio.Event()
        send_timers: list[asyncio.Timeout] = []
        try:
            if query_started_before_timeout:
                resume_state = manager.expired_sessions[session_id]
                pending, initial_ticket = manager._start_resume(resume_state, "準備指示", None)
                await client.query_started.wait()
            else:
                send_timeout_expired_only_by_connect = 10
                send_timeout = send_timeout_expired_only_by_connect
                original_connect = client.connect
                original_timeout = asyncio.timeout

                def recording_timeout(delay: float | None) -> asyncio.Timeout:
                    timer = original_timeout(delay)
                    if delay == send_timeout_expired_only_by_connect:
                        send_timers.append(timer)
                    return timer

                async def connect_expiring_send_timeout() -> None:
                    connect_entered.set()
                    assert len(send_timers) == 1
                    send_timers[0].reschedule(asyncio.get_running_loop().time())
                    await release_connect.wait()
                    await original_connect()

                monkeypatch.setattr(asyncio, "timeout", recording_timeout)
                monkeypatch.setattr(client, "connect", connect_expiring_send_timeout)

            with pytest.raises(TimeoutError, match="send_message timed out: claude-pending"):
                await manager.send_message(session_id, "再開指示", timeout=send_timeout)

            if query_started_before_timeout:
                assert pending is not None
                pending.prompt.cancel(initial_ticket)
                await client.query_cancelled.wait()
            else:
                assert connect_entered.is_set()
                assert not client.query_started.is_set()
                release_connect.set()
                client.release_query.set()
            assert not client.queries
            response = await manager_conversation.wait(manager, once=True)
            assert response["status"] == "running"
            assert session_id not in manager.expired_sessions

            response = await manager.send_message(session_id, "後続指示", timeout=1)

            assert response["delivery"] == "reply_started"
            assert client.connect_calls == 1
            assert [delivery_payload(value) for value in client.queries] == ["後続指示"]
        finally:
            client.release_query.set()
            client.stop_stream.set()
            await manager.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_claude_kill_cleans_owned_pending_resume(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    client = BlockingResumeClaudeClient()
    async with _blocking_resume_claude_manager(monkeypatch, client) as (manager, backend):
        session_id = "claude-pending"
        manager.expired_sessions[session_id] = state.SessionResumeState(
            session_id=session_id,
            cwd=str(tmp_path),
            model=None,
            effort=None,
            engine="claude",
        )

        manager._start_resume(manager.expired_sessions[session_id], "準備指示", None)
        await client.query_started.wait()
        with pytest.raises(TimeoutError, match="send_message timed out: claude-pending"):
            await manager.send_message(session_id, "再開指示", timeout=0.01)

        assert backend._tasks
        with pytest.raises(ActionableError, match="中断要求は未配送"):
            await manager.kill(session_id, timeout=1)

        assert not manager._pending_resumes
        assert not backend._tasks
        assert client.disconnected is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_claude_pending_resume_retains_previous_result(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    client = BlockingResumeClaudeClient()
    async with _blocking_resume_claude_manager(monkeypatch, client) as (manager, _):
        session_id = "claude-pending"
        session = state.SessionState(session_id, str(tmp_path), engine="claude")
        session.status = "completed"
        session.record_turn_completed()
        session.agent_message = "前の結果"
        session.touch()
        manager.sessions[session_id] = session

        try:
            pending, initial_ticket = manager._start_resume(
                state.SessionResumeState.from_session(session),
                "準備指示",
                {"status": "completed", "agent_message": session.agent_message},
            )
            await client.query_started.wait()
            with pytest.raises(TimeoutError, match="send_message timed out: claude-pending"):
                await manager.send_message(session_id, "取り消す指示", timeout=0.01)

            pending.prompt.cancel(initial_ticket)
            await client.query_cancelled.wait()
            response = await manager.send_message(session_id, "次の指示", timeout=1)
            assert response["previous_result"]["agent_message"] == "前の結果"
            assert client.connect_calls == 1
            assert [delivery_payload(value) for value in client.queries] == ["次の指示"]
        finally:
            client.release_query.set()
            client.stop_stream.set()
            await manager.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_claude_resume_owns_saved_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    client = FakeClaudeClient([[SystemMessage("claude-saved"), ResultMessage("状態: completed\n結果: 再開結果")]])
    captured: dict[str, str | None] = {}

    def build_options(_cwd: str, _model: str | None, _effort: str | None, session_id: str | None = None, **_kwargs: Any) -> Any:
        captured["session_id"] = session_id
        return SimpleNamespace()

    async with claude_backend.ClaudeServerManager(client_factory=lambda _options: client) as manager:
        monkeypatch.setattr(claude_backend, "_build_options", build_options)
        prompt = state.ResumePrompt("続行")
        session = await manager.resume("claude-saved", prompt, str(tmp_path), "model", "high")
        while not session.result_available:
            await asyncio.sleep(0.01)
        assert captured == {"session_id": "claude-saved"}
        assert session.session_id == "claude-saved"
        assert session.agent_message == "状態: completed\n結果: 再開結果"


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_claude_resume_replaces_retained_terminal_state_while_new_turn_runs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    session_id = "claude-retained"
    client = BlockingResultClaudeClient(session_id)
    async with claude_backend.ClaudeServerManager(client_factory=lambda _options: client) as manager:
        monkeypatch.setattr(claude_backend, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
        retained = state.SessionState(session_id, str(tmp_path), engine="claude")
        _complete(retained, message="前ターンの結果")
        manager.sessions[session_id] = retained
        prompt = state.ResumePrompt("続行")
        resumed = await manager.resume(session_id, prompt, str(tmp_path))

        assert resumed is not retained
        assert manager.sessions[session_id] is resumed
        assert resumed.status == "running"
        assert resumed.agent_message == ""


@pytest.mark.asyncio
async def test_force_releases_unregistered_resume_before_waiting_for_cancellation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with server_manager.AgentsServerManager() as manager:
        backend = BlockingResumeBackend(manager.sessions, "claude")
        install_backend(manager, "claude", backend)
        session = state.SessionState("force-unregistered", str(tmp_path), engine="claude")
        _complete(session)
        previous = state.SessionResumeState.from_session(session)
        started = asyncio.Event()
        released = asyncio.Event()
        cancelled = asyncio.Event()

        async def resume(*_args, **_kwargs):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await released.wait()
                cancelled.set()
                raise

        async def release(owned: state.SessionState) -> None:
            assert owned.session_id == session.session_id
            released.set()

        monkeypatch.setattr(backend, "resume", resume)
        monkeypatch.setattr(backend, "release_session", release)
        manager.expired_sessions[session.session_id] = previous
        send = asyncio.create_task(manager.send_message(session.session_id, "再開"))
        try:
            await started.wait()
            assert session.session_id not in manager.sessions
            stopped = await manager.kill(session.session_id, force=True)
            assert stopped["status"] == "interrupted"
            assert stopped["kill_requested"]
            assert cancelled.is_set()
            assert session.session_id not in manager._pending_resumes
            with pytest.raises(ActionableError, match="強制停止"):
                await send
        finally:
            released.set()
            send.cancel()
            await asyncio.gather(send, return_exceptions=True)
