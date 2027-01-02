from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import (
    codex,
    codex_providers,
    codex_quota,
    codex_rpc,
    codex_start,
    codex_types,
    codex_weekly_reserve,
    handoff_next_action,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._atk import candidate_exclusions, codex_connection, config, config_resolution
from agent_toolkit._common import connection_limit, display_time, usage_allocation, usage_observation, usage_settings
from agent_toolkit._common.rejection import Check
from agent_toolkit._testing import limit_policies
from agent_toolkit._testing.agents_server_support import FakeBackend, _complete, _manager_with_fake, install_backend
from agent_toolkit._testing.codex_provider_support import (
    ProviderClient,
    backend_with_client,
    clear_connections,
    complete,
    set_connections,
)
from agent_toolkit._testing.config_support import observe_stopping_subscriptions, zero_credit_cap

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


class _ResetStartupClient(ProviderClient):
    def __init__(self, scenario):
        super().__init__()
        self.scenario = scenario
        self.quota_generation = 1
        self.quota_sequence = 0
        self.quota_binding = None
        self.quota_pending = []
        self.resets_at = int(time.time()) + 3600
        self.limits_reads = 0
        self.consume_count = 0
        self.consume_started = asyncio.Event()
        self.release_consume: asyncio.Event | None = None

    async def request_quota(self, method, params):
        self.requests.append((method, params))
        self.quota_sequence += 2
        start = codex_quota.Position(self.quota_generation, self.quota_sequence - 1, time.time())
        end = codex_quota.Position(self.quota_generation, self.quota_sequence, time.time())
        if method == "account/read":
            response = {
                "account": {"type": "chatgpt", "email": "synthetic@example.invalid", "planType": "pro"},
                "workspaceRouting": {"chatgptAccountId": "current-account"},
            }
        else:
            assert method == "account/rateLimits/read"
            self.limits_reads += 1
            if self.consume_count and self.scenario == "reread-lost":
                raise codex.AppServerError("lost read")
            response = {
                "accountId": "wrong" if self.scenario == "other-account" and self.limits_reads > 1 else "current-account",
                "ordinaryUsageAllowed": bool(self.consume_count) and self.scenario != "five-hour",
                "rateLimits": {
                    "limitId": "codex",
                    "individualLimit": zero_credit_cap(),
                    "primary": {
                        "usedPercent": 100 if self.scenario in {"five-hour", "five-hour-only"} else 1,
                        "resetsAt": self.resets_at,
                        "windowDurationMins": 300,
                    },
                    "secondary": {
                        "usedPercent": 1 if self.consume_count or self.scenario == "five-hour-only" else 100,
                        "resetsAt": (
                            self.resets_at
                            + int(self.scenario == "other-week" and self.limits_reads > 1)
                            + 604800 * int(self.scenario == "later-week-after-consume" and self.consume_count > 0)
                        ),
                        "windowDurationMins": 10080,
                    },
                },
                "rateLimitResetCredits": {"availableCount": 0 if self.scenario == "no-credit" else 1},
            }
        return codex_quota.Read(response, start, end)

    async def request_reset(self, method, params, *, generation):
        assert generation == self.quota_generation
        assert params.get("idempotencyKey")
        self.requests.append((method, params))
        self.consume_count += 1
        self.consume_started.set()
        if self.release_consume is not None:
            await self.release_consume.wait()
        if self.scenario == "consume-lost":
            raise codex.AppServerError("lost response")
        return {"outcome": "reset"}


@pytest.mark.parametrize("identity", ["known", "unknown", "unknown:prev", "save-error"])
@pytest.mark.asyncio
async def test_start_projects_authenticated_workspace_only(identity, monkeypatch, tmp_path, provider_environment):
    del provider_environment
    monkeypatch.setenv(connection_limit.ENV, "codex:subscription")
    raw = codex_rpc.JsonRpcProcess(AsyncMock(), AsyncMock())
    workspace = "known" if identity == "save-error" else identity

    class Client(_ResetStartupClient):
        async def request_quota(self, method, params):
            read = await super().request_quota(method, params)
            if method == "account/read":
                read.result["workspaceRouting"]["chatgptAccountId"] = workspace
            else:
                read.result["accountId"] = workspace
                read.result["ordinaryUsageAllowed"] = True
                read.result["rateLimits"]["secondary"]["usedPercent"] = 0
            return read

        async def record_allocation(self, generation, observation):
            if identity == "save-error":
                raise OSError("synthetic failure")
            await raw.record_allocation(generation, observation)

    client = Client("subscription")
    client.quota_generation = raw.quota_generation
    usage_settings.record_metadata(
        "codex",
        {
            "account": "known",
            "contract": "pro",
            "billing_account": "known",
            "billing_observed_at": time.time(),
            "individual_limit": zero_credit_cap(),
        },
    )
    store = usage_allocation.Store(usage_observation.state_dir(), f"local:{usage_settings.context_id()}")
    before = store.snapshot()
    identified = workspace == "known"
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("通常の作業", str(tmp_path))
        if identified:
            await complete(backend, session)
        else:
            assert session.status == "failed" and "利用を許可していない支払い区分" in str(session.error)
    methods = [method for method, _ in client.requests]
    assert session.codex_model_provider == "openai"
    assert methods.count("account/rateLimits/read") == methods.count("thread/start") == 1
    assert methods.count("turn/start") == int(identified)
    assert client.consume_count == 0
    after = store.snapshot()
    if identity == "known":
        (row,) = after.observations
        assert row.account == "known" and row.windows
        assert [(window.window_id, window.used_percent) for window in row.windows] == [
            ("codex:primary", 1),
            ("codex:secondary", 0),
        ]
    else:
        assert after == before


@pytest.mark.parametrize(("scenario", "limit_type"), [("exhausted", "seven_day"), ("five-hour-only", "five_hour")])
@pytest.mark.asyncio
async def test_fallback_records_the_quota_origin_without_exposing_account(
    scenario, limit_type, monkeypatch, tmp_path, provider_environment
):
    del provider_environment
    set_connections(monkeypatch, "subscription")
    limit_policies.use(monkeypatch, "codex", wait="never")
    monkeypatch.setattr(
        config,
        "parse_unresolved_model_candidates",
        lambda *_a, **_kw: [("codex", "gpt-6.2-sol", "high"), ("claude", "fallback", "medium")],
    )
    client = _ResetStartupClient(scenario)
    async with (
        _manager_with_fake("claude") as (manager, _),
        backend_with_client(monkeypatch, client, root=manager) as backend,
    ):
        real_backend = manager._backend
        monkeypatch.setattr(manager, "_backend", lambda engine: backend if engine == "codex" else real_backend(engine))
        result = await manager.start("execute", "作業", str(tmp_path))
        assert result["engine"] == "claude" and result["launch_preference"]["reason"] == "usage_limit"
        assert "current-account" not in repr(result)
        origin = manager.sessions[result["session_id"]].preferred_codex_quota
        assert origin is not None
        assert origin["limit_type"] == limit_type
        assert (origin["account"], origin["provider"], origin["contract"], origin["weekly_id"], origin["resets_at"]) == (
            "current-account",
            "openai",
            "pro",
            "codex:secondary",
            client.resets_at,
        )
        pending = manager.sessions[result["session_id"]]
        _complete(pending)
        request_quota = client.request_quota

        async def recovered_request(method, params):
            read = await request_quota(method, params)
            if method == "account/rateLimits/read":
                read.result["ordinaryUsageAllowed"] = True
                read.result["rateLimits"]["primary"]["usedPercent"] = 10
                read.result["rateLimits"]["secondary"]["usedPercent"] = 10
            return read

        monkeypatch.setattr(client, "request_quota", recovered_request)
        continuation = await manager.send_message(pending.session_id, "残る作業")
        assert continuation["delivery"] == "reply_handoff_required"
        assert continuation["handoff_reason"] == "preferred_recovered"
    assert client.consume_count == 0


@pytest.mark.parametrize(
    ("scenario", "recovered"),
    [
        ("same-week", True),
        ("weekly-only", True),
        ("weekly-only-after-both", True),
        ("weekly-only-exhausted", False),
        ("weekly-only-other-account", False),
        ("weekly-only-other-contract", False),
        ("weekly-only-after-five-hour", True),
        ("new-week", True),
        ("early-week", True),
        ("weekly-only-early", True),
        ("other-account", False),
        ("other-contract", False),
        ("old-observation", False),
        ("five-hour", False),
        ("wrong-short-window", False),
        ("expired-short-window", False),
        ("same-short-window", True),
        ("next-short-window", True),
        ("early-short-window", True),
        ("other-account-short-window", False),
        ("unavailable", False),
    ],
)
@pytest.mark.asyncio
async def test_quota_recovery_uses_the_exact_subscription_without_consumption(
    scenario, recovered, monkeypatch, tmp_path, provider_environment
):
    del provider_environment
    now = time.time()

    class RecoveryClient(_ResetStartupClient):
        async def request_quota(self, method, params):
            read = await super().request_quota(method, params)
            data = read.result
            if method == "account/read":
                if "other-account" in scenario:
                    data["workspaceRouting"]["chatgptAccountId"] = "other"
                if scenario.endswith("other-contract"):
                    data["account"]["planType"] = "plus"
            else:
                if scenario == "unavailable":
                    raise OSError("rate limits unavailable")
                if "other-account" in scenario:
                    data["accountId"] = "other"
                data["ordinaryUsageAllowed"] = True
                data["rateLimits"]["secondary"]["usedPercent"] = 10
                if scenario.startswith("weekly-only"):
                    limits = data["rateLimits"]
                    limits |= {"primary": limits["secondary"], "secondary": None}
                    if scenario == "weekly-only-exhausted":
                        limits["primary"]["usedPercent"] = 100
                if scenario == "wrong-short-window":
                    data["rateLimits"]["primary"]["windowDurationMins"] = 60
                if scenario == "expired-short-window":
                    data["rateLimits"]["primary"]["resetsAt"] = int(now) - 1
            if scenario == "old-observation" and read.completed is not None:
                read = replace(read, completed=replace(read.completed, observed_at=now - 100))
            return read

    client = RecoveryClient(scenario)
    origin: codex_types.QuotaOrigin = {
        "provider": "openai",
        "account": "current-account",
        "contract": "pro",
        "weekly_id": "codex:primary" if scenario == "weekly-only" else "codex:secondary",
        "observed_at": now - 10,
        "resets_at": (
            int(now - 1) if scenario in {"new-week", "next-short-window"} else client.resets_at - 1800 * ("early" in scenario)
        ),
    }
    if scenario.endswith("short-window") and scenario not in {"wrong-short-window", "expired-short-window"}:
        origin = {**origin, "limit_type": "five_hour"}
    if scenario == "weekly-only-after-five-hour":
        origin = {**origin, "limit_type": "five_hour", "resets_at": now + 60}
    async with backend_with_client(monkeypatch, client) as backend:
        assert await backend.recovered_quota(origin, str(tmp_path), "delegate", "execute") is recovered
    assert client.consume_count == 0
    assert [method for method, _ in client.requests].count("account/rateLimits/read") == 1
    assert all(method not in {"thread/start", "turn/start"} for method, _ in client.requests)


@pytest.mark.parametrize(("stamp", "clear"), [(995, True), (900, False), (1001, False)])
def test_weekly_recovery_cache_uses_paired_fresh_windows(monkeypatch, stamp, clear):
    origin: codex_types.QuotaOrigin = {
        "provider": "openai",
        "account": "current-account",
        "contract": "pro",
        "weekly_id": "codex:secondary",
        "observed_at": 800,
        "resets_at": 2000,
    }
    weekly = usage_observation.QuotaWindow(
        "codex", "current-account", "codex:secondary", 10, 2000, stamp, contract="pro", duration_seconds=604800
    )
    short = replace(weekly, window_id="codex:primary", duration_seconds=18000)
    metadata = {
        "ordinaryUsageAllowed": True,
        "account": "current-account",
        "contract": "pro",
        "observed_at": stamp,
    }
    windows = {"codex:primary": short, "codex:secondary": weekly}
    monkeypatch.setattr(usage_observation, "read_codex_quota", lambda *_args, **_kwargs: (windows, metadata))
    assert codex_start._stored_recovery(origin, 1000).recovered is clear
    metadata["observed_at"] = stamp - 1
    assert not codex_start._stored_recovery(origin, 1000).recovered
    metadata["observed_at"] = stamp
    windows["codex:primary"] = replace(short, used_percent=100)
    assert not codex_start._stored_recovery(origin, 1000).recovered
    windows["codex:primary"] = replace(short, observed_at=stamp - 1)
    assert not codex_start._stored_recovery(origin, 1000).recovered
    del windows["codex:primary"]
    assert codex_start._stored_recovery(origin, 1000).recovered is clear
    windows["codex:secondary"] = replace(weekly, used_percent=100)
    assert not codex_start._stored_recovery(origin, 1000).recovered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("primary", "account", "allowed", "expected"),
    [
        ("openai", "chatgpt", True, "openai"),
        ("openai", "chatgpt", False, "paid-b"),
        ("openai", "chatgpt", None, "openai"),
        ("openai", "apiKey", False, "paid-b"),
        ("openai", "amazonBedrock", False, "paid-b"),
        ("openai", "gcp", False, "paid-b"),
    ],
)
@pytest.mark.parametrize("launch_kind", ["delegate", "explore", "shell", "write"])
async def test_provider_environment_start(
    monkeypatch, tmp_path, provider_environment, primary, account, allowed, expected, launch_kind
):
    del provider_environment
    client = ProviderClient()
    client.primary, client.account_type, client.allowed = primary, account, allowed
    set_connections(monkeypatch, "subscription,payg")
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("元の作業", str(tmp_path), None, None, launch_kind=launch_kind)
        assert session.codex_model_provider == expected
        assert client.connection == expected
        assert all(params["cwd"] == str(tmp_path) for method, params in client.requests if method == "config/read")
        if primary != "openai" or account != "chatgpt":
            assert not any(method == "account/rateLimits/read" for method, _ in client.requests)
        if primary == "openai" and account == "chatgpt" and allowed is False:
            assert not any(method == "thread/resume" for method, _ in client.requests)
            assert [params["modelProvider"] for method, params in client.requests if method == "thread/start"] == ["paid-b"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("allowed", "snapshot", "failure", "expected"),
    [
        (False, "current-account", False, False),
        (True, "current-account", False, True),
        (None, "current-account", False, None),
        (True, "old-account", False, None),
        (True, "current-account", True, None),
    ],
)
async def test_provider_recovery_current_account(tmp_path, provider_environment, allowed, snapshot, failure, expected):
    del provider_environment
    client = ProviderClient()
    client.allowed, client.snapshot_id, client.usage_error = allowed, snapshot, failure
    selection = await codex_providers.select(client.request, str(tmp_path))
    assert selection.ordinary_usage_allowed is expected
    assert selection.candidates == ("paid-b",)


@pytest.mark.asyncio
async def test_explicit_openai_api_auth_is_preserved(tmp_path, provider_environment):
    del provider_environment
    client = ProviderClient()
    client.explicit_openai_api, client.allowed = True, False
    selection = await codex_providers.select(client.request, str(tmp_path))
    assert not selection.subscription
    assert not any(method == "account/rateLimits/read" for method, _ in client.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_response", [True, False])
@pytest.mark.parametrize("resume_provider_response", [True, False])
async def test_empty_provider_configuration_does_not_switch_to_unbudgeted_provider(
    monkeypatch, tmp_path, provider_response, resume_provider_response
):
    clear_connections(monkeypatch)
    observe_stopping_subscriptions()
    client = ProviderClient()
    original_request = client.request

    async def request(method, params=None, **kwargs):
        response = await original_request(method, params, **kwargs)
        if (method == "thread/start" and not provider_response) or (method == "thread/resume" and not resume_provider_response):
            response.pop("modelProvider", None)
        return response

    monkeypatch.setattr(client, "request", request)
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("通常の作業", str(tmp_path))
        assert session.codex_model_provider is None
        assert session.codex_subscription_provider is None
        await complete(backend, session)
        client.primary = "paid-b"
        response = await backend.send_message(session, "続き")
        assert response["delivery"] == "reply_started"
        assert client.connection == "openai"
        assert all(params["modelProvider"] == "openai" for method, params in client.requests if method == "thread/resume")


@pytest.mark.asyncio
async def test_provider_order_overrides_codex_default(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    client = ProviderClient()
    client.primary = "paid-b"
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("優先順の作業", str(tmp_path))
        assert client.connection == "openai"
        assert session.codex_subscription_provider == "openai"


@pytest.mark.asyncio
async def test_usage_limit_without_other_connection_is_candidate_unavailable(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    set_connections(monkeypatch, "subscription")
    limit_policies.use(monkeypatch, "codex", wait="five-hour")
    client = ProviderClient()
    client.allowed = False
    client.window_minutes = 10080
    async with backend_with_client(monkeypatch, client) as backend:
        with pytest.raises(codex.StartCandidateUnavailable) as raised:
            await backend.start("上限時の起動", str(tmp_path))
    error = raised.value
    assert error.scope == "candidate"
    for expected in (
        "provider=openai",
        "ordinaryUsageAllowed=false",
        "上限種別=seven_day",
        f"解除予定={display_time.format_display_time(1)}",
        "期間配分の上限の方針（wait=five-hour）",
        "他に利用可能なCodex接続先が無い",
    ):
        assert expected in error.reason
    assert "rejected" not in error.reason
    assert error.next_action is not None
    assert "解除予定" in error.next_action and "同じ工程名で再試行" in error.next_action and "認証" not in error.next_action
    assert not any(method == "thread/start" for method, _ in client.requests)
    assert candidate_exclusions.excludes_recorded("codex", error.reason)
    assert candidate_exclusions.quota_exclusion("codex", error.reason)


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["all_rejected", "primary_rejected", "connection_mismatch"])
async def test_start_abandonment_other_than_usage_limit_stays_error(
    monkeypatch, tmp_path, provider_environment, caplog, branch
):
    del provider_environment
    limit_policies.use(monkeypatch, "codex", wait="five-hour")
    client = ProviderClient()
    if branch == "all_rejected":
        client.allowed = False
        client.window_minutes = 10080
        client.reject.update({"paid-a", "paid-b"})
        client.reject_data = {"codexErrorInfo": "unauthorized", "providerDetails": {"token": "private-value"}}
    elif branch == "primary_rejected":
        client.reject.add("openai")
    else:
        client.start_mismatch = True
    caplog.set_level("INFO", logger="agent-toolkit.agents-server.codex")
    async with backend_with_client(monkeypatch, client) as backend:
        with pytest.raises(codex.AppServerError) as raised:
            await backend.start("拒否される起動", str(tmp_path))
    error = raised.value
    assert not isinstance(error, codex.StartCandidateUnavailable)
    message = str(error)
    started = [params["modelProvider"] for method, params in client.requests if method == "thread/start"]
    if branch == "all_rejected":
        assert raised.type is codex.AppServerError
        assert started == ["paid-b"]
        for provider in started:
            assert f'{provider}: code=-32600: thread/start: model is not accepted (codexErrorInfo="unauthorized")' in message
        assert "openai: 試していない" in message and "上限種別=seven_day" in message
        assert "private-value" not in message and "providerDetails" not in message
        assert (
            "Codex接続先の開始が拒否されました: provider=paid-b code=-32600 reason=thread/start: model is not accepted"
            ' codexErrorInfo="unauthorized"'
        ) in caplog.text
        assert "private-value" not in caplog.text
    elif branch == "primary_rejected":
        assert isinstance(error, codex.JsonRpcResponseError)
        assert started == ["openai"] and message == "thread/start: model is not accepted"
        assert "provider=openai code=-32600 reason=thread/start: model is not accepted" in caplog.text
    else:
        assert raised.type is codex.AppServerError
        assert message == "thread/start did not confirm the requested connection"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payg", "account", "expected"),
    [
        ("", "chatgpt", ["openai"]),
        ("paid-b", "apiKey", ["paid-b"]),
        ("paid-b", "chatgpt", ["openai", "paid-b"]),
    ],
)
async def test_select_follows_order_and_skips_unconfigured_kinds(
    monkeypatch, tmp_path, provider_environment, payg, account, expected
):
    del provider_environment
    set_connections(monkeypatch, "subscription,payg", payg=payg)
    client = ProviderClient()
    client.account_type = account
    selection = await codex_providers.select(client.request, str(tmp_path))
    assert [selection.primary, *selection.candidates] == expected


@pytest.mark.asyncio
async def test_payg_is_selected_only_when_listed(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    clear_connections(monkeypatch)
    monkeypatch.setenv(config._config_env_name("codex_payg_provider"), "paid-b")
    client = ProviderClient()
    selection = await codex_providers.select(client.request, str(tmp_path))
    assert (selection.primary, selection.candidates) == ("openai", ())
    client.account_type = "apiKey"
    with pytest.raises(ValueError, match="codex_payg_weekly_budget_usd"):
        await codex_providers.select(client.request, str(tmp_path))


@pytest.mark.asyncio
async def test_api_key_account_excludes_subscription_with_diagnostic(monkeypatch, tmp_path, provider_environment, caplog):
    del provider_environment
    set_connections(monkeypatch, "subscription,payg")
    client = ProviderClient()
    client.account_type = "apiKey"
    selection = await codex_providers.select(client.request, str(tmp_path))
    assert selection.primary == "paid-b" and not selection.subscription
    assert selection.diagnostics == (codex_connection.API_KEY_SUBSCRIPTION_DIAGNOSTIC,)
    assert "codex_payg_provider openai" in caplog.text


@pytest.mark.asyncio
async def test_session_hands_off_when_its_kind_leaves_the_order(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    set_connections(monkeypatch, "subscription,payg")
    client = ProviderClient()
    client.allowed = False
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("従量課金の作業", str(tmp_path))
        assert session.codex_model_provider == "paid-b"
        await complete(backend, session)
        set_connections(monkeypatch, "subscription")
        client.allowed = True
        response = await backend.send_message(session, "続き")
        assert response["delivery"] == "reply_failed" and session.codex_model_provider == "paid-b"
        action = handoff_next_action.result_next_action(
            {"engine": session.engine, "session_id": session.session_id, **session.previous_result()}
        )
        assert action is not None and "--handoff-from" in action
    assert not any(method == "thread/resume" for method, _ in client.requests)


@pytest.mark.asyncio
async def test_explicit_codex_connection_never_changes_to_another_provider(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    client = ProviderClient()
    client.allowed = True
    set_connections(monkeypatch, "subscription,payg")
    monkeypatch.setenv(connection_limit.ENV, "codex:subscription")
    selected = await codex_providers.select(client.request, str(tmp_path))
    assert selected.primary == "openai"
    assert selected.candidates == ()
    with pytest.raises(ValueError, match="一致しません"):
        await codex_providers.select(client.request, str(tmp_path), primary="paid-b")
    client.account_type = "apiKey"
    with pytest.raises(ValueError, match="認証を確認できません"):
        await codex_providers.select(client.request, str(tmp_path))


@pytest.mark.asyncio
async def test_unknown_auth_precedes_denial_from_unavailable_usage(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    monkeypatch.setenv(connection_limit.ENV, "codex:subscription")
    monkeypatch.setattr(config_resolution, "allocation_kinds", lambda engine: frozenset())
    request = AsyncMock(side_effect=[{"config": {}}, TimeoutError(), TimeoutError(), TimeoutError()])
    with pytest.raises(codex.StartCandidateUnavailable, match="再試行"):
        await codex_providers.select(request, str(tmp_path))


@pytest.mark.parametrize("primary", [None, "openai"])
@pytest.mark.parametrize("account", [None, {"type": "apiKey"}, {"type": "amazonBedrock"}, {"type": "gcp"}])
@pytest.mark.asyncio
async def test_subscription_only_rejects_missing_auth(monkeypatch, tmp_path, provider_environment, primary, account):
    del provider_environment
    monkeypatch.setenv(connection_limit.ENV, "codex:subscription")
    request = AsyncMock(side_effect=[{"config": {}}, {"account": account}])
    with pytest.raises(ValueError) as raised:
        await codex_providers.select(request, str(tmp_path), primary=primary)
    assert Check.AUTHORITY in str(raised.value)


@pytest.mark.parametrize("primary", [None, "openai"])
@pytest.mark.parametrize("quota", [TimeoutError(), OSError(), {"accountId": []}])
@pytest.mark.parametrize(
    ("failure", "error_type"),
    [
        (TimeoutError(), "TimeoutError"),
        (OSError("access_token=synthetic-token-value"), "OSError"),
        ({"account": {}}, "ValueError"),
    ],
)
@pytest.mark.asyncio
async def test_subscription_only_can_retry_unknown_auth(
    monkeypatch, tmp_path, provider_environment, primary, quota, failure, error_type
):
    del provider_environment
    monkeypatch.setenv(connection_limit.ENV, "codex:subscription")
    request = AsyncMock(side_effect=[{"config": {}}, failure, failure, quota])
    with pytest.raises(codex.StartCandidateUnavailable) as raised:
        await codex_providers.select(request, str(tmp_path), primary=primary)
    reason = raised.value.reason
    assert "account/read" in reason and error_type in reason and "再試行" in reason
    assert Check.AUTHORITY not in reason and "synthetic-token-value" not in reason
    request.assert_awaited_with("account/rateLimits/read", {})


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["subscription", "payg", "credits"])
async def test_competing_subscription_quota_does_not_gate_exact_api_connection(monkeypatch, kind):
    quota = Mock(return_value=(True, SimpleNamespace(reached=True, describe=lambda: "サブスクリプション週次枠")))
    monkeypatch.setattr(codex_weekly_reserve, "_observed", quota)
    monkeypatch.setattr(codex_weekly_reserve, "refresh_stale", AsyncMock())
    monkeypatch.setenv(connection_limit.ENV, f"codex:{kind}")
    if kind == "subscription":
        with pytest.raises(codex_weekly_reserve.StartCandidateUnavailable, match="週次枠"):
            await codex_weekly_reserve.check_start("delegate")
        quota.assert_called_once()
    else:
        await codex_weekly_reserve.check_start("delegate")
        quota.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", ["0", "unlimited"])
async def test_exact_payg_still_requires_its_budget_and_auth(monkeypatch, tmp_path, provider_environment, budget):
    del provider_environment
    client = ProviderClient()
    set_connections(monkeypatch, "subscription,payg")
    monkeypatch.setenv(connection_limit.ENV, "codex:payg")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", budget)
    if budget == "0":
        with pytest.raises(ValueError, match="週予算"):
            await codex_providers.select(client.request, str(tmp_path))
        return
    result = await codex_providers.select(client.request, str(tmp_path))
    assert (result.primary, result.candidates, result.subscription) == ("paid-b", (), False)
    monkeypatch.delenv("TEST_PROVIDER_KEY")
    with pytest.raises(ValueError, match="認証を確認できません"):
        await codex_providers.select(client.request, str(tmp_path))


@pytest.mark.asyncio
async def test_unusable_subscription_at_selection_falls_back_to_claude(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    set_connections(monkeypatch, "subscription")
    candidates = [("codex", "gpt-test", "medium"), ("claude", "opus[1m]", "medium")]
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: candidates)
    client = ProviderClient()
    client.account_type = "apiKey"
    async with _manager_with_fake("claude") as (root, claude), backend_with_client(monkeypatch, client, root) as backend:
        install_backend(root, "codex", backend)
        result = await root.start("execute", "作業", str(tmp_path))
        assert result["engine"] == "claude" and len(claude.start_calls) == 1
        assert "利用可能な接続がありません" in result["excluded_candidates"][0]["reason"]
        assert not any(method == "thread/start" for method, _ in client.requests)


@pytest.mark.asyncio
async def test_existing_thread_without_providers_preserves_rejection(monkeypatch, tmp_path, provider_environment):
    from agent_toolkit._agents_server import state

    del provider_environment
    client = ProviderClient()
    for module in (config, config_resolution):
        monkeypatch.setattr(module, "connection_order", lambda *args, **kwargs: ())
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.resume("thread-codex", state.ResumePrompt("継続"), str(tmp_path), model_provider="paid-b")
        assert session.error["message"].startswith("Codex connection rejected the request")
        assert "paid-b" not in session.error["message"]
        assert session.codex_model_provider == "paid-b"
        assert not any(method in {"thread/start", "turn/start"} for method, _ in client.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [RuntimeError("refresh failed: access_token=synthetic-token-value"), ValueError("no account")]
)
async def test_unconfirmed_auth_excludes_codex_so_the_next_engine_starts(tmp_path, provider_environment, failure):
    del provider_environment

    class Client(ProviderClient):
        async def request(self, method, params=None, **kwargs):
            if method == "account/read":
                raise failure
            return await super().request(method, params, **kwargs)

    client = Client()
    client.usage_error = True
    with pytest.raises(codex.StartCandidateUnavailable) as raised:
        await codex_providers.select(client.request, str(tmp_path))
    assert raised.value.scope == "launch_engine"
    assert "account/read" in raised.value.reason
    assert type(failure).__name__ in raised.value.reason
    assert "synthetic-token-value" not in raised.value.reason
    assert raised.value.next_action and "codex login status" in raised.value.next_action


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_stage_start_uses_claude_when_codex_auth_is_unconfirmed(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    candidates = [("codex", "gpt-test", "medium"), ("claude", "sonnet[1m]", "medium")]
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: candidates)

    class Client(ProviderClient):
        async def request(self, method, params=None, **kwargs):
            if method == "account/read":
                raise RuntimeError("refresh failed")
            return await super().request(method, params, **kwargs)

    client = Client()
    client.usage_error = True

    class CodexBackend(FakeBackend):
        async def start(self, prompt, cwd, model, effort, **kwargs):
            await codex_providers.select(client.request, cwd)
            return await super().start(prompt, cwd, model, effort, **kwargs)

    async with server_manager.AgentsServerManager() as manager:
        install_backend(manager, "codex", CodexBackend(manager.sessions, "codex"))
        install_backend(manager, "claude", FakeBackend(manager.sessions, "claude"))
        response = await manager.start("review", "確認", str(tmp_path))
    assert response["engine"] == "claude"
    excluded = response["excluded_candidates"][0]
    assert excluded["engine"] == "codex"
    assert "Codex認証" in excluded["reason"]
    assert "account/read" in excluded["reason"]


@pytest.mark.asyncio
async def test_unreadable_provider_config_stays_an_error_without_switching(tmp_path, provider_environment):
    del provider_environment

    class Client(ProviderClient):
        async def request(self, method, params=None, **kwargs):
            if method == "config/read":
                return {"config": None}
            return await super().request(method, params, **kwargs)

    with pytest.raises(ValueError, match="実効接続先設定") as raised:
        await codex_providers.select(Client().request, str(tmp_path))
    assert not isinstance(raised.value, codex.StartCandidateUnavailable)


@pytest.mark.parametrize("configured", ["", "credits", "credits,payg"])
@pytest.mark.asyncio
async def test_surplus_codex_resume_rejects_api_key_login(monkeypatch, tmp_path, provider_environment, configured):
    from agent_toolkit._agents_server import api_credits

    del provider_environment
    if "payg" in configured:
        set_connections(monkeypatch, "subscription,payg")
    else:
        set_connections(monkeypatch, "subscription")
    if "credits" in configured:
        monkeypatch.setenv(config._config_env_name("codex_credits_provider"), "paid-a")
        api_credits.record_shortage("codex")
    elif not configured:
        monkeypatch.delenv(config._config_env_name("codex_payg_provider"), raising=False)
    for name, value in connection_limit.subscription_only("codex", {}).items():
        monkeypatch.setenv(name, value)
    client = ProviderClient()
    client.allowed = True
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("余り枠の作業", str(tmp_path))
        assert session.codex_model_provider == "openai"
        await complete(backend, session)
        turns_before = sum(1 for method, _ in client.requests if method == "turn/start")
        client.account_type = "apiKey"
        failed = await backend.send_message(session, "続き")
        assert failed["delivery"] == "reply_failed"
        assert sum(1 for method, _ in client.requests if method == "turn/start") == turns_before
        client.account_type = "chatgpt"
        ok = await backend.send_message(session, "やり直し")
        assert ok["delivery"] == "reply_started"


@pytest.mark.asyncio
async def test_surplus_codex_credits_session_continues_and_fallback_works(monkeypatch, tmp_path, provider_environment):
    from agent_toolkit._agents_server import api_credits

    del provider_environment
    set_connections(monkeypatch, "subscription,payg")
    monkeypatch.setenv(config._config_env_name("codex_credits_provider"), "paid-a")
    for name, value in connection_limit.subscription_only("codex", {}).items():
        monkeypatch.setenv(name, value)

    client = ProviderClient()
    client.account_type = "apiKey"
    selected = await codex_providers.select(client.request, str(tmp_path))
    assert (selected.primary, selected.candidates, selected.subscription) == ("paid-a", (), False)

    class FailingAuthClient(ProviderClient):
        async def request(self, method, params=None, **kwargs):
            if method == "account/read":
                raise RuntimeError("temporary auth error")
            return await super().request(method, params, **kwargs)

    failing = FailingAuthClient()
    failing.usage_error = True
    selected_c = await codex_providers.select(failing.request, str(tmp_path))
    assert (selected_c.primary, selected_c.candidates, selected_c.subscription) == ("paid-a", (), False)

    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("クレジットの作業", str(tmp_path))
        assert session.codex_model_provider == "paid-a"
        await complete(backend, session)
        continued = await backend.send_message(session, "続き")
        assert continued["delivery"] == "reply_started"

    with monkeypatch.context() as no_key:
        no_key.delenv("TEST_PROVIDER_KEY")
        client.account_type = "chatgpt"
        selected_a = await codex_providers.select(client.request, str(tmp_path))
        assert (selected_a.primary, selected_a.candidates, selected_a.subscription) == ("openai", (), True)
        client.account_type = "apiKey"
        with pytest.raises(codex_providers.NoAvailableProvider):
            await codex_providers.select(client.request, str(tmp_path))

    api_credits.record_shortage("codex")
    client.account_type = "chatgpt"
    after_shortage = await codex_providers.select(client.request, str(tmp_path))
    assert (after_shortage.primary, after_shortage.subscription) == ("openai", True)
    assert "paid-b" not in after_shortage.candidates
