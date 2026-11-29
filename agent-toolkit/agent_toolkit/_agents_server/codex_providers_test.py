"""Codex接続先の選定と起動を検証する。"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace

import pytest

from agent_toolkit._agents_server import api_credits, codex, codex_auto_reset, codex_providers, codex_quota, codex_start
from agent_toolkit._atk import codex_connection, config, reset_reservations, usage_refresh
from agent_toolkit._common import state_paths, usage_observation
from agent_toolkit._testing.agents_server_support import _complete, _manager_with_fake
from agent_toolkit._testing.codex_provider_support import (
    ProviderClient,
    backend_with_client,
    clear_connections,
    complete,
    set_connections,
)

# 公開結果とRPCの内部状態を比較する。
# pylint: disable=protected-access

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


@pytest.mark.parametrize(("scenario", "limit_type"), [("exhausted", "seven_day"), ("five-hour-only", "five_hour")])
@pytest.mark.asyncio
async def test_fallback_records_the_quota_origin_without_exposing_account(
    scenario, limit_type, monkeypatch, tmp_path, provider_environment
):
    del provider_environment
    set_connections(monkeypatch, "subscription")
    monkeypatch.setenv(config._config_env_name("codex_usage_limit_wait"), "never")
    monkeypatch.setattr(codex_auto_reset, "enabled", lambda: False)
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
        ("new-week", True),
        ("future-week", False),
        ("other-account", False),
        ("other-contract", False),
        ("old-observation", False),
        ("five-hour", False),
        ("wrong-short-window", False),
        ("expired-short-window", False),
        ("same-short-window", True),
        ("next-short-window", True),
        ("premature-short-window", False),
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
                if scenario.startswith("other-account"):
                    data["workspaceRouting"]["chatgptAccountId"] = "other"
                if scenario == "other-contract":
                    data["account"]["planType"] = "plus"
            else:
                if scenario == "unavailable":
                    raise OSError("rate limits unavailable")
                if scenario.startswith("other-account"):
                    data["accountId"] = "other"
                data["ordinaryUsageAllowed"] = True
                data["rateLimits"]["secondary"]["usedPercent"] = 10
                if scenario == "wrong-short-window":
                    data["rateLimits"]["primary"]["windowDurationMins"] = 60
                if scenario == "expired-short-window":
                    data["rateLimits"]["primary"]["resetsAt"] = int(now) - 1
            if scenario == "old-observation" and read.completed is not None:
                read = replace(read, completed=replace(read.completed, observed_at=now - 100))
            return read

    client = RecoveryClient(scenario)
    origin = {
        "provider": "openai",
        "account": "current-account",
        "contract": "pro",
        "weekly_id": "codex:secondary",
        "observed_at": now - 10,
        "resets_at": (
            int(now - 1)
            if scenario in {"new-week", "next-short-window"}
            else client.resets_at - int(scenario in {"future-week", "premature-short-window"})
        ),
    }
    if scenario.endswith("short-window") and scenario not in {"wrong-short-window", "expired-short-window"}:
        origin["limit_type"] = "five_hour"
    async with backend_with_client(monkeypatch, client) as backend:
        assert await backend.recovered_quota(origin, str(tmp_path), "delegate", "execute") is recovered
    assert client.consume_count == 0
    assert [method for method, _ in client.requests].count("account/rateLimits/read") == 1
    assert all(method not in {"thread/start", "turn/start"} for method, _ in client.requests)


@pytest.mark.parametrize(("stamp", "clear"), [(995, True), (900, False), (1001, False)])
def test_weekly_recovery_cache_uses_paired_fresh_windows(monkeypatch, stamp, clear):
    origin = {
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
    assert codex_start._observed_quota_recovered(origin, 1000) is clear
    metadata["observed_at"] = stamp - 1
    assert not codex_start._observed_quota_recovered(origin, 1000)
    metadata["observed_at"] = stamp
    windows["codex:primary"] = replace(short, used_percent=100)
    assert not codex_start._observed_quota_recovered(origin, 1000)


@pytest.mark.parametrize(
    ("scenario", "consumptions", "expected_provider"),
    [
        ("reset", 1, "openai"),
        ("five-hour", 1, "openai"),
        ("five-hour-only", 0, "paid-a"),
        ("denied", 0, "paid-a"),
        ("no-credit", 0, "paid-a"),
        ("other-account", 0, "paid-a"),
        ("other-week", 0, "paid-a"),
        ("pending-old-week", 0, "paid-a"),
        ("consume-lost", 1, "paid-a"),
        ("later-week-after-consume", 1, "paid-a"),
        ("reread-lost", 1, "paid-a"),
    ],
)
@pytest.mark.asyncio
async def test_subscription_reset_is_checked_before_thread_start(
    monkeypatch, tmp_path, provider_environment, scenario, consumptions, expected_provider
):
    del provider_environment
    client = _ResetStartupClient(scenario)
    monkeypatch.setenv(
        config._config_env_name("codex_usage_limit_wait"), "never" if scenario == "five-hour-only" else "five-hour"
    )
    monkeypatch.setattr(codex_auto_reset, "enabled", lambda: True)
    monkeypatch.setattr(reset_reservations, "shared_notes", lambda: tmp_path)
    reservation_path = None
    reserved_payload = None
    if scenario == "pending-old-week":
        account = usage_refresh.codex_permission_account({"account": {"email": "synthetic@example.invalid"}})
        root = state_paths.state_dir() / "agents-server" / codex_auto_reset.CODEX_AUTO_RESET_DIRECTORY_NAME
        root.mkdir(parents=True)
        reservation_path = root / f"{account}.json"
        reserved_payload = json.dumps(
            {
                "resets_at": client.resets_at - 604800,
                "idempotency_key": "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa",
                "status": "pending",
            }
        )
        reservation_path.write_text(reserved_payload, encoding="utf-8")

    def reserve(*_args, **_kwargs):
        assert scenario != "pending-old-week"
        if scenario == "denied":
            raise reset_reservations.ReservationDenied("synthetic denial", next_action="fixture")
        return "pending"

    monkeypatch.setattr(reset_reservations, "reserve_weekly", reserve)
    monkeypatch.setattr(reset_reservations, "finish", lambda *_args: None)
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("上限時の起動", str(tmp_path))

    assert session.codex_model_provider == expected_provider
    assert client.consume_count == consumptions
    if reservation_path is not None:
        assert reservation_path.read_text(encoding="utf-8") == reserved_payload
    methods = [method for method, _ in client.requests]
    assert [params["modelProvider"] for method, params in client.requests if method == "thread/start"] == [expected_provider]
    if consumptions:
        before_start = methods[: methods.index("thread/start")]
        consume = before_start.index("account/rateLimitResetCredit/consume")
        assert ("account/rateLimits/read" in before_start[consume + 1 :]) is not (scenario == "consume-lost")


@pytest.mark.asyncio
async def test_parallel_starts_share_the_existing_reset_lock(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    first, second = _ResetStartupClient("reset"), _ResetStartupClient("reset")
    first.release_consume = asyncio.Event()
    monkeypatch.setenv(config._config_env_name("codex_usage_limit_wait"), "five-hour")
    monkeypatch.setattr(codex_auto_reset, "enabled", lambda: True)
    monkeypatch.setattr(reset_reservations, "shared_notes", lambda: tmp_path)
    keys = []

    def reserve(_notes, *, key, **_kwargs):
        keys.append(key)
        return "pending"

    monkeypatch.setattr(reset_reservations, "reserve_weekly", reserve)
    monkeypatch.setattr(reset_reservations, "finish", lambda *_args: None)
    async with (
        backend_with_client(monkeypatch, first) as first_backend,
        backend_with_client(monkeypatch, second) as second_backend,
        asyncio.timeout(10),
        asyncio.TaskGroup() as group,
    ):
        start = group.create_task(first_backend.start("先行", str(tmp_path)))
        await first.consume_started.wait()
        try:
            competing = await second_backend.start("並行", str(tmp_path))
            assert competing.codex_model_provider == "paid-a"
            assert second.consume_count == 0
        finally:
            first.release_consume.set()
    assert start.result().codex_model_provider == "openai"
    assert len(keys) == first.consume_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("primary", "account", "allowed", "expected"),
    [
        ("openai", "chatgpt", True, "openai"),
        ("openai", "chatgpt", False, "paid-a"),
        ("openai", "chatgpt", None, "openai"),
        ("paid-b", "chatgpt", False, "paid-b"),
        ("openai", "apiKey", False, "paid-a"),
    ],
)
@pytest.mark.parametrize("launch_kind", ["delegate", "explore", "shell", "write"])
async def test_provider_environment_start(
    monkeypatch, tmp_path, provider_environment, primary, account, allowed, expected, launch_kind
):
    del provider_environment
    client = ProviderClient()
    client.primary, client.account_type, client.allowed = primary, account, allowed
    set_connections(monkeypatch, "payg,subscription,credits" if primary == "paid-b" else "subscription,credits,payg")
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("元の作業", str(tmp_path), None, None, launch_kind=launch_kind)
        assert session.codex_model_provider == expected
        assert client.connection == expected
        assert all(params["cwd"] == str(tmp_path) for method, params in client.requests if method == "config/read")
        if primary != "openai" or account == "apiKey":
            assert not any(method == "account/rateLimits/read" for method, _ in client.requests)
        if primary == "openai" and account == "chatgpt" and allowed is False:
            assert not any(method == "thread/resume" for method, _ in client.requests)
            assert [params["modelProvider"] for method, params in client.requests if method == "thread/start"] == ["paid-a"]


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
    assert selection.candidates == ("paid-a", "paid-b")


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
async def test_empty_provider_configuration_keeps_current_resume_settings(
    monkeypatch, tmp_path, provider_response, resume_provider_response
):
    clear_connections(monkeypatch)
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
        assert client.connection == "paid-b"
        assert all(params["modelProvider"] == "paid-b" for method, params in client.requests if method == "thread/resume")


@pytest.mark.asyncio
async def test_provider_order_overrides_codex_default(monkeypatch, tmp_path, provider_environment):
    """Codexの通常接続がAPIでも、明示した接続先列の先頭にあるサブスクリプションで開始する。"""
    del provider_environment
    client = ProviderClient()
    client.primary = "paid-b"
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("優先順の作業", str(tmp_path))
        assert client.connection == "openai"
        assert session.codex_subscription_provider == "openai"
        await complete(backend, session, {"codexErrorInfo": "usageLimitExceeded"})
        response = await backend.send_message(session, "続き")
        assert response["delivery"] == "reply_started"
        assert client.connection == "paid-a"
        assert session.session_id == "thread-codex"


@pytest.mark.asyncio
@pytest.mark.parametrize(("next_order", "expected"), [("credits,subscription,payg", "openai"), ("payg,credits", "paid-b")])
async def test_api_primary_uses_ordered_api_candidates(monkeypatch, tmp_path, provider_environment, next_order, expected):
    """先頭のクレジットで失敗が確定した場合は、現在の使用順でクレジット以外の最初の候補へ同じ会話を移す。"""
    del provider_environment
    set_connections(monkeypatch, "credits,subscription,payg")
    client = ProviderClient()
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("API優先の作業", str(tmp_path))
        assert client.connection == "paid-a" and session.codex_subscription_provider is None
        assert not any(method == "account/rateLimits/read" for method, _ in client.requests)
        set_connections(monkeypatch, next_order)
        await complete(backend, session, {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 401}}})
        assert session.codex_provider_resume_pending
        response = await backend.send_message(session, "続き")
        assert response["delivery"] == "reply_started" and client.connection == expected
        assert [params["modelProvider"] for method, params in client.requests if method == "thread/resume"] == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["credits", "credits,payg"])
async def test_api_primary_start_rejection_is_finite(monkeypatch, tmp_path, provider_environment, order):
    del provider_environment

    set_connections(monkeypatch, order, payg="paid-b" if order == "credits,payg" else "missing")
    client = ProviderClient()
    client.reject.add("paid-a")
    async with backend_with_client(monkeypatch, client) as backend:
        if order == "credits":
            with pytest.raises(codex.AppServerError, match="candidates were rejected") as raised:
                await backend.start("拒否するAPI", str(tmp_path))

            assert raised.type is codex.AppServerError
            assert "paid-a: code=-32600: thread/start: model is not accepted" in str(raised.value)
        else:
            session = await backend.start("後続のAPI", str(tmp_path))
            assert session.codex_model_provider == "paid-b"
        assert [params["modelProvider"] for method, params in client.requests if method == "thread/start"] == (
            ["paid-a"] if order == "credits" else ["paid-a", "paid-b"]
        )


@pytest.mark.asyncio
async def test_usage_limit_without_other_connection_is_candidate_unavailable(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    set_connections(monkeypatch, "subscription")
    monkeypatch.setenv(config._config_env_name("codex_usage_limit_wait"), "five-hour")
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
        "解除予定=1970-01-01T00:00:01+00:00",
        "`codex_usage_limit_wait`=five-hour",
        "`codex_worker_connections`に他の利用可能な接続先が無い",
    ):
        assert expected in error.reason
    assert "rejected" not in error.reason
    assert error.next_action is not None
    assert "解除予定" in error.next_action and "同じ工程名で再試行" in error.next_action and "認証" not in error.next_action
    assert not any(method == "thread/start" for method, _ in client.requests)
    # 記録済みの理由は保持期間の間、Codexの確認を省いて次の候補から始める根拠になる。
    assert codex.AppServerManager.excludes_with_recorded_reason(error.reason)


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["all_rejected", "primary_rejected", "connection_mismatch"])
async def test_start_abandonment_other_than_usage_limit_stays_error(
    monkeypatch, tmp_path, provider_environment, caplog, branch
):
    """接続先の拒否と応答の契約違反は、次のengineへ進める型にせず原因を保ったエラーで返す。"""
    del provider_environment
    monkeypatch.setenv(config._config_env_name("codex_usage_limit_wait"), "five-hour")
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
        assert started == ["paid-a", "paid-b"]
        for provider in started:
            assert f'{provider}: code=-32600: thread/start: model is not accepted (codexErrorInfo="unauthorized")' in message
        assert "openai: 試していない" in message and "上限種別=seven_day" in message
        assert "private-value" not in message and "providerDetails" not in message
        assert (
            "Codex接続先の開始が拒否されました: provider=paid-a code=-32600 reason=thread/start: model is not accepted"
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
    ("credits_provider", "payg", "account", "expected"),
    [
        # 使える種別が1つ・2つ・3つの環境で、同じ使用順のまま未設定の種別だけを除く。
        ("", "", "chatgpt", ["openai"]),
        ("paid-a", "", "apiKey", ["paid-a"]),
        ("", "paid-b", "apiKey", ["paid-b"]),
        ("paid-a", "", "chatgpt", ["paid-a", "openai"]),
        ("paid-a", "paid-b", "apiKey", ["paid-a", "paid-b"]),
        ("paid-a", "paid-b", "chatgpt", ["paid-a", "openai", "paid-b"]),
    ],
)
async def test_select_follows_order_and_skips_unconfigured_kinds(
    monkeypatch, tmp_path, provider_environment, credits_provider, payg, account, expected
):
    del provider_environment
    set_connections(monkeypatch, "credits,subscription,payg", credits_provider=credits_provider, payg=payg)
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
    with pytest.raises(ValueError, match="codex_worker_connections"):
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
async def test_credit_rejection_moves_session_and_reorders_new_sessions(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    set_connections(monkeypatch, "credits,subscription")
    client = ProviderClient()
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("クレジットの作業", str(tmp_path))
        assert session.codex_model_provider == "paid-a"
        await complete(backend, session, {"codexErrorInfo": {"responseStreamConnectionFailed": {"httpStatusCode": 429}}})
        assert session.codex_provider_resume_pending
        assert api_credits.shortage_active("codex")
        assert not api_credits.shortage_active("claude")
        response = await backend.send_message(session, "続き")
        assert response["delivery"] == "reply_started" and session.codex_model_provider == "openai"
    fresh = await codex_providers.select(ProviderClient().request, str(tmp_path))
    assert (fresh.primary, fresh.candidates) == ("openai", ("paid-a",))
    continuing = await codex_providers.select(ProviderClient().request, str(tmp_path), primary="paid-a")
    assert continuing.primary == "paid-a"
    api_credits.clear()
    restored = await codex_providers.select(ProviderClient().request, str(tmp_path))
    assert restored.primary == "paid-a"


@pytest.mark.asyncio
async def test_subscription_limit_after_credit_shortage_follows_effective_order(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    set_connections(monkeypatch, "credits,subscription,payg")
    api_credits.record_shortage("codex")
    client = ProviderClient()
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("元の作業", str(tmp_path))
        assert session.codex_model_provider == "openai"
        await complete(backend, session, {"codexErrorInfo": "usageLimitExceeded"})
        response = await backend.send_message(session, codex_providers.CONTINUE_PROMPT)
        assert response["delivery"] == "reply_started"
        assert session.codex_model_provider == "paid-b"
    continuing = await codex_providers.select(ProviderClient().request, str(tmp_path), primary="openai")
    assert continuing.candidates == ("paid-b", "paid-a")


@pytest.mark.asyncio
async def test_session_moves_when_its_kind_leaves_the_order_and_does_not_return(monkeypatch, tmp_path, provider_environment):
    del provider_environment
    set_connections(monkeypatch, "credits,subscription")
    client = ProviderClient()
    async with backend_with_client(monkeypatch, client) as backend:
        session = await backend.start("クレジットの作業", str(tmp_path))
        assert session.codex_model_provider == "paid-a"
        await complete(backend, session)
        set_connections(monkeypatch, "subscription")
        response = await backend.send_message(session, "続き")
        assert response["delivery"] == "reply_started"
        assert session.codex_model_provider == "openai" and session.codex_subscription_provider == "openai"
        await complete(backend, session)
        set_connections(monkeypatch, "credits,subscription")
        response = await backend.send_message(session, "さらに続き")
        assert response["delivery"] == "reply_started" and session.codex_model_provider == "openai"
    assert [params["modelProvider"] for method, params in client.requests if method == "thread/resume"] == [
        "openai",
        "openai",
    ]
