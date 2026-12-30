import asyncio
import datetime
import functools
import hashlib
import json
import logging
import subprocess
import threading
import time
import types

import pytest

from agent_toolkit._atk import config, config_settings, usage_refresh
from agent_toolkit._atk.serve import retained, settings_routes, usage_exchange, usage_routes
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import (
    network_retry,
    payg_budget,
    payg_spending,
    usage_allocation,
    usage_observation,
    usage_settings,
)
from agent_toolkit._testing import fixed_responses, limit_policies, usage_routes_support

usage_client = usage_routes_support.usage_client


@pytest.mark.asyncio
async def test_initial_usage_read_reports_a_locked_database(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    def locked(**_kwargs: object) -> None:
        raise usage_observation._DatabaseLockedError("database is locked")  # noqa: SLF001

    monkeypatch.setattr(usage_observation, "snapshot", locked)
    response = await usage_client.get("/api/usage")
    assert response.status_code == 200
    payload = await response.get_json()
    assert payload["refresh_failures"] == ["利用枠を取得できません。"]
    assert payload["refresh_failure_details"][0]["kind"] == "other"


@pytest.mark.asyncio
async def test_display_payg_budget_keeps_disabled_spend_and_jst_rollover(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    one_second_before = datetime.datetime(2026, 11, 28, 14, 59, 59, tzinfo=datetime.UTC)
    current = one_second_before
    raw = {"claude": "20", "codex": "unlimited", "gemini": "10"}
    usage = {"claude": 7.5, "codex": 3.25, "gemini": 1.5}

    def snapshot(
        engine: str, *, include_usage_when_disabled: bool = False, include_peers: bool = True
    ) -> payg_budget.PaygBudgetStatus:
        assert include_usage_when_disabled and not include_peers
        week = payg_budget.week_start_jst(current)
        budget = payg_budget.parse_budget(raw[engine])
        amount = usage[engine] if week.day == 22 else 0.0
        return payg_budget.PaygBudgetStatus(
            engine, raw[engine], budget, budget is None, amount, week, False, usage_measured=True
        )

    monkeypatch.setattr(config, "payg_budget_status", snapshot)

    async def budgets():
        await usage_routes_support.tick(usage_client, "budget")
        return (await (await usage_client.get("/api/usage")).get_json())["payg_snapshot"]["budgets"]

    displays = await budgets()
    assert displays["claude"] == {
        "budget_usd": 20,
        "used_usd": 7.5,
        "remaining_usd": 12.5,
        "resets_at": "2026-11-29T00:00:00+09:00",
        "unlimited": False,
        "account": "",
        "peers": [],
    }
    assert displays["gemini"]["used_usd"] == 1.5
    assert displays["codex"]["used_usd"] == 3.25
    assert displays["codex"]["unlimited"] and displays["codex"]["remaining_usd"] is None
    raw["claude"] = "0"
    disabled = (await budgets())["claude"]
    assert disabled["budget_usd"] == 0 and disabled["used_usd"] == 7.5
    current += datetime.timedelta(seconds=1)
    next_week = (await budgets())["claude"]
    assert next_week["used_usd"] == 0 and next_week["resets_at"] == "2026-12-06T00:00:00+09:00"


@pytest.mark.asyncio
async def test_payg_host_inventory_is_independent_of_local_costs(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = '["fixture-one"]'
    original = config.resolve_mutable_setting

    def resolve(key: str) -> str:
        return raw if key == "remote_hosts" else original(key)

    def unexpected():
        pytest.fail("端末一覧の取得で従量課金を集計しました")

    monkeypatch.setattr(config, "resolve_mutable_setting", resolve)
    monkeypatch.setattr(usage_routes, "_payg_budgets", unexpected)

    async def hosts():
        return (await (await usage_client.get("/api/usage")).get_json())["payg_remote_hosts"]

    assert await hosts() == ["fixture-one"]
    raw = "invalid"
    assert await hosts() is None
    raw = '["fixture-two"]'
    assert await hosts() == ["fixture-two"]


@pytest.mark.asyncio
@pytest.mark.parametrize("rates_available", [True, False])
async def test_rate_read_is_cached_and_does_not_hold_usage_read(usage_client, monkeypatch: pytest.MonkeyPatch, rates_available):
    started, release = threading.Event(), threading.Event()
    calls = 0
    rate = {"jpy_per_usd": 150.0, "reference_date": "2026-11-28"} if rates_available else None

    def fetch():
        nonlocal calls
        calls += 1
        started.set()
        if not release.wait():
            raise TimeoutError("レート取得の試験を終了できませんでした")
        return rate

    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", fetch)
    pending = asyncio.create_task(usage_routes_support.tick(usage_client, "rate"))
    try:
        await asyncio.to_thread(started.wait)
        assert (await usage_client.get("/api/usage")).status_code == 200
        assert not pending.done()
    finally:
        release.set()
        await pending
    for _ in range(2):
        display = await (await usage_client.get("/api/usage")).get_json()
        assert display.get("payg_snapshot", {}).get("rate") == rate
    assert calls == 1


@pytest.mark.asyncio
async def test_rate_survives_failed_refresh_and_is_retried_without_waiting_for_next_interval(
    usage_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = {"jpy_per_usd": 150.0, "reference_date": "2026-12-24"}
    latest = {"jpy_per_usd": 151.0, "reference_date": "2026-12-25"}
    answers = iter([None, first, None, None, latest])
    elapsed = 0.0
    shown = []
    waits = []

    async def advance(waiter, delay):
        nonlocal elapsed
        waiter.close()
        elapsed += delay
        waits.append(delay)
        display = await (await usage_client.get("/api/usage")).get_json()
        shown.append(display.get("payg_snapshot", {}).get("rate"))
        if shown[-1] == latest:
            raise asyncio.CancelledError
        raise TimeoutError

    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: next(answers))
    monkeypatch.setattr(usage_routes, "time", types.SimpleNamespace(time=time.time, monotonic=lambda: elapsed))
    loop = types.SimpleNamespace(wait_for=advance, get_running_loop=asyncio.get_running_loop, Event=asyncio.Event)
    monkeypatch.setattr(retained, "asyncio", loop)
    store = retained.for_app(usage_client.app)
    sample = store.samples["rate", ""] = retained.Sample()
    with pytest.raises(asyncio.CancelledError):
        await store._observe("rate", "", sample)

    assert shown == [None, first, first, first, latest]
    assert waits[1] == 1800
    assert all(delay <= 30 for index, delay in enumerate(waits[:4]) if index != 1)


@pytest.mark.asyncio
async def test_rate_failure_does_not_make_screens_read_again(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    first = {"jpy_per_usd": 150.0, "reference_date": "2026-12-24"}
    latest = {"jpy_per_usd": 151.0, "reference_date": "2026-12-25"}
    answers = iter([None, None, None, first, None, None, None, first, latest])
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: next(answers))
    store = retained.for_app(usage_client.app)
    notified = []

    async def publish(kind: str, _host: str) -> None:
        value = store.get(kind).value
        assert value is not None
        notified.append(value["rate"])

    monkeypatch.setattr(store, "publish", publish)
    for _ in range(9):
        await usage_routes_support.tick(usage_client, "rate")
    assert notified == [first, latest]


@pytest.mark.asyncio
async def test_usage_view_returns_only_observations_already_obtained(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    next_week = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=7)
    rate = {"jpy_per_usd": 150.0, "reference_date": "2026-12-02"}

    def budgets():
        calls.append("budget")
        return {"claude": {"budget_usd": 20, "used_usd": 7.5}, "codex": {"used_usd": 0}}

    def exchange():
        calls.append("rate")
        return rate

    monkeypatch.setattr(usage_routes, "_payg_budgets", budgets)
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", exchange)

    async def read():
        response = await usage_client.get("/api/usage")
        assert response.status_code == 200
        return await response.get_json()

    assert "payg_snapshot" not in await read()
    assert calls == []
    await usage_routes_support.tick(usage_client, "budget")
    await usage_routes_support.tick(usage_client, "rate")
    snapshot = (await read())["payg_snapshot"]
    assert snapshot["budgets"] == {"claude": {"budget_usd": 20, "used_usd": 7.5}, "codex": {"used_usd": 0}}
    assert snapshot["rate"] == rate
    assert all(isinstance(value, float) for value in snapshot["budget_observed_at"].values())
    assert 0 < snapshot["rate_ttl"] <= 1800

    week_start = payg_budget.week_start_jst(next_week)
    monkeypatch.setattr(payg_budget, "week_start_jst", lambda: week_start)
    next_snapshot = (await read())["payg_snapshot"]
    assert next_snapshot["rate"] == rate
    assert "budgets" not in next_snapshot
    assert calls == ["budget", "rate"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [("claude",), ("codex",), ("claude", "codex")])
async def test_usage_passive_observations_keep_independent_previous_values(
    usage_client, monkeypatch: pytest.MonkeyPatch, failures
) -> None:
    failing = ()
    amount = 7.5

    def budgets():
        return {engine: {} if engine in failing else {"used_usd": amount} for engine in payg_budget.ENGINES}

    monkeypatch.setattr(usage_routes, "_payg_budgets", budgets)

    async def read():
        return await (await usage_client.get("/api/usage")).get_json()

    await usage_routes_support.tick(usage_client, "budget")
    previous = (await read())["payg_snapshot"]
    assert previous["budgets"] == {engine: {"used_usd": 7.5} for engine in payg_budget.ENGINES}
    failing = failures
    amount = 9
    await usage_routes_support.tick(usage_client, "budget")
    after = (await read())["payg_snapshot"]
    assert set(after["budget_failures"]) == set(failures)
    for engine in payg_budget.ENGINES:
        if engine in failures:
            assert after["budgets"][engine] == previous["budgets"][engine]
            assert after["budget_observed_at"][engine] == previous["budget_observed_at"][engine]
        else:
            assert after["budgets"][engine] == {"used_usd": 9}
    failing = ()
    await usage_routes_support.tick(usage_client, "budget")
    recovered = (await read())["payg_snapshot"]
    assert not recovered["budget_failures"]
    assert all(item["used_usd"] == 9 for item in recovered["budgets"].values())


def test_reference_rate_requires_two_prices_for_one_reference_date() -> None:
    xml = (
        b'<Envelope xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">'
        b'<Cube><Cube time="2026-12-02"><Cube currency="USD" rate="1.1"/>'
        b'<Cube currency="JPY" rate="165"/></Cube></Cube></Envelope>'
    )
    assert usage_exchange.parse_daily_rate(xml) == {"jpy_per_usd": 150.0, "reference_date": "2026-12-02"}
    with pytest.raises(ValueError, match="USDとJPY"):
        usage_exchange.parse_daily_rate(xml.replace(b'currency="USD"', b'currency="CAD"'))


@pytest.mark.asyncio
async def test_claude_reset_setting_and_inventory_are_not_offered(usage_client) -> None:
    payload = await (await usage_client.get("/api/usage")).get_json()
    assert "reset_settings" not in payload
    assert "claude_inventory" not in payload
    for target in ("/api/usage/reset-setting", "/api/usage/claude-reset-right"):
        assert (await usage_client.post(target, json={})).status_code in {404, 405}


@pytest.mark.asyncio
async def test_usage_api_only_exposes_public_reset_credit_fields(usage_client) -> None:
    usage_refresh.record_codex(
        {
            "rateLimitResetCredits": {
                "availableCount": 0,
                "credits": [
                    {
                        "id": "private-reset-marker",
                        "status": "used",
                        "resetType": "codexRateLimits",
                        "unknown": "private-unknown-marker",
                    }
                ],
            }
        },
        account="private-account-marker",
        contract="pro",
    )
    response = await usage_client.get("/api/usage")
    assert response.status_code == 200
    payload = await response.get_json()
    assert payload["metadata"]["codex"]["reset_available_count"] == 0
    assert "reset_credit_details" not in payload["metadata"]["codex"]
    for private in ("private-reset-marker", "private-unknown-marker", "private-account-marker"):
        assert private not in await response.get_data(as_text=True)


@pytest.mark.asyncio
async def test_remote_usage_reads_each_host_and_keeps_failures_per_host(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    current = {"windows": [], "metadata": {}, "accounts": {"claude": {"key": "a"}, "codex": {"key": "c"}}}
    legacy_window = {
        "engine": "claude",
        "account": "legacy",
        "window_id": "weekly_all",
        "scope": "all",
        "used_percent": 41,
        "resets_at": 4_000_000_000,
        "observed_at": 1_000,
        "duration_seconds": 604800,
    }
    expired_window = {**legacy_window, "window_id": "seven_day_overage_included", "resets_at": 500, "observed_at": 10}
    snapshots = {
        "new-host": {"settings": {}, "usage_display": current},
        "old-host": {
            "settings": {},
            "reset_editor": {
                "windows": [legacy_window, expired_window],
                "accounts": {"claude": {"account": "legacy", "plan": "max"}},
                "failed_engines": ["codex"],
            },
        },
    }

    def remote_snapshot(host: str, **kwargs):
        assert kwargs == {"read_only": True, "observe_usage": True}
        if host == "down-host":
            raise subprocess.TimeoutExpired("ssh", 1)
        return snapshots[host], None

    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ("new-host", "old-host", "down-host"))
    monkeypatch.setattr(config_access, "remote_snapshot", remote_snapshot)

    async def read(host: str) -> dict:
        await usage_routes_support.tick(usage_client, "usage", host)
        response = await usage_client.get("/api/usage")
        assert response.status_code == 200
        return (await response.get_json())["remote_usage"][host]

    assert (await read("new-host"))["usage"] == {**current, "refresh_failure_details": []}
    legacy = (await read("old-host"))["usage"]
    assert legacy["legacy"] and legacy["accounts"] == {"claude": {"key": None}, "codex": {"key": None}}
    assert [row["window_id"] for row in legacy["windows"]] == ["weekly_all", "seven_day_overage_included"]
    assert legacy["refresh_failures"] == ["Codex: 取得失敗"]
    assert legacy["refresh_failure_details"] == [{"engine": "codex", "kind": "other", "message": "Codex: 取得失敗"}]
    down = await read("down-host")
    assert "usage" not in down and down["error"]
    view = await (await usage_client.get("/api/usage")).get_json()
    assert set(view["remote_usage"]) == {"new-host", "old-host", "down-host"}


@pytest.mark.asyncio
async def test_account_setting_is_saved_for_the_hosts_account(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    usage_settings.record_metadata("codex", {"account": "mail-org", "contract": "pro"})
    key = hashlib.sha256(b"codex:mail-org").hexdigest()
    remote_updates = []
    fixed_responses.hosts(monkeypatch, ("remote-host",))
    monkeypatch.setattr(
        settings_routes, "_remote_update", lambda host, payload, _expected: remote_updates.append((host, payload))
    )
    request = {"action": "account-setting", "engine": "codex", "account_key": key, "key": "codex_auto_reset", "value": "false"}

    async def shown() -> dict:
        payload = await (await usage_client.get("/api/settings")).get_json()
        return {item["key"]: item for item in payload["usage_display"]["account_settings"]["codex"]}

    assert (await shown())["codex_auto_reset"]["origin"] == "default"
    assert (await usage_client.post("/api/settings", json=request)).status_code == 200
    item = (await shown())["codex_auto_reset"]
    assert (item["value"], item["origin"]) == ("false", "account")
    assert config.resolve_mutable_setting("codex_auto_reset") == "false"
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {"codex:mail-org": {"codex_auto_reset": "false"}}

    assert (await usage_client.post("/api/settings", json={**request, "value": None})).status_code == 200
    assert (await shown())["codex_auto_reset"]["origin"] == "default"

    for bad in (
        {**request, "account_key": "changed"},
        {**request, "key": "claude_code_mode"},
        {**request, "engine": "claude"},
        {**request, "value": "maybe"},
    ):
        assert (await usage_client.post("/api/settings", json=bad)).status_code == 400
    assert (await usage_client.post("/api/settings?host=remote-host", json=request)).status_code == 200
    assert remote_updates == [("remote-host", request)]
    assert (await usage_client.post("/api/settings?host=other", json=request)).status_code == 400


@pytest.mark.asyncio
async def test_remote_account_setting_is_not_shown_with_a_read_started_before_saving(
    usage_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = "remote-host"
    saved = {"value": "true"}
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    finished = threading.Event()

    def remote_usage(_host: str) -> dict:
        value = saved["value"]
        if not started.is_set():
            loop.call_soon_threadsafe(started.set)
            assert release.wait()
            finished.set()
        return {"usage": {"guard": value}}

    def remote_update(_host: str, payload: dict, _expected: object) -> None:
        saved["value"] = payload["value"]

    fixed_responses.hosts(monkeypatch, (host,))
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: (host,))
    monkeypatch.setattr(usage_routes, "_remote_usage", remote_usage)
    monkeypatch.setattr(settings_routes, "_remote_update", remote_update)
    before = asyncio.create_task(usage_routes_support.tick(usage_client, "usage", host))
    await started.wait()
    request = {"action": "account-setting", "engine": "codex", "account_key": "k", "key": "codex_auto_reset", "value": "false"}
    try:
        assert (await usage_client.post(f"/api/settings?host={host}", json=request)).status_code == 200
        assert not finished.is_set()
    finally:
        release.set()
        await before
    assert finished.is_set()
    sample = retained.for_app(usage_client.app).get("usage", host)
    assert sample.value is None and sample.wake.is_set()
    await usage_routes_support.tick(usage_client, "usage", host)
    after = await usage_client.get("/api/usage")
    assert (await after.get_json())["remote_usage"][host]["usage"] == {"guard": "false"}


@pytest.mark.asyncio
async def test_limit_policies_replace_the_retired_account_settings(usage_client) -> None:
    usage_settings.record_metadata("codex", {"account": "codex-a", "contract": "pro"})
    key = hashlib.sha256(b"codex:codex-a").hexdigest()
    payload = await (await usage_client.get("/api/usage")).get_json()
    assert [item["key"] for item in payload["account_settings"]["codex"]] == list(config_settings.ACCOUNT_SETTING_KEYS["codex"])
    assert payload.keys().isdisjoint(
        {"allocation", "stage_models", "claude_quota_guard", "unmoved_account_settings", "codex_fast_start"}
    )
    for retired in ("codex_worker_quota_guard", "codex_worker_quota_margin_percent", "codex_usage_limit_wait"):
        request = {"action": "account-setting", "engine": "codex", "account_key": key, "key": retired, "value": "20"}
        assert (await usage_client.post("/api/settings", json=request)).status_code == 400
    assert config.resolve_mutable_setting("account_settings") == "{}"
    limit_policies.commit(usage_allocation.LimitPolicy(engine="codex", wait="always", reserve_percent=20))
    payload = await (await usage_client.get("/api/usage")).get_json()
    assert "allocation" not in payload
    assert config.codex_reserve_margin() == "20"


@pytest.mark.asyncio
async def test_display_payg_budget_reports_zero_without_turns_and_unknown_while_a_record_is_missing(
    usage_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    await usage_routes_support.tick(usage_client, "budget")
    shown = (await (await usage_client.get("/api/usage")).get_json())["payg_snapshot"]["budgets"]["claude"]
    assert (shown["used_usd"], shown["usage_state"]) == (0.0, "zero")

    status = payg_budget.PaygBudgetStatus("claude", "unlimited", None, True, 0.0, payg_budget.week_start_jst(), True)
    payg_spending.default().open(status, launch="s", turn="1", model="opus", role="delegate", session_id="no-record")
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    await usage_routes_support.tick(usage_client, "budget")
    shown = (await (await usage_client.get("/api/usage")).get_json())["payg_snapshot"]["budgets"]["claude"]
    assert shown["usage_state"] == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["banner", "exit-124", "timeout"])
async def test_periodic_settings_failure_is_shown_and_warned_from_the_second_time(
    usage_client, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    current = {"failing": False}

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if current["failing"] and failure == "timeout":
            raise subprocess.TimeoutExpired(command, 5)
        if current["failing"] and failure == "exit-124":
            return subprocess.CompletedProcess(command, 124, b"", b"")
        if current["failing"]:
            return subprocess.CompletedProcess(command, 255, b"", b"Connection timed out during banner exchange")
        return subprocess.CompletedProcess(
            command, 0, json.dumps({"settings": {}, "payg_budget": {"claude": "20"}}).encode(), b""
        )

    retry = network_retry.retry_call
    monkeypatch.setattr(network_retry, "retry_call", functools.partial(retry, initial_delay=0.001))
    monkeypatch.setattr(config_access, "run_with_timeout", run)
    monkeypatch.setattr(config_access, "is_posix_host", lambda _host: True)
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ("host",))
    caplog.set_level("INFO")
    shown = []
    for failing in (False, True, True, False):
        current["failing"] = failing
        caplog.clear()
        await usage_routes_support.tick(usage_client, "settings", "host")
        entry = (await (await usage_client.get("/api/usage")).get_json())["remote_budgets"]["host"]
        assert entry["payg_budget"] == {"claude": "20"}
        assert entry["legacy"] is False
        shown.append((bool(entry["error"]), sum(record.levelno >= logging.WARNING for record in caplog.records)))
    assert shown == [(False, 0), (False, 0), (True, 1), (False, 0)]


@pytest.mark.asyncio
async def test_first_settings_failure_without_a_previous_value_is_shown(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ("host",))
    retained.for_app(usage_client.app).samples["settings", "host"] = retained.Sample(error=OSError("切断"), failures=1)
    assert (await (await usage_client.get("/api/usage")).get_json())["remote_budgets"]["host"]["error"]
