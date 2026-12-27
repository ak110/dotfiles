import asyncio
import json
import pathlib
import shutil
import subprocess
import threading
import types

import pytest

from agent_toolkit._atk import antigravity_usage, claude_usage_refresh, usage_failures, usage_refresh
from agent_toolkit._atk.serve import retained, usage_routes
from agent_toolkit._common import (
    antigravity_cli,
    process_tree,
    usage_observation,
    usage_settings,
)
from agent_toolkit._testing import claude_usage, usage_routes_support

usage_client = usage_routes_support.usage_client


@pytest.mark.asyncio
async def test_display_refresh_at_five_minutes(usage_client, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 2000000000
    calls = []
    monkeypatch.setattr(usage_refresh.time, "time", lambda: now)

    def refresh(**_kwargs):
        calls.append(now)
        return usage_refresh.RefreshResult([])

    monkeypatch.setattr(usage_refresh, "refresh", refresh)
    assert retained.for_app(usage_client.app).sources["local-usage"][1] == 300
    await usage_routes_support.tick(usage_client, "local-usage")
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
    await usage_routes_support.tick(usage_client, "local-usage")
    stale = await usage_client.post("/api/usage/refresh", json={"force": False})
    assert (await stale.get_json())["last_refresh_at"] == now
    assert calls == [now - 300, now]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (None, 1),
        (subprocess.TimeoutExpired("claude", 30), 1),
        (process_tree.ReclaimError([], [], context="試験"), 1),
        (ValueError("一時的な失敗"), 2),
    ],
)
async def test_display_cycle_starts_the_claude_fetch_a_bounded_number_of_times(
    usage_client, monkeypatch: pytest.MonkeyPatch, failure: Exception | None, expected: int
) -> None:
    now = 2000000000.0
    monkeypatch.setattr(usage_refresh.time, "time", lambda: now)
    starts: list[float] = []

    def run(argv, **_kwargs):
        if "auth" in argv:
            return types.SimpleNamespace(returncode=0, stdout='{"email":"same@example.test","subscriptionType":"pro"}')
        starts.append(now)
        if failure is not None:
            raise failure
        return types.SimpleNamespace(returncode=0, stdout=claude_usage.usage_output({"limits": [{"kind": "weekly_all"}]}))

    async def app_server(_operation):
        return {}

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(usage_refresh.codex_models, "with_app_server", app_server)
    monkeypatch.setattr(claude_usage_refresh.process_tree, "run_with_timeout", run)
    monkeypatch.setattr(usage_routes, "asyncio", types.SimpleNamespace(sleep=sleep))
    for cycle in (1, 2):
        await usage_routes_support.tick(usage_client, "local-usage")
        assert len(starts) == expected * cycle
        now += 300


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
            return usage_refresh.RefreshResult([usage_failures.without_reason("claude")])
        calls.append("display")
        return usage_refresh.RefreshResult([usage_failures.without_reason("codex")])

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
        await asyncio.to_thread(cli_started.wait)
        response = await usage_client.post("/api/usage/refresh", json={"force": True})
        display = asyncio.create_task(usage_routes_support.tick(usage_client, "local-usage"))
        await asyncio.to_thread(display_waiting.wait)
        assert not display.done()
    finally:
        release_cli.set()
        await cli
        if display is not None:
            await display
    assert response is not None
    assert response.status_code == 200
    payload = await (await usage_client.get("/api/usage")).get_json()
    assert payload["refresh_failures"] == (["Claude: 取得失敗"] if same_context else ["Codex: 取得失敗"])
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
            await usage_routes_support.tick(usage_client, "antigravity")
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
        "duration_seconds": 604800.0,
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
            await asyncio.to_thread(started.wait)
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
        await usage_routes_support.tick(usage_client, "antigravity")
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
