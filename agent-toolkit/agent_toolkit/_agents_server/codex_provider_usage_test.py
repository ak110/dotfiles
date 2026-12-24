"""Codex接続先のusageを検証する。"""

from __future__ import annotations

import json
import logging
import time

import pytest

from agent_toolkit._agents_server import api_credits, codex, handoff_next_action, manager, resume_waits, state
from agent_toolkit._common import codex_usage_limit, session_registry
from agent_toolkit._testing import limit_policies, manager_conversation
from agent_toolkit._testing.agents_server_support import install_backend
from agent_toolkit._testing.codex_provider_support import (
    ProviderClient,
    backend_with_client,
    complete,
    set_connections,
    write_resume_rollout,
)

# 公開結果とRPCの内部状態を比較する。

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")


def _next_action(session: state.SessionState) -> str | None:
    return handoff_next_action.result_next_action(
        {"engine": session.engine, "session_id": session.session_id, **session.previous_result()}
    )


@pytest.mark.parametrize("route", ["changed", "same", "direct"])
@pytest.mark.asyncio
async def test_stage_model_change_precedes_codex_usage_wait_and_provider_migration(
    monkeypatch, tmp_path, provider_environment, route
):
    del provider_environment
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "codex:gpt-before/medium")
    limit_policies.use(monkeypatch, "codex", wait="always")
    async with backend_with_client(monkeypatch, ProviderClient()) as backend:
        session = await backend.start(
            "確定済みの仕事を続ける",
            str(tmp_path),
            "gpt-before",
            "medium",
            model_type="codex:gpt-before/medium" if route == "direct" else "chores",
        )
        if route != "same":
            monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "codex:gpt-after/medium")
        await complete(backend, session, {"codexErrorInfo": "usageLimitExceeded"})
        if route == "changed":
            assert session.result_available
            assert session.error["configuredModelChanged"] is True
            assert session.usage_limit_resume_at is None
        else:
            assert session.usage_limit_resume_at is not None
            assert not session.result_available


@pytest.mark.parametrize(
    ("policy", "minutes", "waits"),
    [
        ("never", 300, False),
        ("five-hour", 300, True),
        ("five-hour", 10080, False),
        ("five-hour", None, False),
        ("always", 10080, True),
        ("always", None, True),
    ],
)
@pytest.mark.asyncio
async def test_codex_usage_wait_policy_waits_or_fails_with_handoff(
    monkeypatch, tmp_path, provider_environment, policy, minutes, waits
):
    del provider_environment
    limit_policies.use(monkeypatch, "codex", wait=policy)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    directory = tmp_path / "sessions" / "2026" / "10" / "23"
    directory.mkdir(parents=True)
    client = ProviderClient()
    rollout = directory / "rollout-test-thread-codex.jsonl"
    client.rollout_path = rollout
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("上限後も残工程を継続する", str(tmp_path))
        write_resume_rollout(rollout, session.session_id, "openai", None)
        with rollout.open("a", encoding="utf-8") as stream:
            for payload in (
                {
                    "type": "token_count",
                    "rate_limits": {"primary": {"used_percent": 100, "window_minutes": minutes, "resets_at": 2000000000}},
                },
                {"type": "task_complete", "error": {"codex_error_info": "usage_limit_exceeded"}},
            ):
                stream.write(json.dumps({"type": "event_msg", "payload": payload}) + "\n")
        await complete(backend, session, {"codexErrorInfo": "usageLimitExceeded"})
        assert (session.usage_limit_resume_at is not None) is waits
        assert session.result_available is not waits
        assert waits or "handoff_from" in (_next_action(session) or "")
        assert (await backend.send_message(session, "残る工程を続ける"))["delivery"] == "reply_started"
        assert client.connection == "openai"


@pytest.mark.parametrize(
    ("policy", "minutes", "expected"),
    [
        ("never", 300, "paid-b"),
        ("five-hour", 300, "openai"),
        ("five-hour", 10080, "paid-b"),
        ("always", None, "openai"),
    ],
)
@pytest.mark.asyncio
async def test_known_subscription_exhaustion_obeys_wait_policy_before_start(
    monkeypatch, tmp_path, provider_environment, policy, minutes, expected
):
    """起動前の枯渇報告も、通知後の待機と同じ利用枠の種類で接続候補を選ぶ。"""
    del provider_environment
    limit_policies.use(monkeypatch, "codex", wait=policy)
    client = ProviderClient()
    client.allowed = False
    client.window_minutes = minutes
    async with backend_with_client(monkeypatch, client) as backend:
        await backend.start("上限時の起動", str(tmp_path))
        assert client.connection == expected


@pytest.mark.asyncio
async def test_orchestrator_role_uses_its_order_and_does_not_switch_on_failure(monkeypatch, tmp_path, provider_environment):
    """オーケストレーターはオーケストレーターの使用順で起動し、利用上限などの失敗では会話の中で次の候補へ切り替えない。"""
    del provider_environment
    set_connections(monkeypatch, "subscription")
    limit_policies.use(monkeypatch, "codex", wait="never")
    client = ProviderClient()
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("オーケストレーターの作業", str(tmp_path), model_type="cli")
        assert session.codex_model_provider == "openai"
        await complete(backend, session, {"codexErrorInfo": "usageLimitExceeded"})
        assert session.status == "failed"


@pytest.mark.asyncio
async def test_turn_start_rejection_keeps_diagnostic_log_for_generic_error(monkeypatch, tmp_path, provider_environment, caplog):
    del provider_environment
    set_connections(monkeypatch, "subscription,payg")
    caplog.set_level(logging.INFO, logger="agent-toolkit.agents-server.codex")
    async with manager.AgentsServerManager() as root:
        client = ProviderClient()
        client.allowed = False
        async with backend_with_client(monkeypatch, client, root) as backend:
            install_backend(root, "codex", backend)
            original_request = client.request

            async def request(method, params=None, **kwargs):
                if method == "turn/start":
                    info = (
                        "usageLimitExceeded"
                        if client.connection == "openai"
                        else {"httpConnectionFailed": {"httpStatusCode": 401}}
                    )
                    raise codex.JsonRpcResponseError(method, -32600, "payg provider refused the turn", {"codexErrorInfo": info})
                return await original_request(method, params, **kwargs)

            monkeypatch.setattr(client, "request", request)
            monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.01)
            manager_conversation.activate(root)
            try:
                started = await root.start("codex:gpt-6-sol/high", "元の作業", str(tmp_path))
                result = await manager_conversation.wait(root)
                session = root.sessions["thread-codex"]
                message = result["error"]["message"]
                assert message.startswith("Codex connection rejected the request")
                assert f"session_id={session.session_id}" in message
                assert "paid-b" not in message and "payg provider refused" not in message
                assert "paid-b" not in json.dumps(started)
                logged = [
                    r.getMessage()
                    for r in caplog.records
                    if session.session_id in r.getMessage() and "汎用文言" in r.getMessage()
                ]

                assert len(logged) == 1
                assert "provider=paid-b" in logged[0]
                assert all("payg provider refused the turn" in line and "code=-32600" in line for line in logged)
            finally:
                await root.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("subscription", [True, False])
async def test_manager_turn_start_failure_finishes_without_provider_details(
    monkeypatch, tmp_path, provider_environment, subscription
):
    """turnの開始を拒否されたら、同じ会話で接続先を替えず、接続先の詳細を出さずに終える。  pyfltr: allow-comment"""
    del provider_environment
    set_connections(monkeypatch, "subscription,payg")
    async with manager.AgentsServerManager() as root:
        client = ProviderClient()
        client.allowed = subscription
        async with backend_with_client(monkeypatch, client, root) as backend:
            install_backend(root, "codex", backend)
            original_request = client.request
            attempted_turns = []
            threads: list[str] = []

            async def request(method, params=None, **kwargs):
                if method == "thread/start":
                    response = await original_request(method, params, **kwargs)
                    threads.append(f"thread-{len(threads)}")
                    response["thread"]["id"] = threads[-1]
                    return response
                if method == "turn/start":
                    attempted_turns.append(client.connection)
                    info = (
                        "usageLimitExceeded"
                        if client.connection == "openai"
                        else {"httpConnectionFailed": {"httpStatusCode": 401}}
                    )
                    raise codex.JsonRpcResponseError(
                        method,
                        -32600,
                        f"provider {client.connection} rejected the request",
                        {
                            "codexErrorInfo": info,
                            "modelProvider": client.connection,
                            "providerDetails": {"token": "private-value"},
                        },
                    )
                return await original_request(method, params, **kwargs)

            monkeypatch.setattr(client, "request", request)
            monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.01)
            manager_conversation.activate(root)
            try:
                started = await root.start("codex:gpt-6-sol/high", "元の作業", str(tmp_path))
                result = await manager_conversation.wait(root)
                assert result["status"] == "failed"
                assert attempted_turns == (["openai", "paid-b"] if subscription else ["paid-b"])
                assert len(threads) == len(attempted_turns), "接続先を替えた会話を続けた"
                session = root.sessions[threads[-1]]
                assert not session.awaiting_auto_resume and session.pending_result is None
                public = json.dumps(
                    [
                        started,
                        result,
                        (await manager_conversation.listed(root)),
                        (await manager_conversation.show(root, session.session_id)),
                    ]
                )
                assert "modelProvider" not in public and "providerDetails" not in public
                assert "private-value" not in public and "paid-b" not in public
                assert all(
                    params["threadId"] == session.session_id for method, params in client.requests if method == "thread/resume"
                )
            finally:
                await root.close()


@pytest.mark.parametrize("connections", ["subscription", "subscription,payg"])
@pytest.mark.asyncio
async def test_usage_limit_keeps_partial_response_and_hands_off(monkeypatch, tmp_path, provider_environment, connections):
    """別の接続先があってもなくても、途中の応答を残した失敗と引き継ぎの案内で終える。  pyfltr: allow-comment"""
    del provider_environment
    set_connections(monkeypatch, connections)
    client = ProviderClient()
    async with manager.AgentsServerManager() as root, backend_with_client(monkeypatch, client, root) as backend:
        install_backend(root, "codex", backend)
        manager_conversation.activate(root)
        started = await root.start("codex:gpt-6-sol/high", "編集してから検証する", str(tmp_path))
        session = root.sessions[started["session_id"]]
        session.agent_message = "編集を完了し、検証が残っている"
        await complete(backend, session, {"codexErrorInfo": "usageLimitExceeded"})
        result = await manager_conversation.wait(root)
        assert result["status"] == "failed" and result["error"]["codexErrorInfo"] == "usageLimitExceeded"
        assert result["agent_message"] == "編集を完了し、検証が残っている"
        assert "handoff_from" in result["next_action"]
        assert [method for method, _ in client.requests].count("turn/start") == 1
        assert not any(method == "thread/resume" for method, _ in client.requests)


@pytest.mark.parametrize("connections", ["subscription", "subscription,payg"])
@pytest.mark.parametrize("limit_type", [None, "seven_day", "five_hour"])
@pytest.mark.asyncio
async def test_usage_limit_with_ended_children_keeps_partial_response(
    monkeypatch, tmp_path, provider_environment, connections, limit_type
):
    """子が終わっても、待たない上限の会話へは続きを送らず、途中の応答を返す。

    待つ上限では続きを送り、解除を待つ。  pyfltr: allow-comment
    """
    del provider_environment
    set_connections(monkeypatch, connections)
    monkeypatch.setattr(
        codex_usage_limit,
        "from_thread",
        lambda *_a, **_k: codex_usage_limit.UsageLimitState(int(time.time()) + 3600, limit_type),
    )
    client = ProviderClient()
    async with manager.AgentsServerManager() as root, backend_with_client(monkeypatch, client, root) as backend:
        install_backend(root, "codex", backend)
        manager_conversation.activate(root)
        started = await root.start("codex:gpt-6-sol/high", "編集してから検証する", str(tmp_path))
        session = root.sessions[started["session_id"]]
        session.agent_message = "編集を完了し、検証が残っている"
        session.live_child_session_ids.add("child-thread")
        await complete(backend, session, {"codexErrorInfo": "usageLimitExceeded"})
        assert resume_waits.is_background_completion_wait(session)
        session_registry.publish(
            "child-thread", state=session_registry.PublicationState.RESULT_COMPLETED, engine="codex", cwd=str(tmp_path)
        )
        await root._process_auto_resume()
        turns = [method for method, _ in client.requests].count("turn/start")
        if limit_type == "five_hour":
            assert turns == 2
            await complete(backend, session, {"codexErrorInfo": "usageLimitExceeded"})
            assert session.usage_limit_resume_at is not None
            return
        result = await manager_conversation.wait(root)
        assert result["status"] == "failed" and result["error"]["codexErrorInfo"] == "usageLimitExceeded"
        assert result["error"][resume_waits.UNOBSERVED_SESSIONS_KEY] == ["child-thread"]
        assert result["agent_message"] == "編集を完了し、検証が残っている"
        assert "handoff_from" in result["next_action"]
        assert turns == 1


@pytest.mark.asyncio
async def test_usage_limit_with_running_children_keeps_waiting_for_them(monkeypatch, tmp_path, provider_environment):
    """上限の失敗で子の追跡を失わず、続きは同じ接続先で送る。  pyfltr: allow-comment"""
    del provider_environment
    client = ProviderClient()
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("孫の結果を待つ作業", str(tmp_path))
        session.live_child_session_ids.add("child-thread")
        await complete(backend, session, {"codexErrorInfo": "usageLimitExceeded"})
        assert resume_waits.is_background_completion_wait(session)
        response = await backend.send_message(session, "続き")
        assert response["delivery"] == "reply_started"
        assert session.live_child_session_ids == {"child-thread"}
        assert client.connection == "openai"


@pytest.mark.asyncio
async def test_resume_on_unconfirmed_connection_prevents_turn(monkeypatch, tmp_path, provider_environment):
    """再開の応答が求めた接続先を示さなければ、turnを送らない。  pyfltr: allow-comment"""
    del provider_environment
    client = ProviderClient()
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("元の作業", str(tmp_path))
        await complete(backend, session)
        client.connection, client.mismatch = "paid-b", True
        response = await backend.send_message(session, "続き")
        assert response["delivery"] == "reply_failed"
        assert [method for method, _ in client.requests].count("turn/start") == 1


@pytest.mark.parametrize("failure", ["通知", "要求の拒否"])
@pytest.mark.asyncio
async def test_rejected_credits_are_recorded_for_new_conversations(monkeypatch, tmp_path, provider_environment, failure):
    """クレジットの接続先が受け付けなければ、次の新しい会話がクレジットを後ろへ回せるように記録する。  pyfltr: allow-comment"""
    del provider_environment
    recorded: list[str] = []
    monkeypatch.setattr(api_credits, "record_shortage", recorded.append)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_CREDITS_PROVIDER", "paid-a")
    client = ProviderClient()
    error = {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 401}}}
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("クレジットの作業", str(tmp_path))
        assert session.codex_model_provider == "paid-a"
        if failure == "通知":
            await complete(backend, session, error)
        else:
            await backend._mark_failed(session, codex.JsonRpcResponseError("turn/start", -32600, "残高なし", error))
        assert session.status == "failed" and recorded == ["codex"]
