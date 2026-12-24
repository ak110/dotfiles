"""`_agents_server/manager.py`の振る舞いを検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
import asyncio
import pathlib
from types import SimpleNamespace

import pytest

from agent_toolkit._agents_server import claude as claude_backend
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import state
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import (
    BlockingInterruptBackend,
    _actionable_message,
    _complete,
    _default_identity_fields,
    _manager_with_fake,
    install_backend,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_kill_timeout_zero_returns_request_state(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, backend):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
        manager.sessions[session.session_id] = session

        response = await manager.kill(session.session_id, timeout=0)

        assert response == {
            "status": "running",
            "kill_requested": True,
        }
        assert backend.interrupt_calls == 1


@pytest.mark.asyncio
async def test_kill_waits_for_terminal_result_and_preserves_request_marker(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, backend):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
        manager.sessions[session.session_id] = session

        kill_task = asyncio.create_task(manager.kill(session.session_id, timeout=1))
        while backend.interrupt_calls == 0:
            await asyncio.sleep(0)
        _complete(session, message="中断結果")
        await manager._notify_waiters()

        assert await kill_task == {
            "status": "completed",
            "agent_message": "中断結果",
            "kill_requested": True,
            **_default_identity_fields(),
        }


@pytest.mark.asyncio
async def test_kill_terminal_session_is_idempotent_without_backend_request(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, backend):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex")
        _complete(session, message="既存結果")
        manager.sessions[session.session_id] = session

        response = await manager.kill(session.session_id, timeout=0)

        assert response == {
            "status": "completed",
            "agent_message": "既存結果",
            "kill_requested": False,
            **_default_identity_fields(),
        }
        assert backend.interrupt_calls == 0


@pytest.mark.asyncio
async def test_concurrent_kill_requests_share_one_backend_request(tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, backend):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
        manager.sessions[session.session_id] = session

        first, second = await asyncio.gather(
            manager.kill(session.session_id, timeout=0),
            manager.kill(session.session_id, timeout=0),
        )

        assert first["kill_requested"] is True
        assert second["kill_requested"] is True
        assert backend.interrupt_calls == 1


@pytest.mark.asyncio
async def test_kill_lock_wait_respects_positive_timeout(tmp_path: pathlib.Path) -> None:
    """正のtimeoutはturn制御ロックの取得待ちにも適用する。"""
    async with _manager_with_fake("codex") as (manager, backend):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
        manager.sessions[session.session_id] = session

        async with session.turn_control_lock:
            with pytest.raises(TimeoutError, match="kill timed out: thread-1") as raised:
                await manager.kill(session.session_id, timeout=0.01)

        next_action = _actionable_message(raised.value).split(NEXT_ACTION_PREFIX, 1)[1]
        assert "atk agents wait" in next_action
        assert "`kill`" in next_action
        assert backend.interrupt_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [0, -0.1])
async def test_send_message_rejects_non_positive_timeout(timeout: float, tmp_path: pathlib.Path) -> None:
    async with _manager_with_fake("codex") as (manager, backend):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
        manager.sessions[session.session_id] = session

        with pytest.raises(ValueError, match="timeout must be positive") as raised:
            await manager.send_message(session.session_id, "追加指示", timeout=timeout)

        assert "`timeout`を省略" in _actionable_message(raised.value)
        assert backend.send_calls == 0


@pytest.mark.asyncio
async def test_kill_rejects_negative_timeout_with_default_hint(tmp_path: pathlib.Path) -> None:
    """killの負のtimeoutは、引数を省略すれば待機上限を270秒とすることを次の操作で示す。"""
    async with _manager_with_fake("codex") as (manager, backend):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
        manager.sessions[session.session_id] = session

        with pytest.raises(ValueError, match="timeout must be non-negative") as raised:
            await manager.kill(session.session_id, timeout=-1)

        assert "`timeout`を省略" in _actionable_message(raised.value)
        assert backend.interrupt_calls == 0


@pytest.mark.asyncio
async def test_kill_timeout_zero_bounds_turn_control_lock_wait(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """killのtimeout=0でも中断要求配送前のロック待ちを有限時間で打ち切る。"""
    monkeypatch.setattr(server_manager, "DEFAULT_SEND_MESSAGE_TIMEOUT", 0.01, raising=False)
    async with _manager_with_fake("codex") as (manager, backend):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
        manager.sessions[session.session_id] = session

        async with session.turn_control_lock:
            with pytest.raises(TimeoutError, match="the interrupt request was not delivered"):
                await manager.kill(session.session_id, timeout=0)

        assert backend.interrupt_calls == 0


@pytest.fixture(name="kill_deadline_clock")
def _kill_deadline_clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    clock = SimpleNamespace(value=0.0)
    loop = SimpleNamespace(time=lambda: clock.value)
    proxy = SimpleNamespace(**{**vars(asyncio), "get_running_loop": lambda: loop})
    monkeypatch.setattr(server_manager, "asyncio", proxy)
    return clock


@pytest.mark.asyncio
@pytest.mark.usefixtures("kill_deadline_clock")
async def test_kill_timeout_zero_bounds_interrupt_delivery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setattr(server_manager, "DEFAULT_SEND_MESSAGE_TIMEOUT", 0.01, raising=False)
    async with server_manager.AgentsServerManager() as manager:
        backend = BlockingInterruptBackend(manager.sessions, "codex")
        install_backend(manager, "codex", backend)
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
        manager.sessions[session.session_id] = session

        with pytest.raises(TimeoutError, match="interrupt delivery is undetermined"):
            await manager.kill(session.session_id, timeout=0)

        assert session.session_id in manager.sessions
        assert backend.interrupt_started.is_set()
        assert backend.interrupt_calls == 1
        assert session.interrupt_requested is False

        backend.release_interrupt.set()
        response = await manager.kill(session.session_id, timeout=0)

        assert response["kill_requested"] is True
        assert backend.interrupt_calls == 2


@pytest.mark.asyncio
async def test_send_message_timeout_covers_turn_control_lock(tmp_path: pathlib.Path) -> None:
    """継続要求のtimeoutはturn制御ロックの取得を含む操作全体へ適用する。"""
    async with (
        server_manager.AgentsServerManager() as manager,
        claude_backend.ClaudeServerManager(manager.sessions, manager._condition) as backend,
    ):
        install_backend(manager, "claude", backend)
        session = state.SessionState("claude-locked", str(tmp_path), engine="claude")
        manager.sessions[session.session_id] = session

        async with session.turn_control_lock:
            with pytest.raises(TimeoutError, match="send_message timed out: claude-locked"):
                await manager.send_message(session.session_id, "追加指示", timeout=0.01)


@pytest.mark.asyncio
@pytest.mark.usefixtures("kill_deadline_clock")
async def test_kill_timeout_after_delivery_distinguishes_terminal_wait(
    tmp_path: pathlib.Path,
) -> None:
    async with _manager_with_fake("codex") as (manager, backend):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
        manager.sessions[session.session_id] = session

        with pytest.raises(
            TimeoutError,
            match="the interrupt request was delivered but the turn did not terminate",
        ):
            await manager.kill(session.session_id, timeout=0.01)

        assert backend.interrupt_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [0, 0.01])
async def test_kill_restores_state_when_delivery_budget_expires_before_backend(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    kill_deadline_clock: SimpleNamespace,
    timeout: float,
) -> None:
    """配送前の処理で待機時間の上限に達した入力は、backendへ到達せず、状態が元へ戻ることを検証する。"""
    monkeypatch.setattr(server_manager, "DEFAULT_SEND_MESSAGE_TIMEOUT", 0.01)
    async with _manager_with_fake("codex") as (manager, backend):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
        manager.sessions[session.session_id] = session
        original_touch = state.SessionState.touch

        def consume_delivery_budget(current: state.SessionState) -> None:
            if current.interrupt_requested:
                kill_deadline_clock.value += 1
            original_touch(current)

        monkeypatch.setattr(state.SessionState, "touch", consume_delivery_budget)
        with pytest.raises(TimeoutError, match="interrupt delivery is undetermined") as raised:
            await manager.kill(session.session_id, timeout=timeout)

        assert backend.interrupt_calls == 0
        assert session.session_id in manager.sessions
        assert session.interrupt_requested is False
        assert "`atk agents wait`" in _actionable_message(raised.value)


@pytest.mark.asyncio
async def test_kill_timeout_before_codex_turn_id_reports_not_delivered(tmp_path: pathlib.Path) -> None:
    """Codexのturn_idの待機が上限を超えた場合は、中断要求を未配送として報告する。"""
    async with _manager_with_fake("codex") as (manager, backend):
        session = state.SessionState("thread-1", str(tmp_path), engine="codex")
        manager.sessions[session.session_id] = session

        with pytest.raises(TimeoutError, match="the interrupt request was not delivered"):
            await manager.kill(session.session_id, timeout=0.01)

        assert backend.interrupt_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("engine", "model_type"), (("codex", None), ("claude", "implementation_fast")))
async def test_expired_session_kill_returns_success_response(
    engine: str,
    model_type: str | None,
    tmp_path: pathlib.Path,
) -> None:
    """保持期限切れsessionへのkillは中断対象が無い成功応答を返す。"""
    async with _manager_with_fake(engine) as (manager, backend):
        session = state.SessionState("expired", str(tmp_path), engine=engine, model_type=model_type)
        _complete(session)
        session.retention_deadline = asyncio.get_running_loop().time() - 1
        manager.sessions[session.session_id] = session

        response = await manager.kill(session.session_id, timeout=0)

        assert "atk agents wait" in response.pop("next_action")
        assert response == {"status": "expired", "kill_requested": False}
        assert "expired" not in manager.sessions
        assert manager.expired_sessions["expired"].session_id == "expired"
        assert backend.interrupt_calls == 0


@pytest.mark.asyncio
async def test_kill_terminates_running_claude_session_without_owner_task(tmp_path: pathlib.Path) -> None:
    """所有タスクも残留CLIもない実行中Claude担当をkillでinterrupted終端し、list/show終了済みとstop受理を確認する。

    pyfltr: allow-comment
    """
    async with (
        server_manager.AgentsServerManager() as manager,
        claude_backend.ClaudeServerManager(manager.sessions, manager._condition) as backend,
    ):
        install_backend(manager, "claude", backend)
        session = state.SessionState("claude-ownerless", str(tmp_path), engine="claude")
        manager.sessions[session.session_id] = session
        # _channels にも _residual_processes にも無い状態を再現する。  # pyfltr: allow-comment
        assert session.session_id not in backend._channels
        assert session.session_id not in backend._residual_processes

        killed = await manager.kill(session.session_id, timeout=5)
        assert killed["status"] == "interrupted"
        assert killed["kill_requested"] is True
        assert session.terminal is True
        assert session.status == "interrupted"

        active_listed = await manager_conversation.listed(manager)
        assert all(item["session_id"] != session.session_id for item in active_listed["sessions"])
        listed = await manager_conversation.listed(manager, include_terminated=True)
        entry = next(item for item in listed["sessions"] if item["session_id"] == session.session_id)
        assert entry["status"] == "interrupted"
        shown = await manager_conversation.show(manager, session.session_id)
        assert shown["status"] == "interrupted"

        await manager_conversation.release(manager, session.session_id)
        assert session.session_id in manager.expired_sessions
