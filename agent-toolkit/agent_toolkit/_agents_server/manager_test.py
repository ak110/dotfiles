"""`_agents_server/manager.py`の振る舞いを検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
import asyncio
import contextlib
import logging
import pathlib
import threading
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import claude as claude_backend
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import mcp_tools, state
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._common import log_files, state_paths
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import FakeBackend, _complete, _manager_with_fake, install_backend

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.parametrize("outcome", ["success", "body_failure", "start_failure"])
@pytest.mark.asyncio
async def test_context_releases_resources_on_every_exit(
    outcome: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """正常終了、本文の例外、起動失敗でbackendとlistenerを回収する。  pyfltr: allow-comment"""
    closed = AsyncMock()
    monkeypatch.setattr(
        _atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("codex", "model", "high")]
    )
    expected = contextlib.nullcontext() if outcome == "success" else pytest.raises(RuntimeError, match="寿命の試験")
    manager = None
    with expected:
        async with server_manager.AgentsServerManager() as manager:
            backend = FakeBackend(manager.sessions, "codex")
            monkeypatch.setattr(backend, "close", closed)
            install_backend(manager, "codex", backend)
            if outcome == "start_failure":
                monkeypatch.setattr(backend, "start", AsyncMock(side_effect=RuntimeError("寿命の試験")))
                await manager.start("plan", "起動の確認", str(tmp_path))
            elif outcome == "body_failure":
                raise RuntimeError("寿命の試験")
    closed.assert_awaited_once()
    assert manager is not None
    assert manager._carry_over_unavailable_candidate not in state._TERMINAL_LISTENERS


@pytest.mark.asyncio
async def test_concurrent_close_shares_failure_and_retries_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """同時停止は同じ失敗を受け取り、再試行成功後の停止は資源へ再送しない。"""
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0
    async with server_manager.AgentsServerManager() as manager:
        backend = FakeBackend(manager.sessions, "codex")
        install_backend(manager, "codex", backend)

        async def close_backend() -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
                raise OSError("最初の停止失敗")

        monkeypatch.setattr(backend, "close", close_backend)
        first = asyncio.create_task(manager.close())
        await entered.wait()
        second = asyncio.create_task(manager.close())
        await asyncio.sleep(0)
        release.set()
        outcomes = await asyncio.gather(first, second, return_exceptions=True)
        assert len(outcomes) == 2 and all(isinstance(outcome, OSError) for outcome in outcomes)
        assert calls == 1
        await asyncio.gather(manager.close(), manager.close())
        assert calls == 2
    assert calls == 2


def test_server_stop_joins_worker_threads(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:

    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    before = set(threading.enumerate())
    workers: list[threading.Thread] = []

    def observe_workers() -> None:
        workers.extend(
            thread for thread in threading.enumerate() if thread not in before and thread.name == "agents-server-log"
        )

    monkeypatch.setattr(claude_backend, "check_dependencies", observe_workers)
    monkeypatch.setattr(mcp_tools, "_prepare_child_environment", lambda: None)
    assert mcp_tools.check_dependencies() == 0
    assert "agents_serverが正常終了しました" in (tmp_path / "agents-server.log").read_text(encoding="utf-8")
    assert workers and all(not worker.is_alive() for worker in workers)
    assert not any(
        isinstance(handler, log_files.LogFileHandler) for handler in logging.getLogger("agent-toolkit.agents-server").handlers
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["codex", "claude", "agy"])
async def test_retention_expiry_releases_backend_once_without_tool_call(
    engine: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """終了の保持期限到達は照会なしで解放を呼び、後から閉じても重ねて解放しない。  pyfltr: allow-comment"""
    async with _manager_with_fake(engine) as (manager, backend):
        released = asyncio.Event()
        original_release = backend.release_session

        async def release(session: state.SessionState) -> None:
            await original_release(session)
            released.set()

        monkeypatch.setattr(backend, "release_session", release)
        monkeypatch.setattr(state, "RESULT_RETENTION_SECONDS", 0.02)
        session = await backend.start("調査", str(tmp_path), None, None)
        _complete(session)
        await released.wait()
        assert backend.release_calls == [session.session_id]
        assert session.session_id not in manager.sessions
        assert session.session_id in manager.expired_sessions

        await asyncio.sleep(0)
        assert not manager._resource_release_tasks
        await manager.close()
        assert backend.release_calls == [session.session_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("closure_failed", [False, True])
async def test_expiry_keeps_the_session_until_the_backend_is_closed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, closure_failed: bool
) -> None:
    """保持期限の解放に失敗した担当は所有したまま残し、もう一度解放できる。  pyfltr: allow-comment"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    async with _manager_with_fake("codex") as (manager, backend):
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def release(_session: state.SessionState) -> None:
            entered.set()
            await finish.wait()
            if closure_failed:
                raise RuntimeError("thread closure failed")

        monkeypatch.setattr(backend, "release_session", release)
        monkeypatch.setattr(state, "RESULT_RETENTION_SECONDS", 0.02)
        session = await backend.start("調査", str(tmp_path), None, None)
        _complete(session)
        try:
            await entered.wait()
            task = manager._resource_release_tasks[session.session_id]
            finish.set()
            if closure_failed:
                with pytest.raises(RuntimeError, match="thread closure failed"):
                    await task
                assert manager.sessions[session.session_id] is session
                assert session.session_id not in manager.expired_sessions
                assert session.retention_deadline is None
                # 解放の失敗を観測した後、もう一度解放できる。  # pyfltr: allow-comment
                monkeypatch.setattr(backend, "release_session", AsyncMock())
                await manager_conversation.release(manager, session.session_id)
                assert session.session_id in manager.expired_sessions
            else:
                await task
                assert session.session_id not in manager.sessions
        finally:
            finish.set()
            await manager.close()


@pytest.mark.asyncio
async def test_reply_cancels_old_retention_deadline(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """保持期限より前に再開したturnへ、旧turnの解放を遅れて適用しない。"""
    async with _manager_with_fake("codex") as (manager, backend):
        monkeypatch.setattr(state, "RESULT_RETENTION_SECONDS", 0.01)
        session = await backend.start("調査", str(tmp_path), None, None)
        loop = asyncio.get_running_loop()
        completed_at = loop.time()
        # 診断・保存の所要によらず、返信の受付を旧turnの保持期限より前へ固定する。
        with monkeypatch.context() as clock_patch:
            clock_patch.setattr(loop, "time", lambda: completed_at)
            _complete(session)
            await manager.send_message(session.session_id, "続行")
        with monkeypatch.context() as clock_patch:
            clock_patch.setattr(loop, "time", lambda: completed_at + 1)
            manager._expire_retained_session(session)
            await asyncio.sleep(0)
        assert not backend.release_calls
        assert manager.sessions[session.session_id] is session
        assert session.status == "running"


@pytest.mark.asyncio
async def test_close_runs_required_cleanup_after_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """1つのbackendの停止が失敗しても、他のbackendの停止とlistenerの解除へ進み、失敗を呼出元へ返す。  pyfltr: allow-comment"""
    async with server_manager.AgentsServerManager() as manager:
        backend = FakeBackend(manager.sessions, "codex")
        other_backend = FakeBackend(manager.sessions, "claude")
        install_backend(manager, "codex", backend)
        install_backend(manager, "claude", other_backend)
        closed = AsyncMock()
        with monkeypatch.context() as failure_patch:
            failure_patch.setattr(backend, "close", AsyncMock(side_effect=OSError("注入した失敗")))
            failure_patch.setattr(other_backend, "close", closed)
            with pytest.raises(OSError, match="注入した失敗"):
                await manager.close()
        closed.assert_awaited_once()
        assert manager._carry_over_unavailable_candidate not in state._TERMINAL_LISTENERS


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", ["claude", "codex", "agy", "opencode", "release"])
async def test_close_starts_all_backends_before_waiting(blocked: str, monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()
    started = {engine: asyncio.Event() for engine in ("claude", "codex", "agy", "opencode")}
    async with server_manager.AgentsServerManager() as manager:
        for engine, event in started.items():
            backend = FakeBackend(manager.sessions, engine)

            async def close(*, name: str = engine, ready: asyncio.Event = event, **_kwargs: Any) -> None:
                ready.set()
                if name == blocked:
                    await release.wait()

            monkeypatch.setattr(backend, "close", close)
            install_backend(manager, engine, backend)
        if blocked == "release":

            async def wait_release() -> None:
                await release.wait()

            manager._resource_release_tasks["test"] = asyncio.create_task(wait_release())
        closing = asyncio.create_task(manager.close())
        try:
            await asyncio.gather(*(event.wait() for event in started.values()))
        finally:
            release.set()
            await closing


@pytest.mark.asyncio
async def test_close_preserves_backend_failure_when_cleanup_also_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """後始末の失敗は、最初の停止失敗へ注記する。  pyfltr: allow-comment"""
    async with server_manager.AgentsServerManager() as manager:
        backend = FakeBackend(manager.sessions, "codex")
        install_backend(manager, "codex", backend)
        with monkeypatch.context() as failure_patch:
            failure_patch.setattr(backend, "close", AsyncMock(side_effect=OSError("backend停止失敗")))
            failure_patch.setattr(manager, "_drain_candidate_records", AsyncMock(side_effect=OSError("記録の保存失敗")))
            with pytest.raises(OSError, match="backend停止失敗") as caught:
                await manager.close()
        assert any("記録の保存失敗" in note for note in caught.value.__notes__)


if TYPE_CHECKING:
    from agent_toolkit._agents_server import manager_base
    from agent_toolkit._atk import config_settings

    async def _reject_invalid_internal_values(manager: manager_base.ManagerBase, session: state.SessionState) -> None:
        manager._cancel_expiry_on_start(session, "unknown")  # ty: ignore[invalid-argument-type]
        for listener in state._LIFECYCLE_LISTENERS:
            listener(session, "unknown")  # ty: ignore[invalid-argument-type]
        invalid: config_settings.ConcurrencySetting = ("unknown", 2.0)  # ty: ignore[invalid-assignment]
        del invalid
