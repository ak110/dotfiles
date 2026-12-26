from __future__ import annotations

import asyncio
import datetime
import pathlib
from typing import Any

import pytest

from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import resume_waits, state, turn_state
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._common import claude_usage_limit, connection_limit, stop_reasons
from agent_toolkit._testing import limit_policies, manager_conversation
from agent_toolkit._testing.agents_server_support import (
    _OVERLOAD_ERROR,
    AssistantMessage,
    OverloadingBackend,
    ResultMessage,
    SystemMessage,
    UnavailableStartBackend,
    _install_backend,
    _rate_limit_event,
    _rejected_stream,
    _usage_limit_result,
    _usage_limited_manager,
    _wait_until_terminal,
    configure_claude_payg,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_overloaded_turn_resumes_same_session_and_publishes_resumed_result(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setattr(
        _atk_config, "parse_unresolved_model_candidates", lambda _m, **_kwargs: [("codex", "gpt-6.1-sol", "high")]
    )
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    monkeypatch.setattr(resume_waits, "OVERLOAD_RESUME_DELAYS_SECONDS", (0.0, 0.0, 0.0))
    async with server_manager.AgentsServerManager() as manager:
        backend = OverloadingBackend(manager.sessions, manager._condition, overloads=2)
        _install_backend(manager, "codex", backend)

        started = await manager.start("execute", "作業する", str(tmp_path))
        backend.finish_release.set()
        response = await _wait_until_terminal(manager)

        assert started["status"] == "running"
        assert response["session_id"] == started["session_id"]
        assert response["status"] == "completed"
        assert response["agent_message"] == "継続後の結果"
        assert backend.send_calls == 2
        assert all("serverOverloaded" in prompt and "所定の返却形式" in prompt for prompt in backend.prompts[1:])
        assert manager.sessions[started["session_id"]].turn_seq == 3
        assert not stop_reasons.load("execute", "delegate", now=datetime.datetime.now(datetime.UTC))
        await manager.close()


@pytest.mark.asyncio
async def test_overload_wait_is_visible_as_running_with_api_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setattr(
        _atk_config, "parse_unresolved_model_candidates", lambda _m, **_kwargs: [("codex", "gpt-6.1-sol", "high")]
    )
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    monkeypatch.setattr(resume_waits, "OVERLOAD_RESUME_DELAYS_SECONDS", (3600.0, 3600.0, 3600.0))
    async with server_manager.AgentsServerManager() as manager:
        backend = OverloadingBackend(manager.sessions, manager._condition, overloads=1)
        _install_backend(manager, "codex", backend)

        started = await manager.start("execute", "作業する", str(tmp_path))
        backend.finish_release.set()
        await asyncio.gather(*backend.pending)
        shown = await manager_conversation.show(manager, started["session_id"])
        listed = await manager_conversation.listed(manager)

        assert shown["status"] == "running"
        assert manager.sessions[started["session_id"]].awaiting_auto_resume
        assert shown["api_error"]["type"] == "serverOverloaded"
        assert shown["api_error"]["http_status"] is None
        listed_session = next(item for item in listed["sessions"] if item["session_id"] == started["session_id"])
        assert listed_session["status"] == "running"
        assert listed_session["api_error"]["type"] == "serverOverloaded"
        assert backend.send_calls == 0
        await manager.close()


@pytest.mark.asyncio
async def test_overload_limit_publishes_last_failure_and_excludes_candidate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setattr(
        _atk_config, "parse_unresolved_model_candidates", lambda _m, **_kwargs: [("codex", "gpt-6.1-sol", "high")]
    )
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    monkeypatch.setattr(resume_waits, "OVERLOAD_RESUME_DELAYS_SECONDS", (0.0, 0.0, 0.0))
    async with server_manager.AgentsServerManager() as manager:
        backend = OverloadingBackend(manager.sessions, manager._condition, overloads=4)
        _install_backend(manager, "codex", backend)

        started = await manager.start("execute", "作業する", str(tmp_path))
        backend.finish_release.set()
        response = await _wait_until_terminal(manager)

        assert response["status"] == "failed"
        assert response["error"]["codexErrorInfo"] == "serverOverloaded"
        assert response["error"] == _OVERLOAD_ERROR
        assert backend.send_calls == 3
        assert manager.sessions[started["session_id"]].turn_seq == 4
        await asyncio.gather(*manager._candidate_tasks)
        assert stop_reasons.load("execute", "delegate", now=datetime.datetime.now(datetime.UTC)) == {
            ("codex", "gpt-6.1-sol", "high"): "serverOverloaded"
        }
        await manager.close()


@pytest.mark.parametrize("wait", ["overload", "usage-limit"])
@pytest.mark.asyncio
async def test_undelivered_resume_is_published_as_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, wait: str
) -> None:
    monkeypatch.setattr(
        _atk_config, "parse_unresolved_model_candidates", lambda _m, **_kwargs: [("codex", "gpt-6.1-sol", "high")]
    )
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    monkeypatch.setattr(resume_waits, "OVERLOAD_RESUME_DELAYS_SECONDS", (0.0,))
    if wait == "usage-limit":

        def hold_for_usage_limit(session: state.SessionState, result: dict[str, Any]) -> bool:
            session.api_error = {"type": "usage_limit"}
            session.hold_result(turn_state.UsageLimitWait(result, asyncio.get_running_loop().time()))
            return True

        monkeypatch.setattr(resume_waits, "begin_overload_resume_wait", hold_for_usage_limit)

    async def undelivered(*_args: object) -> dict[str, Any]:
        return {"delivery": "reply_failed", "error": {"requestNotSent": True, "beforeSendReason": "acquire_client: 接続不能"}}

    async with server_manager.AgentsServerManager() as manager:
        backend = OverloadingBackend(manager.sessions, manager._condition, overloads=1)
        monkeypatch.setattr(backend, "send_message", undelivered)
        _install_backend(manager, "codex", backend)

        started = await manager.start("execute", "作業する", str(tmp_path))
        backend.finish_release.set()
        response = await _wait_until_terminal(manager)

        assert response["session_id"] == started["session_id"] and response["status"] == "failed"
        assert response["error"]["codexErrorInfo"] == "serverOverloaded"
        assert "acquire_client: 接続不能" in response["error"]["autoResumeError"]
        session = manager.sessions[started["session_id"]]
        assert session.hold is None and not session.awaiting_auto_resume
        await manager.close()


@pytest.mark.asyncio
async def test_failed_resume_keeps_the_turn_started_by_a_reply(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(
        _atk_config, "parse_unresolved_model_candidates", lambda _m, **_kwargs: [("codex", "gpt-6.1-sol", "high")]
    )
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    monkeypatch.setattr(resume_waits, "OVERLOAD_RESUME_DELAYS_SECONDS", (0.0,))
    async with server_manager.AgentsServerManager() as manager:
        backend = OverloadingBackend(manager.sessions, manager._condition, overloads=1)
        reply = backend.send_message

        async def steer_rejected_after_reply(session: state.SessionState, _prompt: str) -> dict[str, Any]:
            await reply(session, "追送")
            raise RuntimeError("turn/steer rejected")

        monkeypatch.setattr(backend, "send_message", steer_rejected_after_reply)
        _install_backend(manager, "codex", backend)

        await manager.start("execute", "作業する", str(tmp_path))
        backend.finish_release.set()
        response = await _wait_until_terminal(manager)

        assert response["status"] == "completed" and response["agent_message"] == "継続後の結果"
        await manager.close()


@pytest.mark.asyncio
async def test_overload_within_availability_check_switches_candidate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    candidates = [("codex", "gpt-6.1-sol", "high"), ("codex", "gpt-6-sol", "high")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _m, **_kwargs: candidates)
    async with server_manager.AgentsServerManager() as manager:
        _install_backend(manager, "codex", UnavailableStartBackend(manager.sessions, "codex", error=dict(_OVERLOAD_ERROR)))

        response = await manager.start("execute", "作業する", str(tmp_path))

        assert response["status"] == "failed"
        assert [item["reason"] for item in response["excluded_candidates"]] == ["serverOverloaded", "serverOverloaded"]
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_type", ["seven_day", "seven_day_opus", "seven_day_sonnet", "five_hour"])
@pytest.mark.parametrize("before_init", [True, False])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_claude_usage_limit_waits_and_resumes_same_session(
    limit_type: str,
    before_init: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setattr(claude_usage_limit, "RECHECK_SECONDS", 0.05)
    streams = [
        _rejected_stream(limit_type, None, before_init=before_init, session_id="claude-limited"),
        [
            _rate_limit_event("allowed", limit_type),
            AssistantMessage("再開後"),
            ResultMessage("状態: completed\n結果: 継続後の結果"),
        ],
    ]
    async with _usage_limited_manager(monkeypatch, streams) as (manager, client, codex):
        started = await manager.start("execute", "作業する", str(tmp_path))
        response = await _wait_until_terminal(manager)

        assert started["status"] == "running"
        assert started["engine"] == "claude"
        assert "excluded_candidates" not in started
        assert response["session_id"] == "claude-limited"
        assert response["status"] == "completed"
        assert response["agent_message"] == "状態: completed\n結果: 継続後の結果"
        assert codex.start_calls == []
        assert len(client.queries) == 2
        assert limit_type in client.queries[1] and "所定の返却形式" in client.queries[1]
        assert not stop_reasons.load("execute", "delegate", now=datetime.datetime.now(datetime.UTC))


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_a_subscription_only_turn_waits_instead_of_using_payg_or_another_product(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    configure_claude_payg(monkeypatch)
    limit_policies.use(monkeypatch, "claude", wait="never", continue_with="candidate")
    monkeypatch.setenv(connection_limit.ENV, "claude:subscription")
    monkeypatch.setattr(claude_usage_limit, "RECHECK_SECONDS", 0.05)
    streams = [
        _rejected_stream("seven_day", None, before_init=False, session_id="claude-fixed"),
        [AssistantMessage("再開後"), ResultMessage("状態: completed\n結果: 解除後の結果")],
    ]
    async with _usage_limited_manager(monkeypatch, streams) as (manager, client, codex):
        started = await manager.start("execute", "作業する", str(tmp_path))
        response = await _wait_until_terminal(manager)

        assert response["session_id"] == started["session_id"] == "claude-fixed"
        assert response["agent_message"] == "状態: completed\n結果: 解除後の結果"
        assert manager.sessions["claude-fixed"].claude_connection == "subscription"
        assert len(client.queries) == 2 and codex.start_calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_claude_usage_limit_keeps_waiting_while_rejection_continues(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    limit_policies.use(monkeypatch, "claude", wait="always")
    monkeypatch.setattr(claude_usage_limit, "RECHECK_SECONDS", 0.02)
    rejected = [_rate_limit_event("rejected", "seven_day"), _usage_limit_result()]
    streams = [
        _rejected_stream("seven_day", None, before_init=False, session_id="claude-repeated"),
        *[list(rejected) for _ in range(4)],
        [AssistantMessage("再開後"), ResultMessage("状態: completed\n結果: 解除後の結果")],
    ]
    async with _usage_limited_manager(monkeypatch, streams) as (manager, client, codex):
        await manager.start("execute", "作業する", str(tmp_path))
        response = await _wait_until_terminal(manager)

        assert response["status"] == "completed"
        assert response["agent_message"] == "状態: completed\n結果: 解除後の結果"
        assert len(client.queries) == 6
        assert codex.start_calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_claude_usage_limit_wait_is_visible_and_kill_returns_held_result(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    limit_policies.use(monkeypatch, "claude", wait="always")
    resets_at = int(datetime.datetime.now(datetime.UTC).timestamp()) + 3600
    streams = [_rejected_stream("seven_day_opus", resets_at, before_init=False, session_id="claude-visible")]
    async with _usage_limited_manager(monkeypatch, streams) as (manager, client, codex):
        started = await manager.start("execute", "作業する", str(tmp_path))
        shown = await manager_conversation.show(manager, started["session_id"])
        listed = next(
            item
            for item in (await manager_conversation.listed(manager))["sessions"]
            if item["session_id"] == started["session_id"]
        )

        assert started["status"] == "running"
        assert shown["status"] == "running"
        assert manager.sessions[started["session_id"]].awaiting_auto_resume
        expected_reset = datetime.datetime.fromtimestamp(resets_at).astimezone().isoformat()
        assert shown["api_error"]["type"] == "usage_limit"
        assert shown["api_error"]["limit_type"] == "seven_day_opus"
        assert shown["api_error"]["resets_at"] == expected_reset
        assert listed["status"] == "running"
        assert listed["api_error"]["limit_type"] == "seven_day_opus"
        assert len(client.queries) == 1

        killed = await manager.kill(started["session_id"])

        assert killed["status"] == "interrupted"
        assert killed["error"]["usageLimit"] == {"type": "seven_day_opus", "resetsAt": expected_reset}
        assert client.disconnected
        assert codex.start_calls == []
        assert not stop_reasons.load("execute", "delegate", now=datetime.datetime.now(datetime.UTC))


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_claude_usage_limit_wait_accepts_send_message_as_reply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    resets_at = int(datetime.datetime.now(datetime.UTC).timestamp()) + 3600
    streams = [
        _rejected_stream("five_hour", resets_at, before_init=False, session_id="claude-reply"),
        [AssistantMessage("返信"), ResultMessage("状態: completed\n結果: 返信の結果")],
    ]
    async with _usage_limited_manager(monkeypatch, streams) as (manager, client, _codex):
        started = await manager.start("execute", "作業する", str(tmp_path))
        await manager.send_message(started["session_id"], "続けて")
        response = await _wait_until_terminal(manager)

        assert response["status"] == "completed"
        assert response["agent_message"] == "状態: completed\n結果: 返信の結果"
        assert "続けて" in client.queries[1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_claude_overage_rejection_still_switches_candidate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    streams = [_rejected_stream("overage", None, before_init=False, session_id="claude-overage")]
    async with _usage_limited_manager(monkeypatch, streams) as (manager, _client, codex):
        monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.3)
        response = await manager.start("execute", "作業する", str(tmp_path))

        assert response["engine"] == "codex"
        assert codex.start_calls == [("gpt-6.1-sol", "high", "delegate")]
        assert [item["reason"] for item in response["excluded_candidates"]] == ["429:overage"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_legacy_claude_rate_limit_record_does_not_skip_candidate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    stop_reasons.record("execute", "delegate", ("claude", "opus", "high"), "429", now=datetime.datetime.now(datetime.UTC))
    streams = [[SystemMessage("claude-legacy"), AssistantMessage("進行"), ResultMessage("状態: completed\n結果: 完了")]]
    async with _usage_limited_manager(monkeypatch, streams) as (manager, _client, codex):
        response = await manager.start("execute", "作業する", str(tmp_path))

        assert response["engine"] == "claude"
        assert "excluded_candidates" not in response
        assert codex.start_calls == []
