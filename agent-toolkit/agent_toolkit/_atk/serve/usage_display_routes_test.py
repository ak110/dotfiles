import asyncio
import datetime
import functools
import hashlib
import json
import logging
import pathlib
import shutil
import subprocess
import threading
import time
import types

import pytest
import quart

from agent_toolkit._atk import antigravity_usage, config, config_settings, usage_refresh
from agent_toolkit._atk.serve import retained, settings_routes, shell_routes, usage_exchange, usage_routes
from agent_toolkit._atk.serve_config import ServeConfig
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import (
    antigravity_cli,
    network_retry,
    payg_budget,
    payg_spending,
    process_tree,
    state_paths,
    usage_allocation,
    usage_observation,
    usage_settings,
)
from agent_toolkit._testing import isolation, limit_policies


@pytest.fixture(name="usage_client")
def _usage_client_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(usage_observation, "state_dir", lambda: tmp_path)
    isolation.allow_usage_refresh(monkeypatch)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    app = quart.Quart(__name__)
    shell_routes.register_error_handlers(app)
    usage_routes.register_usage_routes(app)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 28766))
    return app.test_client()


async def _tick(client, source: str, host: str = "") -> None:
    store = retained.for_app(client.app)
    sample = store.samples.setdefault((source, host), retained.Sample())
    await store.refresh(source, host, sample)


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
        return payg_budget.PaygBudgetStatus(engine, raw[engine], budget, budget is None, amount, week, False)

    monkeypatch.setattr(config, "payg_budget_status", snapshot)

    async def budgets():
        await _tick(usage_client, "budget")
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
    pending = asyncio.create_task(_tick(usage_client, "rate"))
    try:
        assert await asyncio.to_thread(started.wait, 3)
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
        await _tick(usage_client, "rate")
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
    await _tick(usage_client, "budget")
    await _tick(usage_client, "rate")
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

    await _tick(usage_client, "budget")
    previous = (await read())["payg_snapshot"]
    assert previous["budgets"] == {engine: {"used_usd": 7.5} for engine in payg_budget.ENGINES}
    failing = failures
    amount = 9
    await _tick(usage_client, "budget")
    after = (await read())["payg_snapshot"]
    assert set(after["budget_failures"]) == set(failures)
    for engine in payg_budget.ENGINES:
        if engine in failures:
            assert after["budgets"][engine] == previous["budgets"][engine]
            assert after["budget_observed_at"][engine] == previous["budget_observed_at"][engine]
        else:
            assert after["budgets"][engine] == {"used_usd": 9}
    failing = ()
    await _tick(usage_client, "budget")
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
async def test_display_refresh_at_five_minutes(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 2000000000
    calls = []
    monkeypatch.setattr(usage_refresh.time, "time", lambda: now)

    def refresh(**_kwargs):
        calls.append(now)
        return []

    monkeypatch.setattr(usage_refresh, "refresh", refresh)
    assert retained.for_app(usage_client.app).sources["local-usage"][1] == 300
    await _tick(usage_client, "local-usage")
    initial = await usage_client.post("/api/usage/refresh", json={"force": False})
    assert initial.status_code == 200
    now += 299
    cached = await usage_client.get("/api/usage")
    assert (await cached.get_json())["refresh_due"] is False
    recent = await usage_client.post("/api/usage/refresh", json={"force": False})
    assert (await recent.get_json())["last_refresh_at"] == now - 299
    assert calls == [now - 299]
    now += 1
    cached = await usage_client.get("/api/usage")
    assert (await cached.get_json())["last_refresh_at"] == now - 300
    await _tick(usage_client, "local-usage")
    stale = await usage_client.post("/api/usage/refresh", json={"force": False})
    assert (await stale.get_json())["last_refresh_at"] == now
    assert calls == [now - 300, now]


@pytest.mark.asyncio
@pytest.mark.parametrize("same_context", [True, False])
async def test_display_refresh_waits_for_cli_and_reuses_only_matching_context(
    usage_client, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, same_context: bool
) -> None:
    display_context = usage_settings.context_id()
    with monkeypatch.context() as other:
        other.setenv("CODEX_HOME", str(tmp_path / "other-codex"))
        other_context = usage_settings.context_id()
    cli_context = display_context if same_context else other_context
    local = threading.local()
    monkeypatch.setattr(usage_settings, "context_id", lambda: getattr(local, "context", display_context))
    cli_started = threading.Event()
    display_waiting = threading.Event()
    release_cli = threading.Event()
    calls = []
    acquire = usage_refresh.acquire_lock

    def acquire_lock(lock, *, blocking=True):
        if lock.name.endswith(".refresh.lock") and blocking:
            display_waiting.set()
        return acquire(lock, blocking=blocking)

    def refresh(**_kwargs):
        if getattr(local, "context", None) == cli_context:
            calls.append("cli")
            cli_started.set()
            assert release_cli.wait()
            return ["Claude: CLIで取得できない"]
        calls.append("display")
        return ["Codex: 画面で取得できない"]

    def run_cli():
        local.context = cli_context
        try:
            usage_refresh.ensure_fresh(force=True)
        finally:
            del local.context

    monkeypatch.setattr(usage_refresh, "acquire_lock", acquire_lock)
    monkeypatch.setattr(usage_refresh, "refresh", refresh)
    store = retained.for_app(usage_client.app)
    store.sources = {"local-usage": store.sources["local-usage"]}
    store.samples["local-usage", ""] = retained.Sample()
    store.started = True
    cli = asyncio.create_task(asyncio.to_thread(run_cli))
    display = None
    response = None
    try:
        assert await asyncio.to_thread(cli_started.wait, 10)
        response = await usage_client.post("/api/usage/refresh", json={"force": True})
        display = asyncio.create_task(_tick(usage_client, "local-usage"))
        assert await asyncio.to_thread(display_waiting.wait, 10)
        assert not display.done()
    finally:
        release_cli.set()
        await cli
        if display is not None:
            await display
    assert response is not None
    assert response.status_code == 200
    payload = await (await usage_client.get("/api/usage")).get_json()
    assert payload["refresh_failures"] == (["Claude: CLIで取得できない"] if same_context else ["Codex: 画面で取得できない"])
    assert calls == (["cli"] if same_context else ["cli", "display"])


@pytest.mark.asyncio
async def test_antigravity_refresh_keeps_the_other_providers_independent(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    available = False
    failure = False
    calls: list[list[str]] = []
    report = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-week",
                                "window": "weekly",
                                "name": "Weekly Remaining",
                                "remaining_fraction": 1,
                                "reset_time": "2033-05-18T06:00:00Z",
                            },
                            {
                                "id": "gemini-invalid",
                                "window": "weekly",
                                "name": "Invalid",
                                "remaining_fraction": 10**400,
                                "reset_time": "2033-05-18T06:00:00",
                            },
                            {"id": "gemini-missing", "window": "daily", "name": "Missing", "remaining_fraction": None},
                            {"id": "gemini-empty", "window": "daily", "name": "Empty", "remaining_fraction": 0},
                            {"window": "weekly", "name": "Missing ID", "remaining_fraction": 1},
                            {"id": "no-period", "name": "Missing Window", "remaining_fraction": 1},
                            {"id": 1, "window": "weekly", "name": "Wrong ID Type", "remaining_fraction": 1},
                            {"id": "wrong-period", "window": [], "name": "Wrong Window Type", "remaining_fraction": 1},
                        ],
                    }
                ]
            },
        },
    }

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, int(failure), json.dumps(report), "private diagnostic")

    monkeypatch.setattr(shutil, "which", lambda _command: "agy-fixture" if available else None)
    monkeypatch.setattr(antigravity_usage.process_tree, "run_with_timeout", run)

    async def request(force: bool):
        if force:
            await _tick(usage_client, "antigravity")
        response = await usage_client.get("/api/usage")
        assert response.status_code == 200
        assert "private diagnostic" not in await response.get_data(as_text=True)
        return (await response.get_json())["antigravity"]

    assert await request(False) == {"windows": [], "observed_at": None, "stale": False}
    assert not calls
    available = True
    failure = True
    assert await request(True) == {"windows": [], "observed_at": None, "stale": True}
    failure = False
    first = await request(True)
    assert first["observed_at"] > 0 and first["stale"] is False
    expected = {
        "group": "Gemini Models",
        "name": "Weekly Remaining",
        "remaining_fraction": 1.0,
        "resets_at": 2000008800.0,
    }
    assert first["windows"][0] == expected
    assert [(row["name"], row["remaining_fraction"], row["resets_at"]) for row in first["windows"][1:]] == [
        ("Invalid", None, None),
        ("Missing", None, None),
        ("Empty", 0.0, None),
    ]
    assert await request(False) == first
    assert len(calls) == 2
    failure = True
    assert await request(True) == {**first, "stale": True}
    standard = await usage_client.get("/api/usage")
    assert standard.status_code == 200
    assert set((await standard.get_json())["metadata"]) == {"claude", "codex"}
    failure = False
    assert (await request(True))["stale"] is False
    assert calls == [["agy-fixture", "-p", "/usage", "--output-format=json"]] * 4


@pytest.mark.asyncio
async def test_each_refresh_launches_agy_once_for_the_screen_and_the_record(
    usage_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    launches = 0
    failure = False
    bucket = {"id": "gemini-week", "window": "weekly", "name": "Weekly Remaining", "remaining_fraction": 0.25}
    groups = [{"name": "Gemini Models", "buckets": [bucket]}]
    report = json.dumps({"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": groups}}})

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal launches
        launches += 1
        return subprocess.CompletedProcess(argv, int(failure), report, "")

    async def codex(_read):
        return None

    monkeypatch.setattr(shutil, "which", lambda _command: "agy-fixture")
    monkeypatch.setattr(antigravity_usage.process_tree, "run_with_timeout", run)
    monkeypatch.setattr(usage_refresh.codex_models, "with_app_server", codex)
    monkeypatch.setattr(usage_refresh.claude_usage_refresh, "refresh_claude", lambda *_args, **_kwargs: [])
    store = retained.for_app(usage_client.app)
    store.sources = {name: store.sources[name] for name in ("antigravity", "local-usage")}

    async def usage():
        return await (await usage_client.get("/api/usage")).get_json()

    async def press():
        await usage_client.post("/api/usage/refresh", json={"force": True})
        while (payload := await usage())["refreshing"] or payload["antigravity_refreshing"]:
            await asyncio.sleep(0.01)
        return payload

    await store.start()
    try:
        for source in store.sources:
            await store.get(source).ready.wait()
        assert launches == 1
        (window,) = usage_observation.latest_windows("agy", antigravity_cli.USAGE_ACCOUNT)
        assert window["used_percent"] == 75
        payload = await press()
        assert launches == 2
        assert payload["antigravity"]["windows"][0]["remaining_fraction"] == 0.25
        assert payload["refresh_failures"] == []
        failure = True
        payload = await press()
        assert payload["antigravity"]["stale"] and payload["refresh_failures"] == ["agy: 取得失敗"]
        (recorded,) = usage_settings.read_settings()["refresh_failures"]
        assert recorded.startswith("agy: ValueError")
        failure = False
        assert (await press())["refresh_failures"] == []
        assert usage_settings.read_settings()["refresh_failures"] == []
    finally:
        await store.stop()


@pytest.mark.asyncio
async def test_antigravity_disconnect_keeps_ownership_of_the_active_read(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    started = threading.Event()
    overlap = threading.Event()
    release = threading.Event()

    def read():
        if started.is_set():
            overlap.set()
        started.set()
        assert release.wait()
        return []

    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", read)
    store = retained.for_app(usage_client.app)
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_options: {})
    store.sources = {name: store.sources[name] for name in ("local-usage", "antigravity")}
    requested: list[str] = []
    request = store.request

    def observe(kind: str, host: str | None = None, *, invalidate: bool = False) -> None:
        requested.append(kind)
        request(kind, host, invalidate=invalidate)

    monkeypatch.setattr(store, "request", observe)
    await store.start()
    second = None
    try:
        async with usage_client.request(
            "/api/usage/refresh", method="POST", headers={"Content-Type": "application/json"}
        ) as first:
            await first.send(b'{"force":true}')
            await first.send_complete()
            assert await asyncio.to_thread(started.wait, 2)
            await first.disconnect()
        while (await (await usage_client.get("/api/usage")).get_json())["refreshing"]:
            await asyncio.sleep(0.01)
        requested.clear()
        second = asyncio.create_task(usage_client.post("/api/usage/refresh", json={"force": True}))
        assert (await usage_client.get("/api/usage")).status_code == 200
        while "antigravity" not in requested:
            await asyncio.sleep(0.01)
        assert not await asyncio.to_thread(overlap.wait, 0.3)
    finally:
        release.set()
        if second is not None:
            assert (await second).status_code == 200
        await store.stop()
    assert not overlap.is_set()


@pytest.mark.asyncio
async def test_antigravity_reclaims_the_same_child_before_retrying(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    windows = [{"group": "Gemini", "name": "Weekly", "remaining_fraction": 0.5, "resets_at": None}]
    pending = process_tree.ReclaimError(["fixture"], [], context="fixture")
    reads = 0
    attempts = []

    def read():
        nonlocal reads
        reads += 1
        if reads == 2:
            raise pending
        return windows

    def retry():
        attempts.append(pending)
        return ["fixture"] if len(attempts) == 1 else []

    async def request():
        await _tick(usage_client, "antigravity")
        response = await usage_client.get("/api/usage")
        assert response.status_code == 200
        return (await response.get_json())["antigravity"]

    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", read)
    monkeypatch.setattr(pending, "retry", retry)
    first = await request()
    assert first["windows"] == windows and first["stale"] is False
    assert await request() == {**first, "stale": True}
    assert await request() == {**first, "stale": True}
    assert reads == 2 and attempts == [pending]
    assert (await usage_client.get("/api/usage")).status_code == 200
    assert (await request())["stale"] is False
    assert reads == 3 and attempts == [pending, pending]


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
        await _tick(usage_client, "usage", host)
        response = await usage_client.get("/api/usage")
        assert response.status_code == 200
        return (await response.get_json())["remote_usage"][host]

    assert (await read("new-host"))["usage"] == current
    legacy = (await read("old-host"))["usage"]
    assert legacy["legacy"] and legacy["accounts"] == {"claude": {"key": None}, "codex": {"key": None}}
    assert [row["window_id"] for row in legacy["windows"]] == ["weekly_all", "seven_day_overage_included"]
    assert legacy["refresh_failures"] == ["Codex: 取得失敗"]
    down = await read("down-host")
    assert "usage" not in down and down["error"]
    view = await (await usage_client.get("/api/usage")).get_json()
    assert set(view["remote_usage"]) == {"new-host", "old-host", "down-host"}


@pytest.mark.asyncio
async def test_account_setting_is_saved_for_the_hosts_account(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    usage_settings.record_metadata("codex", {"account": "mail-org", "contract": "pro"})
    key = hashlib.sha256(b"codex:mail-org").hexdigest()
    remote_updates = []
    monkeypatch.setattr(config_access, "remote_hosts", lambda: ("remote-host",))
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

    monkeypatch.setattr(config_access, "remote_hosts", lambda: (host,))
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: (host,))
    monkeypatch.setattr(usage_routes, "_remote_usage", remote_usage)
    monkeypatch.setattr(settings_routes, "_remote_update", remote_update)
    before = asyncio.create_task(_tick(usage_client, "usage", host))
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
    await _tick(usage_client, "usage", host)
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
    await _tick(usage_client, "budget")
    shown = (await (await usage_client.get("/api/usage")).get_json())["payg_snapshot"]["budgets"]["claude"]
    assert (shown["used_usd"], shown["usage_state"]) == (0.0, "zero")

    status = payg_budget.PaygBudgetStatus("claude", "unlimited", None, True, 0.0, payg_budget.week_start_jst(), True)
    payg_spending.default().open(status, launch="s", turn="1", model="opus", role="delegate", session_id="no-record")
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    await _tick(usage_client, "budget")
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
        await _tick(usage_client, "settings", "host")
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


@pytest.mark.asyncio
async def test_manual_refresh_outlasts_a_periodic_antigravity_read(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    started, release = asyncio.Queue(), asyncio.Queue()
    loop = asyncio.get_running_loop()

    def read():
        loop.call_soon_threadsafe(started.put_nowait, None)
        asyncio.run_coroutine_threadsafe(release.get(), loop).result()
        return []

    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", read)
    store = retained.for_app(usage_client.app)
    store.sources = {"antigravity": store.sources["antigravity"]}

    async def refreshing():
        return (await (await usage_client.get("/api/usage")).get_json())["antigravity_refreshing"]

    await store.start()
    try:
        await started.get()
        assert not await refreshing()
        await usage_client.post("/api/usage/refresh", json={"force": True})
        release.put_nowait(None)
        await started.get()
        assert await refreshing()
        release.put_nowait(None)
        await store.get("antigravity").ready.wait()
        while await refreshing():
            await asyncio.sleep(0)
    finally:
        release.put_nowait(None)
        await store.stop()


@pytest.mark.asyncio
async def test_manual_refresh_without_monitoring_does_not_stay_in_progress(usage_client) -> None:
    payload = await (await usage_client.post("/api/usage/refresh", json={"force": True})).get_json()
    assert payload["refreshing"] is False
    assert payload["antigravity_refreshing"] is False


@pytest.mark.asyncio
async def test_interrupted_configuration_does_not_leave_manual_refresh_in_progress(
    usage_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = retained.for_app(usage_client.app)

    async def interrupted():
        raise OSError("構成を読めない")

    with monkeypatch.context() as patch:
        patch.setattr(store, "configure", interrupted)
        await usage_client.post("/api/usage/refresh", json={"force": True})
    payload = await (await usage_client.get("/api/usage")).get_json()
    assert payload["refreshing"] is False
    assert payload["antigravity_refreshing"] is False


@pytest.mark.asyncio
async def test_earlier_manual_antigravity_read_does_not_end_a_later_one(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    started, release = asyncio.Queue(), asyncio.Queue()
    loop = asyncio.get_running_loop()

    def read():
        loop.call_soon_threadsafe(started.put_nowait, None)
        asyncio.run_coroutine_threadsafe(release.get(), loop).result()
        return []

    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", read)
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_kwargs: {})
    store = retained.for_app(usage_client.app)
    store.sources = {name: store.sources[name] for name in ("antigravity", "local-usage")}

    async def usage():
        return await (await usage_client.get("/api/usage")).get_json()

    async def press():
        await usage_client.post("/api/usage/refresh", json={"force": True})
        while (await usage())["refreshing"]:
            await asyncio.sleep(0)

    await store.start()
    try:
        await started.get()
        await press()
        release.put_nowait(None)
        await started.get()
        await press()
        release.put_nowait(None)
        await started.get()
        assert (await usage())["antigravity_refreshing"]
        release.put_nowait(None)
        while (await usage())["antigravity_refreshing"]:
            await asyncio.sleep(0)
    finally:
        release.put_nowait(None)
        await store.stop()
