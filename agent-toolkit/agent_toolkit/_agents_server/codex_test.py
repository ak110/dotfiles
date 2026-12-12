"""Codexの開始と設定変更を検証する。"""

from __future__ import annotations

import asyncio
import datetime
import json
import pathlib
import sys
import types
from asyncio.subprocess import Process
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import codex as subject
from agent_toolkit._agents_server import (
    codex_connections,
    codex_instructions,
    codex_providers,
    codex_start,
    codex_turns,
    service_io,
    shared_roots,
    state,
)
from agent_toolkit._agents_server.service_resources import ResourceBroker
from agent_toolkit._atk import codex_connection, config_resolution, config_settings
from agent_toolkit._common import (
    codex_fast_mode,
    process_identity,
    session_registry,
    usage_allocation,
    usage_permissions,
    usage_settings,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import late_descendant
from agent_toolkit._testing.agents_server_support import _complete
from agent_toolkit._testing.codex_backend_support import _completed_turn, _ProcessTierClient, _TierClient
from agent_toolkit._testing.codex_plugin_support import _owned_async_child
from agent_toolkit._testing.config_support import observe_stopping_subscriptions, zero_credit_cap

# backendの内部境界を直接検証する。
# pylint: disable=protected-access

pytestmark = pytest.mark.usefixtures("codex_stable_plugin_roots")


@pytest.fixture(autouse=True)
def _subscriptions() -> None:
    observe_stopping_subscriptions()


async def _tier_at(request, cwd, *, now, record_start=False, provider=None, **kwargs):
    decision = await codex_instructions._current_service_tier(request, cwd, provider=provider, now=now, **kwargs)
    with codex_fast_mode.outgoing_decision(provider, decision, now) as resolved:
        if record_start:
            codex_fast_mode.record_start_decision(now, resolved)
        return resolved.tier


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subscription", "provider", "account_type", "plan", "at_deadline", "tier"),
    [
        (True, "openai", "chatgpt", "business", False, "priority"),
        (None, "openai", "chatgpt", "team", False, "priority"),
        (True, "openai", "chatgpt", "team", True, "default"),
        (True, "openai", "chatgpt", "promax", False, "default"),
        (True, "openai", "chatgpt", "self_serve_business_usage_based", False, "default"),
        (False, "openai", "chatgpt", "business", False, "default"),
        (None, "payg", "chatgpt", "business", False, "default"),
        (True, "openai", "apiKey", "business", False, "default"),
        (True, "openai", "chatgpt", None, False, "default"),
    ],
)
async def test_auto_tier_requires_an_eligible_subscription(
    monkeypatch, subscription, provider, account_type, plan, at_deadline, tier
):
    end = datetime.datetime.fromisoformat("2027-01-01T00:00:00+09:00")
    now = end if at_deadline else end - datetime.timedelta(seconds=1)

    async def request(method, _params):
        if method == "config/read":
            return {"config": {"model_provider": provider}}
        return {"account": {"type": account_type, "planType": plan}}

    assert await _tier_at(request, ".", subscription=subscription, now=now) == tier


@pytest.mark.asyncio
async def test_only_start_records_auto_decision(tmp_path, monkeypatch):
    request = AsyncMock(return_value={"account": {"type": "chatgpt", "planType": "business"}})
    now = datetime.datetime(2026, 11, 26, tzinfo=datetime.UTC)
    assert await _tier_at(request, ".", subscription=True, now=now, record_start=True) == "priority"
    latest = codex_fast_mode.latest_start_decision()
    assert latest is not None
    assert latest[0] == now.isoformat()
    assert latest[1].tier == "priority"
    assert latest[1].automatic is True
    assert await _tier_at(request, ".", subscription=False, now=now) == "default"
    assert codex_fast_mode.latest_start_decision() == latest


@pytest.mark.parametrize("failure", ["body", "graceful-close"])
@pytest.mark.asyncio
async def test_owned_async_child_reclaims_process_on_failure(
    monkeypatch: pytest.MonkeyPatch, failure: str, tmp_path: pathlib.Path
) -> None:
    """利用失敗と正常終了待ちの失敗で、所有済みasyncio子とpipeを残さない。"""
    error_type = RuntimeError if failure == "body" else TimeoutError
    script = "import sys; sys.stdin.read()" if failure == "body" else late_descendant.held_source(tmp_path / "async.release")
    acquired: list[asyncio.subprocess.Process] = []
    with pytest.raises(error_type, match="検証中の失敗"):
        async with _owned_async_child(
            sys.executable,
            "-c",
            script,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        ) as process:
            acquired.append(process)
            if failure == "body":
                raise RuntimeError("検証中の失敗")
            communicate = process.communicate
            attempts = 0

            async def fail_once(*args: Any, **kwargs: Any) -> tuple[bytes, bytes]:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise TimeoutError("検証中の失敗")
                return await communicate(*args, **kwargs)

            monkeypatch.setattr(process, "communicate", fail_once)
    assert len(acquired) == 1
    assert acquired[0].returncode is not None
    assert acquired[0].stdin is not None and acquired[0].stdin.is_closing()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("existing", ["root", "running", "completed"])
@pytest.mark.asyncio
async def test_start_rejects_existing_thread_before_alias_and_client_registration(
    existing: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """重複threadは既存接続と状態を維持し、新規接続だけを回収して索引作成前に失敗する。"""
    async with subject.AppServerManager(root_session_id="tier-thread" if existing == "root" else "owner") as backend:
        old = state.SessionState("tier-thread", str(tmp_path), engine="codex")
        if existing == "completed":
            _complete(old)
        if existing != "root":
            backend.sessions[old.session_id] = old
        client = _TierClient()
        close = AsyncMock(return_value=[])
        monkeypatch.setattr(client, "close", close)
        monkeypatch.setattr(backend, "_ensure_client", AsyncMock(return_value=client))
        alias = Mock()
        monkeypatch.setattr(shared_roots, "write_host_alias", alias)
        with pytest.raises(ActionableError, match="duplicate session_id"):
            await backend.start("重複確認", str(tmp_path))
        if existing != "root":
            assert backend.sessions[old.session_id] is old
        assert not backend._clients
        close.assert_awaited_once()
        alias.assert_not_called()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("outcome", ["completed", "execution-failed", "start-failed", "ambiguous"])
@pytest.mark.parametrize("notification_first", [True, False])
@pytest.mark.asyncio
async def test_resume_retains_request_delivery(
    outcome: str, notification_first: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    async with subject.AppServerManager() as backend:
        client = _TierClient()
        original = client.request
        monkeypatch.setattr(backend, "_ensure_client", AsyncMock(return_value=client))

        async def complete() -> None:
            session = backend.sessions["resume-delivery"]
            session.agent_message = "状態: completed"
            event = _completed_turn(session)
            event["params"]["turn"]["id"] = "resume-turn"
            if outcome == "execution-failed":
                event["params"]["turn"].update(status="failed", error={"message": "execution failed"})
            await backend._handle_notification(event)

        async def request(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            if method == "thread/archive":
                assert params == {"threadId": "resume-delivery"}
                return {}
            if method != "turn/start":
                return await original(method, params, **kwargs)
            if outcome == "start-failed":
                raise subject.JsonRpcResponseError(method, -32600, "request rejected")
            if outcome == "ambiguous":
                raise TimeoutError("response lost")
            response = await original(method, params, **kwargs)
            response["turn"]["id"] = "resume-turn"
            if notification_first:
                await complete()
            return response

        monkeypatch.setattr(client, "request", request)
        prompt = state.ResumePrompt("再開")
        session = await backend.resume("resume-delivery", prompt, str(tmp_path))
        expected = {"start-failed": "reply_failed", "ambiguous": "reply_ambiguous"}.get(outcome, "reply_started")
        assert prompt.delivery == expected
        if outcome in {"completed", "execution-failed"}:
            if not notification_first:
                await complete()
            assert session.status == ("failed" if outcome == "execution-failed" else "completed")
            assert prompt.delivery == "reply_started"
        elif outcome == "ambiguous":
            assert session.turn_start_ambiguous
        else:
            assert session.status == "failed"


@pytest.mark.asyncio
async def test_start_and_resume_record_owner_and_app_server_processes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_settings, "config_dir", lambda: tmp_path / "config")
    owner = session_registry.owner_process()
    assert owner is not None
    expected = [owner] * 2
    record = session_registry.registry_directory() / "tier-thread.json"
    client = _ProcessTierClient(owner.pid)
    async with subject.AppServerManager({}, asyncio.Condition(), publish_registry=True) as manager:
        monkeypatch.setattr(manager, "_ensure_client", AsyncMock(return_value=client))

        await manager.start("開始", str(tmp_path))
        recorded = json.loads(record.read_text(encoding="utf-8"))["processes"]
        assert [process_identity.ProcessIdentity.parse(item) for item in recorded] == expected

        record.unlink()
        async with subject.AppServerManager({}, asyncio.Condition(), publish_registry=True) as restarted:
            monkeypatch.setattr(restarted, "_ensure_client", AsyncMock(return_value=client))
            await restarted.resume("tier-thread", state.ResumePrompt("再開"), str(tmp_path))
            recorded = json.loads(record.read_text(encoding="utf-8"))["processes"]
            assert [process_identity.ProcessIdentity.parse(item) for item in recorded] == expected


def _allocate_fast(
    monkeypatch: pytest.MonkeyPatch,
    fast: bool | None,
    *,
    stage: usage_allocation.Stage = "execute",
    model: str = "sol",
    instant: datetime.datetime | None = None,
) -> None:
    usage_settings.record_metadata("codex", {"account": "codex-a", "contract": "pro"})
    candidate = usage_allocation.Candidate(
        account="codex-a", stage=stage, engine="codex", model=model, payment=usage_permissions.Payment.SUBSCRIPTION, fast=fast
    )
    stamp = (instant or datetime.datetime.now(datetime.UTC)).timestamp()
    decision = usage_allocation.Decision(reason="fixture", next_review_at=stamp + 300, candidates=(candidate,))
    saved = usage_allocation.SavedDecision(
        revisions=usage_allocation.Revisions(), revision=1, updated_at=stamp, decision=decision
    )
    monkeypatch.setattr(config_resolution, "_allocation_snapshot", lambda: usage_allocation.Snapshot(last_decision=saved))


@pytest.mark.asyncio
@pytest.mark.parametrize(("initial", "expired"), [(True, False), (False, False), (True, True)])
async def test_allocation_changes_apply_to_new_reply_and_restored_turns(
    initial: bool, expired: bool, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_settings, "config_dir", lambda: tmp_path / "config")
    usage_settings.record_metadata("codex", {"account": "codex-a", "billing_account": "codex-a", "contract": "pro"})
    _allocate_fast(monkeypatch, initial)
    client = _TierClient()
    async with subject.AppServerManager({}, asyncio.Condition(), publish_registry=True) as manager:
        monkeypatch.setattr(manager, "_ensure_client", AsyncMock(return_value=client))
        session = await manager.start("開始", str(tmp_path), "gpt-6-sol", "medium", model_type="execute")
        tier = "priority" if initial else "default"
        assert [method for method, _params in client.requests] == ["thread/start", "turn/start"]
        assert all(params["serviceTier"] == tier for _method, params in client.requests)
        assert session.fast_mode is initial
        recorded = codex_fast_mode.latest_start_decision()
        assert recorded is not None and recorded[1].source == "allocation" and recorded[1].automatic is False
        session.status = "completed"
        session.record_turn_completed()
        session.touch()
        _allocate_fast(monkeypatch, not initial)
        client.requests.clear()
        reply = await manager.send_message(session, "続行")
        assert reply["delivery"] == "reply_started"
        assert all(params["serviceTier"] == ("default" if initial else "priority") for _method, params in client.requests)
        assert session.fast_mode is (not initial)

        instant = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=6) if expired else None
        _allocate_fast(monkeypatch, initial, instant=instant)
        restored_client = _TierClient()
        async with subject.AppServerManager({}, asyncio.Condition()) as restarted:
            monkeypatch.setattr(restarted, "_ensure_client", AsyncMock(return_value=restored_client))
            restored = await restarted.resume(
                session.session_id,
                state.ResumePrompt("再開"),
                str(tmp_path),
                session.model,
                session.effort,
                model_type="execute",
                turn_seq=session.turn_seq,
                fast_mode=session.fast_mode,
            )
            assert [method for method, _params in restored_client.requests] == ["thread/read", "thread/resume", "turn/start"]
            assert all(
                params["serviceTier"] == ("default" if expired else tier)
                for method, params in restored_client.requests
                if method in {"thread/resume", "turn/start"}
            )
            assert restored.fast_mode is (initial and not expired)


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", ["true", "false", "auto"])
@pytest.mark.parametrize(
    ("allocated", "stage", "model", "plan", "tier", "source"),
    [
        (None, "execute", "sol", "business", "priority", "current"),
        (None, "execute", "sol", "plus", "default", "current"),
        (True, "execute", "sol", "plus", "priority", "allocation"),
        (False, "execute", "sol", "business", "default", "allocation"),
        (True, "execute", "gpt-6-sol", "plus", "priority", "allocation"),
        (True, "review", "sol", "business", "priority", "current"),
        (True, "execute", "luna", "plus", "default", "current"),
    ],
)
async def test_allocation_decides_speed_and_otherwise_same_price_period_decides(
    monkeypatch: pytest.MonkeyPatch,
    legacy: str,
    allocated: bool | None,
    stage: usage_allocation.Stage,
    model: str,
    plan: str,
    tier: str,
    source: str,
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_FAST_MODE", legacy)
    now = datetime.datetime.fromisoformat("2027-01-01T00:00:00+09:00") - datetime.timedelta(seconds=1)
    _allocate_fast(monkeypatch, allocated, stage=stage, model=model, instant=now)
    request = AsyncMock(return_value={"account": {"type": "chatgpt", "planType": plan}})
    decision = await codex_instructions._current_service_tier(
        request, ".", subscription=True, provider="openai", now=now, stage="execute", model="gpt-6-sol"
    )
    assert (decision.tier, decision.source) == (tier, source)
    assert decision.automatic is (source != "allocation")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "source"),
    [
        ("workspace", "unavailable"),
        ("provider", "unavailable"),
        ("identity", "unavailable"),
        ("expiry", "unavailable"),
        ("plan", "current"),
        ("logout", "current"),
        ("end", "current"),
        ("api", "current"),
    ],
)
async def test_auto_tier_never_reuses_across_changed_conditions(tmp_path, monkeypatch, change, source):
    now = datetime.datetime.fromisoformat("2026-12-31T23:50:00+09:00")
    routing = {"chatgptAccountId": "first"}
    auth = {"workspaceRouting": routing, "account": {"type": "chatgpt", "planType": "business"}}
    request = AsyncMock(side_effect=AssertionError("接続選択で取得済み"))
    assert (
        await codex_fast_mode.auto_service_tier(request, ".", subscription=True, now=now, provider="openai", auth=auth)
    ).tier == "priority"
    request.assert_not_awaited()

    async def failed(method, _params):
        if method == "account/read":
            if change == "plan":
                return {**auth, "account": {"type": "chatgpt", "planType": "plus"}}
            if change == "logout":
                return {"account": None}
            raise OSError
        assert method == "account/rateLimits/read"
        if change == "identity":
            return {}
        return {"accountId": "other" if change == "workspace" else "first"}

    later = now + datetime.timedelta(minutes={"end": 10, "expiry": 5}.get(change, 0))
    result = await codex_fast_mode.auto_service_tier(
        failed,
        ".",
        subscription=change != "api",
        now=later,
        provider="other" if change == "provider" else "openai",
    )
    assert (result.tier, result.source) == ("default", source)


@pytest.mark.asyncio
async def test_auto_tier_sends_priority_on_start_turn_and_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_fast_mode, "_RETRY_ATTEMPT_SECONDS", 0.02)
    end = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
    monkeypatch.setattr(codex_fast_mode, "_FREE_FAST_MODE_PERIODS", ((frozenset({"business"}), end, ""),))
    auth = {"workspaceRouting": {"chatgptAccountId": "workspace"}, "account": {"type": "chatgpt", "planType": "business"}}
    plans = iter([auth, OSError(), auth, TimeoutError(), TimeoutError(), auth])
    config_reads = 0
    client = _TierClient()
    original = client.request

    async def request(method, params=None, **kwargs):
        nonlocal config_reads
        if method == "config/read":
            config_reads += 1
            if config_reads > 2:
                raise OSError("不要な再取得")
            return {"config": {"model_provider": "openai"}}
        if method == "account/rateLimits/read":
            return {"accountId": "workspace", "rateLimits": {"individualLimit": zero_credit_cap()}}
        if method == "account/read":
            answer = next(plans)
            if isinstance(answer, TimeoutError):
                await asyncio.sleep(60)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return await original(method, params, **kwargs)

    monkeypatch.setattr(client, "request", request)
    async with subject.AppServerManager({}, asyncio.Condition()) as manager:
        monkeypatch.setattr(manager, "_ensure_client", AsyncMock(return_value=client))
        session = await manager.start("開始", str(tmp_path))
        thread_id = session.session_id
    async with subject.AppServerManager({}, asyncio.Condition()) as restarted:
        monkeypatch.setattr(restarted, "_ensure_client", AsyncMock(return_value=client))
        await restarted.resume(thread_id, state.ResumePrompt("再開"), str(tmp_path), state_provider="openai")
        sent = [
            (method, params["serviceTier"])
            for method, params in client.requests
            if method in {"thread/start", "turn/start", "thread/resume"}
        ]
        assert sent == [(method, "priority") for method in ("thread/start", "turn/start", "thread/resume", "turn/start")]
        latest = codex_fast_mode.latest_start_decision()
        assert latest is not None and latest[1].source == "previous"
        assert config_reads == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["exception", "timeout"])
async def test_managed_start_and_order_change_keep_verified_subscription(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(codex_fast_mode, "_RETRY_ATTEMPT_SECONDS", 0.01)
    monkeypatch.setattr(codex_providers, "has_provider_configuration", lambda: True)
    connection = codex_providers.codex_connection
    monkeypatch.setattr(connection, "provider_entries", lambda _role: (("subscription", "openai"), ("payg", "paid")))
    monkeypatch.setattr(connection, "subscription_provider_for", lambda value: "openai" if value == "openai" else None)
    monkeypatch.setattr(connection, "outside_order", lambda provider, *_args, **_kwargs: provider != "openai")
    monkeypatch.setattr(codex_providers, "independent_api_auth", lambda _definition: True)
    end = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
    monkeypatch.setattr(codex_fast_mode, "_FREE_FAST_MODE_PERIODS", ((frozenset({"business"}), end, ""),))
    client = _TierClient()
    original = client.request
    rpc_client = cast(subject.JsonRpcProcess, client)
    fail = False
    logged_out = False
    workspace = "workspace"

    async def request(method, params=None, **kwargs):
        if method == "config/read":
            return {"config": {"model_provider": "openai", "model_providers": {"paid": {}}}}
        if method == "account/rateLimits/read":
            return {"accountId": workspace, "rateLimits": {"individualLimit": zero_credit_cap()}}
        if method == "thread/unsubscribe":
            return {"status": "notLoaded"}
        if method == "account/read":
            if logged_out:
                return {"account": None}
            if fail:
                if failure == "timeout":
                    await asyncio.sleep(60)
                raise OSError("account/read")
            return {"account": {"type": "chatgpt", "planType": "business"}, "workspaceRouting": {"chatgptAccountId": workspace}}
        response = await original(method, params, **kwargs)
        if method == "thread/start" and params is not None:
            response["modelProvider"] = params["modelProvider"]
        return response

    monkeypatch.setattr(client, "request", request)
    async with subject.AppServerManager({}, asyncio.Condition()) as manager:
        monkeypatch.setattr(manager, "_ensure_client", AsyncMock(return_value=client))
        await manager._start_thread(rpc_client, str(tmp_path), None, "delegate")
        fail = True
        _thread, selection, *_ = await manager._start_thread(rpc_client, str(tmp_path), None, "delegate")
        assert selection is not None and selection.candidates == ("paid",)
        assert [params["serviceTier"] for method, params in client.requests if method == "thread/start"] == ["priority"] * 2
        latest = codex_fast_mode.latest_start_decision()
        assert latest is not None and latest[1].source == "previous"
        resumed = await manager.resume("tier-thread", state.ResumePrompt("再開"), str(tmp_path), state_provider="openai")
        assert [params["serviceTier"] for method, params in client.requests if method in {"thread/resume", "turn/start"}] == [
            "priority",
            "priority",
        ]
        resumed.record_turn_completed()
        resumed.codex_model_provider = "paid"
        resumed.codex_subscription_provider = None
        resumed.codex_attempted_provider_ids.clear()
        assert await manager._switch_provider(resumed, client)
        assert client.requests[-1][0] == "thread/resume"
        assert client.requests[-1][1]["serviceTier"] == "priority"
        entries = (("payg", "paid"), ("subscription", "openai"))
        monkeypatch.setattr(connection, "provider_entries", lambda _role: entries)
        await manager._start_thread(rpc_client, str(tmp_path), None, "delegate")
        assert client.requests[-1][1]["modelProvider"] == "paid"
        assert client.requests[-1][1]["serviceTier"] == "default"
        fail = False
        await manager._start_thread(rpc_client, str(tmp_path), None, "delegate")
        assert client.requests[-1][1]["modelProvider"] == "paid"
        entries = (("subscription", "openai"),)
        logged_out = True
        with pytest.raises(codex_start.StartCandidateUnavailable, match="利用可能な接続がありません"):
            await manager._start_thread(rpc_client, str(tmp_path), None, "delegate")
        logged_out = False
        fail = True
        await manager._start_thread(rpc_client, str(tmp_path), None, "delegate")
        assert client.requests[-1][1]["serviceTier"] == "default"
        fail = False
        await manager._start_thread(rpc_client, str(tmp_path), None, "delegate")
        assert client.requests[-1][1]["serviceTier"] == "priority"
        fail = True
        workspace = "different"
        await manager._start_thread(rpc_client, str(tmp_path), None, "delegate")
        assert client.requests[-1][1]["serviceTier"] == "default"
        workspace = ""
        with pytest.raises(subject.AppServerError, match="現在のCodex認証を確認できない"):
            await manager._start_thread(rpc_client, str(tmp_path), None, "delegate")


@pytest.mark.asyncio
async def test_separate_api_connection_does_not_clear_subscription_success(tmp_path, monkeypatch):
    now = datetime.datetime(2026, 11, 26, tzinfo=datetime.UTC)
    auth = {"workspaceRouting": {"chatgptAccountId": "same"}, "account": {"type": "chatgpt", "planType": "business"}}
    request = AsyncMock()
    await codex_fast_mode.auto_service_tier(request, ".", subscription=True, provider="openai", now=now, auth=auth)
    await codex_fast_mode.auto_service_tier(request, ".", subscription=False, provider="paid", now=now)
    result = await codex_fast_mode.auto_service_tier(
        request, ".", subscription=True, provider="openai", now=now, quota_workspace="same"
    )
    request.assert_not_awaited()
    assert (result.tier, result.source) == ("priority", "previous")


@pytest.mark.parametrize("method", ["thread/start", "thread/resume", "turn/start"])
@pytest.mark.parametrize("change", ["plus", "logout"])
@pytest.mark.asyncio
async def test_newer_auth_is_applied_before_each_send(tmp_path, monkeypatch, method, change):
    monkeypatch.setattr(codex_providers, "has_provider_configuration", lambda: False)
    end = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
    monkeypatch.setattr(codex_fast_mode, "_FREE_FAST_MODE_PERIODS", ((frozenset({"business"}), end, ""),))
    client = _TierClient()
    original = client.request

    async def request(rpc, params=None, **kwargs):
        if rpc == "config/read":
            return {"config": {"model_provider": "openai"}}
        if rpc == "account/read":
            return {"account": {"type": "chatgpt", "planType": "business"}, "workspaceRouting": {"chatgptAccountId": "same"}}
        return await original(rpc, params, **kwargs)

    async def prepare(*args, **kwargs):
        decision = await codex_instructions._current_service_tier(*args, **kwargs)
        assert decision.tier == "priority"
        now = datetime.datetime.now(datetime.UTC)
        assert decision.observed_at is not None and now > decision.observed_at
        account = {"type": "chatgpt", "planType": "plus"} if change == "plus" else None
        await codex_fast_mode.observe_selection_auth(("openai",), {"account": account}, now)
        return decision

    owner = {"thread/start": codex_start, "thread/resume": codex_connections, "turn/start": codex_turns}[method]
    monkeypatch.setattr(owner, "_current_service_tier", prepare)
    monkeypatch.setattr(client, "request", request)
    async with subject.AppServerManager({}, asyncio.Condition()) as manager:
        rpc_client = cast(subject.JsonRpcProcess, client)
        session = state.SessionState("tier-thread", str(tmp_path), engine="codex", codex_state_provider="openai")
        if method == "thread/start":
            await manager._start_thread(rpc_client, str(tmp_path), None, "delegate")
        elif method == "thread/resume":
            await manager._resume_thread(session, rpc_client)
        else:
            await manager._start_turn(session, "続ける", rpc_client)
            assert session.fast_mode is False
        sent = [params["serviceTier"] for call, params in client.requests if call == method]
        assert sent == ["default"]
        if method != "turn/start":
            recorded = codex_fast_mode.latest_start_decision()
            assert recorded is not None and recorded[1].tier == "default"


@pytest.mark.parametrize("brokered", [False, True])
@pytest.mark.asyncio
async def test_transport_checks_generation_after_waiting_for_write_lock(tmp_path, monkeypatch, brokered):
    now = datetime.datetime.now(datetime.UTC)
    end = now + datetime.timedelta(hours=1)
    monkeypatch.setattr(codex_fast_mode, "_FREE_FAST_MODE_PERIODS", ((frozenset({"business"}), end, ""),))
    client = subject.JsonRpcProcess(AsyncMock(), AsyncMock())
    wire = []

    def write(data):
        body = json.loads(data)
        wire.append(body["params"]["serviceTier"])
        client._pending[body["id"]].set_result({"result": {}})

    process = types.SimpleNamespace(stdin=types.SimpleNamespace(write=write, drain=AsyncMock()))
    client.process = cast(Process, process)
    decision = await codex_fast_mode.auto_service_tier(
        client.request,
        ".",
        subscription=True,
        now=now,
        provider="openai",
        auth={"account": {"type": "chatgpt", "planType": "business"}, "workspaceRouting": {"chatgptAccountId": "same"}},
    )
    outgoing: subject.JsonRpcProcess | service_io.CodexResource = client
    if brokered:
        monkeypatch.setattr(client, "close", AsyncMock(return_value=[]))
        runtime = service_io.Runtime("test", {"generation": "test"}, ResourceBroker("test"))
        outgoing = service_io.CodexResource.create(runtime, lambda *_args: client, AsyncMock(), AsyncMock(), AsyncMock())
    params: dict[str, Any] = {}
    delivered: list[str] = []
    async with client._write_lock:
        pending = asyncio.create_task(
            codex_instructions._send_with_service_tier(
                outgoing,
                "turn/start",
                params,
                decision,
                provider="openai",
                on_sent=lambda: delivered.append(params["serviceTier"]),
            )
        )
        await asyncio.sleep(0)
        assert not pending.done() and not wire
        await codex_fast_mode.observe_selection_auth(("openai",), {"account": None}, now + datetime.timedelta(microseconds=1))
    async with asyncio.timeout(2):
        await pending
    assert wire == delivered == ["default"]
    if brokered:
        await outgoing.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subscription", "provider", "tier", "source", "with_payg"),
    [
        (True, "openai", "priority", "allocation", True),
        (False, "payg-fixture", "default", "allocation", True),
        (False, "unknown", "default", "current", True),
        (False, "unknown", "default", "current", False),
    ],
)
async def test_allocated_speed_applies_only_to_the_decided_connection(
    monkeypatch: pytest.MonkeyPatch, subscription: bool, provider: str, tier: str, source: str, with_payg: bool
) -> None:
    usage_settings.record_metadata("codex", {"account": "codex-a", "contract": "pro"})
    pairs = ((usage_permissions.Payment.SUBSCRIPTION, True), (usage_permissions.Payment.PAYG, False))
    candidates = tuple(
        usage_allocation.Candidate(account="codex-a", stage="execute", engine="codex", model="sol", payment=payment, fast=fast)
        for payment, fast in (pairs if with_payg else pairs[:1])
    )
    now = datetime.datetime.fromisoformat("2027-02-01T00:00:00+09:00")
    stamp = now.timestamp()
    decision = usage_allocation.Decision(reason="fixture", next_review_at=stamp + 300, candidates=candidates)
    saved = usage_allocation.SavedDecision(
        revisions=usage_allocation.Revisions(), revision=1, updated_at=stamp, decision=decision
    )
    monkeypatch.setattr(config_resolution, "_allocation_snapshot", lambda: usage_allocation.Snapshot(last_decision=saved))
    monkeypatch.setattr(codex_connection, "_api_providers", lambda: {"payg": "payg-fixture"})
    request = AsyncMock(return_value={"account": {"type": "chatgpt", "planType": "plus"}})
    decision_tier = await codex_instructions._current_service_tier(
        request, ".", subscription=subscription, provider=provider, now=now, stage="execute", model="gpt-6-sol"
    )
    assert (decision_tier.tier, decision_tier.source) == (tier, source)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["review", "price"])
async def test_fast_allocation_expires_at_review_or_price_change(monkeypatch, boundary):
    end = datetime.datetime.fromisoformat("2027-01-01T00:00:00+09:00")
    deadline = end if boundary == "price" else end - datetime.timedelta(minutes=5)
    before = deadline - datetime.timedelta(seconds=1 if boundary == "price" else 300)
    _allocate_fast(monkeypatch, True, instant=before)

    async def tier(now, effort="medium"):
        request = AsyncMock(return_value={"account": {"type": "chatgpt", "planType": "plus"}})
        return await codex_instructions._current_service_tier(
            request, ".", subscription=True, provider="openai", now=now, stage="execute", model="gpt-6-sol", effort=effort
        )

    active = await tier(before)
    assert active.tier == "priority"
    assert (await tier(before, "high")).tier == "default"
    assert (await tier(deadline)).tier == "default"
    with codex_fast_mode.outgoing_decision("openai", active, deadline) as sent:
        assert sent.tier == "default"
    if boundary == "price":
        _allocate_fast(monkeypatch, True, instant=deadline)
        assert (await tier(deadline)).tier == "priority"
