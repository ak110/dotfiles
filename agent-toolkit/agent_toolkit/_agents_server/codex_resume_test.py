"""Codexのresumeを検証する。"""

from __future__ import annotations

import asyncio
import os
import pathlib
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import codex as subject
from agent_toolkit._agents_server import codex_resume_state, notice_inbox, plugin_root, state
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.notify import send_notification
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._common import inherited_venv, startup_features, state_paths, task_documents
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.agents_server_support import (
    BlockingResumeCodexClient,
    CompletingInterruptClient,
    FakeCodexClient,
    HoldingTurnStartClient,
    InterruptErrorClient,
    LostTurnStartClient,
    NaturallyCompletingTurnStartClient,
    SteerRaceClient,
    _actionable_message,
    _assert_no_forbidden_keys,
    _complete,
    _pending_codex_manager,
    _start_blocked_codex_resume,
    _without_root,
    install_backend,
)
from agent_toolkit._testing.helpers import delivery_payload

# backendの内部境界を直接検証する。
# pylint: disable=protected-access

pytestmark = pytest.mark.usefixtures("codex_stable_plugin_roots")


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("environment_owner", [None, "environment-root"])
async def test_manager_root_connects_codex_start_resume_and_notification(
    environment_owner: str | None, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    for name in (
        "AGENT_TOOLKIT_OWNER_SESSION",
        "CLAUDE_CODE_SESSION_ID",
        "CODEX_THREAD_ID",
        "AGENT_TOOLKIT_STATUS_HOST_SESSION",
    ):
        monkeypatch.delenv(name, raising=False)
    if environment_owner is not None:
        monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", environment_owner)
        monkeypatch.setenv("CODEX_THREAD_ID", "host-thread")
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    async with server_manager.AgentsServerManager() as manager, server_manager.AgentsServerManager() as other:
        assert manager._status_writer is not None
        assert other._status_writer is not None
        root = manager._status_writer.root_session_id
        if environment_owner is None:
            assert root != other._status_writer.root_session_id
        else:
            assert root == environment_owner
        client = FakeCodexClient()
        backend = manager._backend("codex")
        monkeypatch.setattr(backend, "_ensure_client", AsyncMock(return_value=client))
        try:
            session = await backend.start("調査", str(tmp_path))
            await backend.resume("resumed-thread", state.ResumePrompt("続行"), str(tmp_path))
            session.announced = True
            manager._status_writer.activate()
            configs = [params["config"] for method, params in client.requests if method in {"thread/start", "thread/resume"}]
            assert len(configs) == 2
            parent_environment = dict(os.environ)
            inherited_venv.strip_inherited_venv(parent_environment)
            for config in configs:
                assert config["mcp_servers"]["agents_server"]["env"]["AGENT_TOOLKIT_OWNER_SESSION"] == root
                assert config["mcp_servers"]["agents_server"]["env_vars"] == list(
                    subject.mcp_environment.runtime_environment_variable_names(parent_environment)
                )
            environment = {**configs[0]["mcp_servers"]["agents_server"]["env"], "CODEX_THREAD_ID": session.session_id}
            assert send_notification("途中の観測", environment=environment, state_root=tmp_path) == 0
            response = await manager.wait()
            assert response["session_id"] == session.session_id
            assert response["status"] == "starting"
            assert "途中の観測" in response["notices"][0]["body"]
            assert f"delegate:{session.session_id}" in response["notices"][0]["body"]
            assert not notice_inbox.take_notices(
                root,
                session.session_id,
                state_root=tmp_path,
                recipient_session_id=manager._status_writer.launcher_session_id(),
                owner_status_file=manager._status_writer.path.name,
            )
            if environment_owner is None:
                assert not notice_inbox.take_notices(
                    other._status_writer.root_session_id,
                    session.session_id,
                    state_root=tmp_path,
                    recipient_session_id=other._status_writer.launcher_session_id(),
                    owner_status_file=other._status_writer.path.name,
                )
        finally:
            await manager.close()
            await other.close()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_concurrent_kills_preserve_shared_request_when_turn_completes_before_lock_handoff(
    tmp_path: pathlib.Path,
) -> None:
    """ロック待ち中にturnが終了しても並行killは要求済み状態を共有する。"""
    async with (
        server_manager.AgentsServerManager() as manager,
        subject.AppServerManager(manager.sessions, manager._condition) as backend,
    ):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
        manager.sessions[session.session_id] = session
        backend._clients[session.session_id] = cast(Any, CompletingInterruptClient(backend, session))
        install_backend(manager, "codex", backend)

        async with session.turn_control_lock:
            first_task = asyncio.create_task(manager.kill(session.session_id, timeout=1))
            await asyncio.sleep(0)
            second_task = asyncio.create_task(manager.kill(session.session_id, timeout=1))
            await asyncio.sleep(0)

        first, second = await asyncio.gather(first_task, second_task)

        assert first["kill_requested"] is True
        assert second["kill_requested"] is True
        assert session.status == "interrupted"


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_codex_turn_start_response_loss_remains_running_until_completion(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    async with subject.AppServerManager() as manager:
        client = LostTurnStartClient()

        async def ensure_client(*_args: Any, **_kwargs: Any) -> LostTurnStartClient:
            return client

        monkeypatch.setattr(manager, "_ensure_client", ensure_client)
        session = await manager.start("調査", str(tmp_path))
        assert session.status == "running"
        assert session.turn_start_ambiguous is True
        session.agent_message = "状態: completed"
        await manager._handle_notification(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": session.session_id,
                    "turn": {"id": "turn-lost", "status": "completed", "error": None},
                },
            }
        )
        assert session.result_available is True


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("stale_role", [None, "phase", "candidate", "precompact"])
async def test_codex_steer_rejection_waits_for_terminal_race_then_replies(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    stale_role: str | None,
) -> None:
    async with subject.AppServerManager(root_session_id="owner" if stale_role == "precompact" else None) as manager:
        client = SteerRaceClient()

        async def ensure_client(*_args: Any, **_kwargs: Any) -> SteerRaceClient:
            return client

        monkeypatch.setattr(manager, "_ensure_client", ensure_client)
        session = await manager.start("調査", str(tmp_path))
        if stale_role in {"phase", "candidate"}:
            role = task_documents.find_role_document(plugin_root.SERVER_PLUGIN_ROOT, "repository-process.subagent.md")
            assert role is not None
            session.prompt = task_documents.task_prompt_header(role)
            session.model_type = "orchestrate" if stale_role == "phase" else "execute"
            session.model = "previous"
            session.effort = "medium"
            monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:configured/high")
        send_task = asyncio.create_task(manager.send_message(session, "続行"))
        await client.steer_called.wait()
        assert send_task.done() is False
        if stale_role == "precompact":
            session.codex_precompact_turn_id = session.turn_id
        session.agent_message = "状態: completed"
        await manager._handle_notification(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": session.session_id,
                    "turn": {
                        "id": session.turn_id,
                        "status": "interrupted" if stale_role == "precompact" else "completed",
                        "error": None,
                    },
                },
            }
        )
        if stale_role == "precompact":
            with pytest.raises(ActionableError, match="自動圧縮") as raised:
                await send_task
            assert "handoff_from" in _actionable_message(raised.value)
            with pytest.raises(ActionableError, match="自動圧縮"):
                await manager.send_message(session, "終端へ追送")
            assert session.turn_seq == 1
            methods = [method for method, _ in client.requests]
            assert methods.count("turn/start") == 1
            assert "thread/resume" not in methods
            return
        if stale_role:
            with pytest.raises(ActionableError, match="orchestrate.*execute|現行の工程executeの候補に含まれない"):
                await send_task
            assert session.status == "completed"
            assert [method for method, _ in client.requests].count("turn/start") == 1
            assert [method for method, _ in client.requests].count("thread/resume") == 0
            return
        response = await send_task
        assert response["delivery"] == "reply_started"
        assert [method for method, _ in client.requests].count("thread/resume") == 1


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_expired_precompact_handoff_does_not_reopen_same_codex_thread(tmp_path: pathlib.Path) -> None:
    async with server_manager.AgentsServerManager() as manager:
        saved = state.SessionResumeState(
            "thread-saved",
            str(tmp_path),
            "model",
            "high",
            "codex",
            status="failed",
            terminal_error='{"codexErrorInfo": "' + codex_resume_state.PRECOMPACT_HANDOFF + '"}',
        )
        manager.expired_sessions[saved.session_id] = saved
        with pytest.raises(ActionableError, match="自動圧縮") as raised:
            await manager.send_message(saved.session_id, "再開")
        assert "handoff_from" in _actionable_message(raised.value)
        assert manager.expired_sessions[saved.session_id] is saved
        assert saved.session_id not in manager.sessions and saved.session_id not in manager._pending_resumes


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("notification_first", [False, True])
async def test_resume_waits_for_thread_close_after_unsubscribe(
    monkeypatch: pytest.MonkeyPatch, notification_first: bool
) -> None:
    async with subject.AppServerManager() as backend:
        client = FakeCodexClient()
        closed_notice = {"method": "thread/closed", "params": {"threadId": "thread-1"}}
        rejected = asyncio.Event()
        attempts = 0

        async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
            nonlocal attempts
            assert method == "thread/resume" and params == {
                "threadId": "thread-1",
                "baseInstructions": subject.base_instructions(),
            }
            attempts += 1
            if attempts == 1:
                if notification_first:
                    await backend._handle_notification(closed_notice)
                rejected.set()
                raise subject.JsonRpcResponseError(
                    method, -32600, "thread thread-1 is closing; retry thread/resume after the thread is closed"
                )
            return {"thread": {"id": "thread-1"}}

        monkeypatch.setattr(client, "request", request)
        task = asyncio.create_task(backend._request_thread_resume(client, {"threadId": "thread-1"}))
        try:
            await asyncio.wait_for(rejected.wait(), timeout=1)
            if not notification_first:
                await backend._handle_notification({"method": "thread/closed", "params": {"threadId": "other"}})
                assert not task.done() and attempts == 1
                await backend._handle_notification(closed_notice)
            assert await asyncio.wait_for(task, timeout=1) == {"thread": {"id": "thread-1"}}
            assert attempts == 2
            assert not backend._resume_close_events
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_resume_close_wait_preserves_initialization_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """閉鎖通知が届かなければ初期化上限で終了し、再送と待機登録を残さない。"""
    async with subject.AppServerManager() as backend:
        client = FakeCodexClient()
        request = AsyncMock(
            side_effect=subject.JsonRpcResponseError(
                "thread/resume", -32600, "thread thread-1 is closing; retry thread/resume after the thread is closed"
            )
        )
        monkeypatch.setattr(client, "request", request)
        monkeypatch.setattr(subject.shared_state, "SESSION_INITIALIZATION_TIMEOUT", 0.2)
        with pytest.raises(TimeoutError):
            await backend._request_thread_resume(client, {"threadId": "thread-1"})
        assert request.await_count == 1
        assert not backend._resume_close_events


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_codex_interrupt_response_error_is_recorded_on_target_turn(tmp_path: pathlib.Path) -> None:
    async with subject.AppServerManager() as manager:
        client = InterruptErrorClient()
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
        manager.sessions[session.session_id] = session
        manager._clients[session.session_id] = cast(Any, client)

        await manager._interrupt(session.session_id, session.turn_id, client)

        assert session.error == {"message": "turn/interrupt: interrupt rejected"}
        assert session.protocol_warnings == ["turn/interrupt failed: turn/interrupt: interrupt rejected"]


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_codex_backend_send_supports_terminal_reply_without_result_flag(tmp_path: pathlib.Path) -> None:
    """Codexの終了後のreplyは結果回収フラグなしで開始できる。"""
    async with subject.AppServerManager() as manager:
        client = FakeCodexClient()
        session = state.SessionState("thread-codex", str(tmp_path), engine="codex")
        session.turn_id = "turn-old"
        _complete(session, message="Codex結果")
        manager.sessions[session.session_id] = session
        manager._clients[session.session_id] = cast(Any, client)
        response = await manager.send_message(session, "続行")
        assert response["delivery"] == "reply_started"
        assert response["status"] == "running"
        assert response["previous_result"]["agent_message"] == "Codex結果"
        _assert_no_forbidden_keys(response)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("delivered", [False, True])
async def test_reply_resume_error_does_not_replace_old_turn(tmp_path, monkeypatch, delivered):
    async with subject.AppServerManager() as manager:
        client = FakeCodexClient()
        session = state.SessionState("thread-codex", str(tmp_path), engine="codex")
        session.turn_id = "turn-old"
        _complete(session, message="Codex結果")
        session.result_delivered = delivered
        previous_seq = session.turn_seq
        manager.sessions[session.session_id] = session
        manager._clients[session.session_id] = cast(Any, client)
        monkeypatch.setattr(manager, "_resume_thread", AsyncMock(side_effect=OSError("接続失敗")))

        response = await manager.send_message(session, "続行")
        assert response["delivery"] == "reply_failed"
        assert response["previous_result"] == {}
        assert session.status == "completed" and session.turn_seq == previous_seq
        assert session.agent_message == "Codex結果" and session.result_delivered is delivered
        assert not any(method == "turn/start" for method, _ in client.requests)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_wait_sees_reply_initialization_after_old_result_delivered(tmp_path, monkeypatch):
    async with (
        server_manager.AgentsServerManager(status_writer=None) as manager,
        subject.AppServerManager(manager.sessions, manager._condition) as backend,
    ):
        install_backend(manager, "codex", backend)
        session = state.SessionState("thread-codex", str(tmp_path), engine="codex")
        session.turn_id = "turn-old"
        _complete(session)
        session.result_delivered = True
        manager.sessions[session.session_id] = session
        backend._clients[session.session_id] = cast(Any, FakeCodexClient())
        entered, resume = asyncio.Event(), asyncio.Event()

        async def resume_thread(*_args: Any) -> None:
            entered.set()
            await resume.wait()

        monkeypatch.setattr(backend, "_resume_thread", resume_thread)
        monkeypatch.setattr(manager, "_resolve_wait_timeout", AsyncMock(return_value=0))
        reply = asyncio.create_task(backend.send_message(session, "続行"))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert (await manager.wait())["status"] == "running"
        finally:
            resume.set()
            await asyncio.wait_for(reply, 2)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_shared_manager_integrates_codex_start_and_send_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """共有MCP層から実Codexバックエンドの開始と継続入力を通す。"""
    async with (
        server_manager.AgentsServerManager(status_writer=None) as manager,
        subject.AppServerManager(manager.sessions, manager._condition) as backend,
    ):
        client = FakeCodexClient()

        async def ensure_client(*_args: Any, **_kwargs: Any) -> FakeCodexClient:
            return client

        monkeypatch.setattr(backend, "_ensure_client", ensure_client)
        install_backend(manager, "codex", backend)
        monkeypatch.setattr(
            _atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: [("codex", "gpt-test", "high")]
        )
        response = await manager.start("plan", "調査", str(tmp_path))
        assert response == {
            "session_id": "thread-codex",
            "engine": "codex",
            "status": "running",
            "model_type": "plan",
            "model": "gpt-test",
            "effort": "high",
            "fast_mode": False,
            "label": "delegate",
            "launch_preference": {
                "preferred": {"engine": "codex", "model": "gpt-test", "effort": "high"},
                "reason": "preferred",
            },
        }
        steered = await manager.send_message("thread-codex", "追加指示")
        assert steered == {"delivery": "steered", "label": "delegate"}
        assert manager.sessions["thread-codex"].turn_seq == 1
        assert client.requests[-1][0] == "turn/steer"
        killed = await manager.kill("thread-codex", timeout=0)
        assert killed["kill_requested"] is True
        assert client.requests[-1][0] == "turn/interrupt"
        with pytest.raises(ValueError, match="being interrupted") as raised:
            await manager.send_message("thread-codex", "競合入力")
        assert "atk agents wait" in _actionable_message(raised.value)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_shared_manager_send_message_resumes_expired_codex_thread(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """共有MCP層のstartが保存済みCodex threadを再開する。"""
    async with (
        server_manager.AgentsServerManager() as manager,
        subject.AppServerManager(manager.sessions, manager._condition) as backend,
    ):
        client = FakeCodexClient()

        async def ensure_client(*_args: Any, **_kwargs: Any) -> FakeCodexClient:
            return client

        monkeypatch.setattr(backend, "_ensure_client", ensure_client)
        install_backend(manager, "codex", backend)

        manager.expired_sessions["thread-saved"] = state.SessionResumeState(
            session_id="thread-saved",
            cwd=str(tmp_path),
            model="gpt-test",
            effort="high",
            engine="codex",
        )
        response = await manager.send_message("thread-saved", "続行")

        assert _without_root(response) == {"delivery": "reply_started", "label": ""}
        assert next((method, params) for method, params in client.requests if method == "thread/resume") == (
            "thread/resume",
            {
                "threadId": "thread-saved",
                "baseInstructions": subject.base_instructions(),
                "cwd": str(tmp_path),
                "approvalPolicy": "never",
                "sandbox": "danger-full-access",
                "serviceTier": "default",
                "model": "gpt-test",
                "modelProvider": "openai",
                "config": {
                    "bypass_hook_trust": True,
                    "features": {
                        "context_management": {"experimental_mode": False},
                        **dict.fromkeys(startup_features.CODEX_DISABLED, False),
                    },
                },
                "developerInstructions": subject._developer_instructions("delegate"),  # noqa: SLF001
            },
        )
        assert client.requests[-1][0] == "turn/start"


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_codex_resume_timeout_drops_prompt_without_duplicate_resume(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Codex再開のtimeout後に旧promptを配送せず、後続入力で再開を重複させない。"""
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_FAST_MODE", "false")
    async with (
        server_manager.AgentsServerManager() as manager,
        subject.AppServerManager(manager.sessions, manager._condition) as backend,
    ):
        client = BlockingResumeCodexClient()

        async def ensure_client(*_args: Any, **_kwargs: Any) -> BlockingResumeCodexClient:
            return client

        monkeypatch.setattr(backend, "_ensure_client", ensure_client)
        install_backend(manager, "codex", backend)
        session_id = "thread-pending"
        manager.expired_sessions[session_id] = state.SessionResumeState(
            session_id=session_id,
            cwd=str(tmp_path),
            model=None,
            effort=None,
            engine="codex",
        )

        try:
            send_timeout = 42.0
            timeout = asyncio.timeout
            boundary = timeout(None)

            async def expire_after_resume() -> None:
                await asyncio.wait_for(client.resume_started.wait(), timeout=5)
                boundary.reschedule(asyncio.get_running_loop().time())

            with monkeypatch.context() as deadline:
                deadline.setattr(asyncio, "timeout", lambda seconds: boundary if seconds == send_timeout else timeout(seconds))
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(expire_after_resume())
                    with pytest.raises(TimeoutError, match="send_message timed out: thread-pending"):
                        await manager.send_message(session_id, "再開指示", timeout=send_timeout)

            response = await manager.wait()
            assert set(response) == {"session_id", "status", "progress", "elapsed_seconds"}
            assert response["status"] == "running"
            assert response["progress"] == ""
            assert isinstance(response["elapsed_seconds"], int)
            assert response["elapsed_seconds"] >= 0
            assert session_id not in manager.expired_sessions

            client.release_resume.set()
            await asyncio.wait_for(client.resume_finished.wait(), timeout=5)
            assert [method for method, _params in client.requests] == ["config/read", "thread/read", "thread/resume"]
            response = await manager.send_message(session_id, "後続指示", timeout=1)

            assert response["delivery"] == "reply_started"
            assert [method for method, _params in client.requests].count("thread/resume") == 1
            turn_starts = [params for method, params in client.requests if method == "turn/start"]
            delivered = [item["text"] for params in turn_starts for item in params["input"]]
            assert [delivery_payload(value) for value in delivered] == ["後続指示"]
        finally:
            client.release_resume.set()
            await manager.close()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_id",
    ["3468feae-b2bf-4d67-ac55-3c40207e8b5b", "thread-pending"],
)
async def test_codex_kill_interrupts_turn_with_pending_start_response(
    session_id: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_FAST_MODE", "false")
    async with _pending_codex_manager(monkeypatch, HoldingTurnStartClient) as (manager, backend, client):
        manager.expired_sessions[session_id] = state.SessionResumeState(
            session_id=session_id,
            cwd=str(tmp_path),
            model=None,
            effort=None,
            engine="codex",
        )

        await _start_blocked_codex_resume(manager, client, session_id)

        response = await manager.kill(session_id, timeout=1)

        assert response["status"] == "interrupted"
        assert response["kill_requested"] is True
        if archive := backend._archive_tasks.get(session_id):
            await archive
        assert [method for method, _params in client.requests] == [
            "config/read",
            "thread/read",
            "thread/resume",
            "turn/start",
            "turn/interrupt",
            "thread/archive",
        ]
        assert client.active_turn is False
        assert not manager._pending_resumes
        assert not backend._background_tasks


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_id",
    ["3468feae-b2bf-4d67-ac55-3c40207e8b5b", "thread-pending"],
)
async def test_codex_kill_reports_no_request_when_pending_turn_completes_naturally(
    session_id: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_FAST_MODE", "false")
    async with _pending_codex_manager(monkeypatch, NaturallyCompletingTurnStartClient) as (manager, backend, client):
        manager.expired_sessions[session_id] = state.SessionResumeState(
            session_id=session_id,
            cwd=str(tmp_path),
            model=None,
            effort=None,
            engine="codex",
        )

        await _start_blocked_codex_resume(manager, client, session_id)
        pending = manager._pending_resumes[session_id]

        kill_task = asyncio.create_task(manager.kill(session_id, timeout=1))
        while pending.task.cancelling() == 0:
            await asyncio.sleep(0)
        await client.complete_turn(session_id)
        response = await kill_task

        assert response["status"] == "completed"
        assert response["kill_requested"] is False
        if archive := backend._archive_tasks.get(session_id):
            await archive
        assert [method for method, _params in client.requests] == [
            "config/read",
            "thread/read",
            "thread/resume",
            "turn/start",
            "thread/archive",
        ]
        assert client.active_turn is False
        assert not manager._pending_resumes
        assert not backend._background_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("unarchive_error", [None, "missing", "denied"])
async def test_archived_thread_is_restored_before_resume(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, unarchive_error: str | None
) -> None:
    thread_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    archive = tmp_path / "archived_sessions"
    archive.mkdir()
    (archive / f"rollout-2026-11-24T00-00-00-{thread_id}.jsonl").write_text("{}\n", encoding="utf-8")
    client = FakeCodexClient()
    request = client.request

    async def scripted(method: str, params: dict[str, Any]) -> dict[str, Any]:
        response = await request(method, params)
        if method == "thread/unarchive" and unarchive_error:
            message = f"no archived rollout found for thread id {thread_id}" if unarchive_error == "missing" else "denied"
            raise subject.JsonRpcResponseError(method, -32600, message)
        return response

    monkeypatch.setattr(client, "request", scripted)
    async with subject.AppServerManager() as backend:
        if unarchive_error == "denied":
            with pytest.raises(subject.AppServerError, match=f"codex unarchive {thread_id}"):
                await backend._request_thread_resume(client, {"threadId": thread_id})
            assert [method for method, _ in client.requests] == ["thread/unarchive"]
        else:
            await backend._request_thread_resume(client, {"threadId": thread_id})
            assert [method for method, _ in client.requests] == ["thread/unarchive", "thread/resume"]
