from __future__ import annotations

import asyncio
import pathlib
from typing import Any

import pytest

from agent_toolkit._agents_server import manager_types, service_forward_delivery, state
from agent_toolkit._common import session_launchers
from agent_toolkit._testing.agents_server_support import _manager_with_fake

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_manager_start_deduplicates_in_flight_and_completed_observation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:gpt-6-sol/medium")
    async with _manager_with_fake("codex") as (manager, backend):
        original_start = backend.start
        entered = asyncio.Event()
        release = asyncio.Event()
        counter = 0

        async def slow_start(*args: Any, **kwargs: Any) -> state.SessionState:
            nonlocal counter
            counter += 1
            entered.set()
            await release.wait()
            session = await original_start(*args, **kwargs)
            session.session_id = f"codex-session-{counter}"
            return session

        monkeypatch.setattr(backend, "start", slow_start)
        observation = "a" * 32

        async def call_start(obs: str, prompt: str) -> manager_types.Started:
            with session_launchers.START_OBSERVATION.set(obs):
                return await manager.start("execute", prompt, str(tmp_path))

        first_task = asyncio.create_task(call_start(observation, "同じ依頼"))
        await entered.wait()
        second_task = asyncio.create_task(call_start(observation, "同じ依頼"))
        await asyncio.sleep(0)
        release.set()

        first_response, second_response = await asyncio.gather(first_task, second_task)
        assert first_response["session_id"] == second_response["session_id"] == "codex-session-1"
        assert len(backend.start_calls) == 1

        third_response = await call_start(observation, "同じ依頼")
        assert third_response["session_id"] == "codex-session-1"
        assert len(backend.start_calls) == 1

        other_input_response = await call_start("b" * 32, "別の依頼")
        assert other_input_response["session_id"] == "codex-session-2"
        assert len(backend.start_calls) == 2

    async with _manager_with_fake("codex") as (other_manager, other_backend):
        with session_launchers.START_OBSERVATION.set(observation):
            other_caller_response = await other_manager.start("execute", "同じ依頼", str(tmp_path))
        assert other_caller_response["session_id"] == "codex-session"
        assert len(other_backend.start_calls) == 1


@pytest.mark.asyncio
async def test_kill_retry_after_interruption_confirms_stopped_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:gpt-6-sol/medium")
    async with _manager_with_fake("codex") as (manager, backend):
        started = await manager.start("execute", "中断対象", str(tmp_path))
        sid = started["session_id"]
        session = manager.sessions[sid]
        session.record_turn_started("turn-1")

        async def interrupt_and_finish(target: state.SessionState) -> None:
            target.status = "interrupted"
            target.record_turn_completed()
            target.touch()
            async with manager._condition:
                manager._condition.notify_all()

        monkeypatch.setattr(backend, "interrupt", interrupt_and_finish)

        first_kill = await manager.kill(sid, timeout=5, stop=True)
        assert first_kill["status"] == "interrupted"
        assert session.terminal is True

        retry_kill = await manager.kill(sid, timeout=5, stop=True)
        assert retry_kill["status"] in {"interrupted", "expired"}
        assert retry_kill["kill_requested"] is False


def test_stalled_response_next_action_varies_by_tool() -> None:
    target = {"generation": "G1", "process": "123:owner"}
    start_with_obs = service_forward_delivery.stalled_response(
        1, "tools/call", target, "TimeoutError", 10.0, tool_name="start", has_start_observation=True
    )
    assert "同じ入力の`start`を出し直して" in start_with_obs["error"]["data"]["next_action"]
    assert "同じ要求は再送しないでください" not in start_with_obs["error"]["data"]["next_action"]

    start_without_obs = service_forward_delivery.stalled_response(
        5, "tools/call", target, "TimeoutError", 10.0, tool_name="start", has_start_observation=False
    )
    assert "同じ`start`は再送しないでください" in start_without_obs["error"]["data"]["next_action"]
    assert "atk agents list" in start_without_obs["error"]["data"]["next_action"]
    assert "二重に起動されません" not in start_without_obs["error"]["data"]["next_action"]

    kill_err = service_forward_delivery.stalled_response(2, "tools/call", target, "TimeoutError", 10.0, tool_name="kill")
    assert "同じ`session_id`へ`kill`を出し直して" in kill_err["error"]["data"]["next_action"]

    stop_err = service_forward_delivery.stalled_response(3, "tools/call", target, "TimeoutError", 10.0, tool_name="stop")
    assert "同じ`session_id`へ`stop`を出し直して" in stop_err["error"]["data"]["next_action"]

    send_err = service_forward_delivery.stalled_response(
        4, "tools/call", target, "TimeoutError", 10.0, tool_name="send_message", delivery_id="fwd-1", session_id="child-1"
    )
    assert send_err["error"]["data"]["delivery_id"] == "fwd-1"
    assert send_err["error"]["data"]["session_id"] == "child-1"
    assert "atk agents show child-1 --delivery-id fwd-1" in send_err["error"]["data"]["next_action"]


@pytest.mark.asyncio
async def test_delayed_initial_start_after_retry_does_not_create_duplicate_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """未確定で返った初回startが30分後に遅延処理されても、出し直し済みなら2つ目を作らない。  pyfltr: allow-comment"""
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:gpt-6-sol/medium")
    async with _manager_with_fake("codex") as (manager, backend):
        observation = "c" * 32
        with session_launchers.START_OBSERVATION.set(observation):
            retried = await manager.start("execute", "同じ作業", str(tmp_path))
        assert len(backend.start_calls) == 1
        assert manager.sessions[retried["session_id"]].status == "running"

        with session_launchers.START_OBSERVATION.set(observation):
            delayed = await manager.start("execute", "同じ作業", str(tmp_path))
        assert delayed["session_id"] == retried["session_id"]
        assert len(backend.start_calls) == 1
