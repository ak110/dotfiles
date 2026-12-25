from __future__ import annotations

import json

import pytest

from agent_toolkit._agents_server import handoff_next_action, manager, state
from agent_toolkit._common import session_registry
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import legacy_registry, manager_conversation
from agent_toolkit._testing.agents_server_support import install_backend
from agent_toolkit._testing.codex_provider_support import (
    ProviderClient,
    backend_with_client,
    clear_connections,
    publish_api_session,
    write_resume_rollout,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
async def test_provider_registry_lifecycle_and_public_projection(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    publish_api_session(tmp_path)
    for release in (None, "retention_expired", "stopped"):
        if release:
            legacy_registry.release("provider-thread", reason=release)
        async with manager.AgentsServerManager() as root:
            restored = manager_conversation.adopt(root, "provider-thread")
            assert restored.codex_model_provider == "paid-b"
            assert restored.codex_subscription_provider == "openai"
            public = json.dumps((await manager_conversation.show(root, "provider-thread")), ensure_ascii=False)
            assert "paid-b" not in public and "codex_model_provider" not in public


@pytest.mark.asyncio
async def test_restored_api_provider_ignores_changed_configuration(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    publish_api_session(tmp_path)
    legacy_registry.release("provider-thread", reason="stopped")
    clear_connections(monkeypatch)
    async with manager.AgentsServerManager() as root:
        client = ProviderClient()
        async with backend_with_client(monkeypatch, client, root) as backend:
            install_backend(root, "codex", backend)
            try:
                manager_conversation.adopt(root, "provider-thread")
                response = await root.send_message("provider-thread", "未完了の続き")
                assert response["delivery"] == "reply_started"
                assert client.connection == "paid-b"
                assert all(
                    params["modelProvider"] == "paid-b" for method, params in client.requests if method == "thread/resume"
                )
                assert not any(method == "account/rateLimits/read" for method, _ in client.requests)
                assert "paid-b" not in json.dumps(response)
            finally:
                await root.close()


@pytest.mark.asyncio
async def test_cancel_before_api_resume_keeps_provider(monkeypatch, tmp_path):
    publish_api_session(tmp_path)
    async with manager.AgentsServerManager() as root:
        restored = manager_conversation.adopt(root, "provider-thread")
        pending, _ = root._start_resume(restored, "未完了の続き", None)
        with pytest.raises(ActionableError, match="中断要求は未配送"):
            await root._cancel_pending_resume(pending, 1)
        assert "provider-thread" not in root.sessions
        session = root.expired_sessions["provider-thread"]
        assert session.turn_seq == restored.turn_seq
        assert session.codex_model_provider == "paid-b"
        assert session.codex_subscription_provider == "openai"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["stopped", "retention_expired"])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_subscription_registry_restores_after_release(monkeypatch, tmp_path, reason):
    legacy_registry.publish(
        "subscription-thread",
        state=legacy_registry.PublicationState.RESULT_COMPLETED,
        engine="codex",
        cwd=str(tmp_path),
        codex_model_provider="openai",
        codex_subscription_provider="openai",
    )
    legacy_registry.release("subscription-thread", reason=reason)
    async with manager.AgentsServerManager() as root:
        client = ProviderClient()
        async with backend_with_client(monkeypatch, client, root) as backend:
            install_backend(root, "codex", backend)
            try:
                manager_conversation.adopt(root, "subscription-thread")
                response = await root.send_message("subscription-thread", "サブスクリプションの続き")
                assert response["delivery"] == "reply_started"
                assert any(method == "thread/resume" for method, _ in client.requests)
            finally:
                await root.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["stopped", "retention_expired"])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_api_primary_registry_restores_after_release(monkeypatch, tmp_path, reason):
    legacy_registry.publish(
        "provider-thread",
        state=legacy_registry.PublicationState.RESULT_COMPLETED,
        engine="codex",
        cwd=str(tmp_path),
        codex_model_provider="paid-b",
    )
    legacy_registry.release("provider-thread", reason=reason)
    async with manager.AgentsServerManager() as root:
        client = ProviderClient()
        async with backend_with_client(monkeypatch, client, root) as backend:
            install_backend(root, "codex", backend)
            try:
                manager_conversation.adopt(root, "provider-thread")
                response = await root.send_message("provider-thread", "APIの続き")
                assert response["delivery"] == "reply_started"
                assert client.connection == "paid-b"
                assert root.sessions["provider-thread"].codex_subscription_provider is None
            finally:
                await root.close()


@pytest.mark.parametrize("lifecycle", ["released", "restarted", "settings", "legacy_migration"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_opaque_state_resume_uses_origin_in_every_lifecycle(monkeypatch, tmp_path, provider_environment, lifecycle):
    del provider_environment
    client = ProviderClient()
    record = tmp_path / "rollout.jsonl"
    client.rollout_path = record
    original = write_resume_rollout(
        record, "provider-thread", "openai", {"type": "reasoning", "encrypted_content": "fake-state"}
    )
    legacy_registry.publish(
        "provider-thread",
        state=legacy_registry.PublicationState.RESULT_COMPLETED,
        engine="codex",
        cwd=str(tmp_path),
        model="gpt-6-sol",
        model_type="codex:gpt-6-sol/high",
        effort="high",
        turn_seq=1,
        codex_model_provider=None if lifecycle == "settings" else "paid-b",
        codex_state_provider=None if lifecycle == "legacy_migration" else "openai",
        launch_info=session_registry.LaunchInfo(
            prompt="元の進捗を保つ", followup_prompts=("最後に検証する",), final_responses=((1, "編集済み"),)
        ),
    )
    if lifecycle == "released":
        legacy_registry.release("provider-thread", reason="stopped")
    if lifecycle == "settings":
        client.primary = "paid-b"
        clear_connections(monkeypatch)
    async with manager.AgentsServerManager() as root, backend_with_client(monkeypatch, client, root) as backend:
        install_backend(root, "codex", backend)
        manager_conversation.adopt(root, "provider-thread")
        response = await root.send_message("provider-thread", "残る工程")
        if lifecycle == "settings":
            assert response["delivery"] == "reply_started"
            assert [params["modelProvider"] for method, params in client.requests if method == "thread/resume"] == ["openai"]
            assert record.read_bytes() == original
            return
        assert response["delivery"] == "reply_failed"
        result = await manager_conversation.wait(root)
        assert "--handoff-from" in result["next_action"]
        restored = root.sessions["provider-thread"]
        assert dict(restored.final_responses)[1] == "編集済み"
        assert restored.followup_prompts == ("最後に検証する",)
        assert not any(method in {"thread/resume", "turn/start"} for method, _params in client.requests)
        assert record.read_bytes() == original


@pytest.mark.parametrize("record_kind", ["missing", "broken", "no_metadata", "unknown_source", "same_source"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_legacy_resume_requires_observed_state_compatibility(monkeypatch, tmp_path, record_kind):
    clear_connections(monkeypatch)
    client = ProviderClient()
    record = tmp_path / "rollout.jsonl"
    client.rollout_path = record
    opaque = {"type": "reasoning", "encrypted_content": "fake-state"}
    if record_kind == "broken":
        record.write_text('{"payload":', encoding="utf-8")
    elif record_kind == "no_metadata":
        record.write_text(json.dumps({"type": "response_item", "payload": opaque}) + "\n", encoding="utf-8")
    elif record_kind != "missing":
        write_resume_rollout(record, "thread-codex", "openai" if record_kind == "same_source" else None, opaque)
    async with backend_with_client(monkeypatch, client) as backend:
        resumed = await backend.resume("thread-codex", state.ResumePrompt("旧記録の継続"), str(tmp_path))
        expected = record_kind == "same_source"
        assert resumed.status == ("running" if expected else "failed")
        assert sum(method == "turn/start" for method, _params in client.requests) == int(expected)
        if not expected:
            action = handoff_next_action.result_next_action(
                {"engine": resumed.engine, "session_id": resumed.session_id, **resumed.previous_result()}
            )
            assert action is not None and "--handoff-from" in action


@pytest.mark.asyncio
async def test_verified_state_provider_survives_registry_release_and_restart(monkeypatch, tmp_path):
    legacy_registry.publish(
        "verified-thread",
        state=legacy_registry.PublicationState.RESULT_COMPLETED,
        engine="codex",
        cwd=str(tmp_path),
        codex_state_provider="paid-b",
    )
    legacy_registry.release("verified-thread", reason="stopped")
    async with manager.AgentsServerManager() as root:
        restored = manager_conversation.adopt(root, "verified-thread")
        assert restored.codex_state_provider == "paid-b"
        assert restored.codex_model_provider is None
        assert "codex_state_provider" not in json.dumps(await manager_conversation.show(root, "verified-thread"))
