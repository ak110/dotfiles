import asyncio
import json
import pathlib
import subprocess
import threading
import types
import typing

import pytest
import quart

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import repository_counts
from agent_toolkit._atk.serve import (
    agent_routes,
    plans,
    process_loop_remote,
    process_loop_status,
    process_loop_transcript,
    resident_client,
    retained,
    sessions,
    settings_routes,
    shell_routes,
    usage_routes,
)
from agent_toolkit._atk.serve.notice_queue import NoticeQueue
from agent_toolkit._atk.serve.plans import roots as plans_roots
from agent_toolkit._atk.serve_config import ServeConfig
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._testing.serve_sessions_support import _context


@pytest.mark.asyncio
async def test_reading_all_screens_twice_never_starts_ssh(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    app = quart.Quart(__name__)

    async def ssh(host, operation, _args):
        calls.append((host, operation))
        return json.dumps({"roots": [], "records": {}})

    def snapshot(host, **options):
        calls.append((host, "usage" if options.get("observe_usage") else "settings"))
        return {"settings": {}, "usage_display": {"windows": []}}, None

    async def locate(_context, _local, _previous):
        calls.append(("zeta", "locate"))
        return (process_loop_remote.RunningPlace("zeta", "user@zeta"),)

    async def read(_context, host, operation, args):
        calls.append((host, operation))
        if operation == process_loop_remote.STATUS:
            return {"status": {"at": args["at"], "lanes": 1}}
        if operation == process_loop_remote.REPORTS:
            return {"reports": []}
        if operation == process_loop_remote.REPOSITORIES:
            return {"repositories": []}
        return {"events": [], "before": None}

    context = _context(tmp_path, remote_hosts=["zeta", "alpha"], ssh_runner=ssh)
    monkeypatch.setattr(process_loop_remote, "running_places", locate)
    monkeypatch.setattr(process_loop_remote, "read", read)
    monkeypatch.setattr(repository_counts, "read", lambda *_args: [])
    monkeypatch.setattr(config_access, "remote_hosts", lambda: context.remote_hosts)
    monkeypatch.setattr(config_access, "remote_snapshot", snapshot)
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: context.remote_hosts)
    monkeypatch.setattr(usage_routes, "_display_data", lambda *_args: {"windows": []})
    agent_routes.register_agent_routes(app, context, None)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    usage_routes.register_usage_routes(app)
    process_loop_transcript.register(app, context, tmp_path / "private-notes", directory=lambda: tmp_path)
    process_loop_status.register(app, typing.cast(typing.Any, types.SimpleNamespace()), context)
    store = retained.for_app(app)
    for source in ("catalog", "local-usage", "rate", "budget", "antigravity"):
        del store.sources[source]

    await app.startup()
    try:
        while not store.get("loop-log", "zeta").value or any(sample.value is None for sample in store.samples.values()):
            await asyncio.sleep(0.01)
        before = list(calls)
        for host in context.remote_hosts:
            assert {"agents-list", "settings", "usage"} <= {op for name, op in before if name == host}
        assert ("zeta", process_loop_remote.TRANSCRIPT) in before
        client = app.test_client()
        for _ in range(2):
            for path in (
                "usage",
                "agents/hosts",
                "process-loop/reports",
                "process-loop/repositories",
                "process-loop/transcript",
                "process-loop/status",
            ):
                assert (await client.get("/api/" + path)).status_code == 200
            for host in context.remote_hosts:
                for path in ("settings", "agents/list"):
                    assert (await client.get(f"/api/{path}?host={host}")).status_code == 200
        assert calls == before
    finally:
        await app.shutdown()
    assert not store.samples


@pytest.mark.asyncio
async def test_reconnect_without_a_reader_preserves_the_previous_value(monkeypatch: pytest.MonkeyPatch) -> None:
    store = retained.for_app(quart.Quart(__name__))
    monkeypatch.setattr(retained, "BACKOFF_INITIAL_SEC", 0.01)
    hosts = ("zeta",)
    calls = []
    offline = False

    async def read(host):
        calls.append(host)
        if offline:
            raise ConnectionError("切断")
        return {"version": len(calls)}

    store.register("usage", read, 300, lambda: hosts)
    await store.start()
    try:
        sample = store.get("usage", "zeta")
        while sample.value is None:
            await asyncio.sleep(0)
        offline = True
        store.request("usage")
        while sample.error is None:
            await asyncio.sleep(0)
        assert sample.value == {"version": 1}
        offline = False
        while sample.error is not None:
            await asyncio.sleep(0.01)
        assert sample.value == {"version": 3}
        hosts = ("alpha",)
        await store.configure()
        while store.get("usage", "alpha").value is None:
            await asyncio.sleep(0)
        assert calls == ["zeta", "zeta", "zeta", "alpha"]
        assert sample.task and sample.task.done()
        assert ("usage", "zeta") not in store.samples
    finally:
        await store.stop()


@pytest.mark.asyncio
async def test_a_slower_host_change_does_not_bring_back_a_removed_host() -> None:
    store = retained.for_app(quart.Quart(__name__))
    hosts = ("first",)
    stopping, release = asyncio.Event(), asyncio.Event()

    async def read(host):
        if host != "first":
            return {}
        try:
            await asyncio.Event().wait()
        finally:
            stopping.set()
            await release.wait()

    store.register("settings", read, 300, lambda: hosts)
    await store.start()
    try:
        while not store.get("settings", "first").reading:
            await asyncio.sleep(0)
        hosts = ("second",)
        slower = asyncio.create_task(store.configure())
        await stopping.wait()
        hosts = ("third",)
        await store.configure()
        release.set()
        await slower
        assert set(store.samples) == {("settings", "third")}
    finally:
        release.set()
        await store.stop()


@pytest.mark.asyncio
async def test_hosts_changed_by_the_cli_reach_every_screen(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def stay(_self):
        await asyncio.Event().wait()

    async def answer(_host, operation, _args):
        return json.dumps({"roots": []} if operation == "agents-list" else {"entries": []})

    def save(*hosts: str) -> None:
        config_settings.save_config({"remote_hosts": json.dumps(hosts)})

    save("zeta", "alpha")
    monkeypatch.setattr(resident_client.ResidentHelperClient, "run", stay)
    monkeypatch.setattr(settings_routes.config_screen, "settings_snapshot", lambda _home: {"settings": {}})
    monkeypatch.setattr(config_access, "remote_snapshot", lambda *_args, **_options: ({"settings": {}}, None))
    app = quart.Quart(__name__)
    hosts = ("zeta", "alpha")
    records = _context(tmp_path, remote_hosts=hosts, ssh_runner=answer)
    documents = plans.create_context(root=tmp_path, hostname=records.hostname, remote_hosts=hosts)
    shell_routes.register_plan_routes(app, documents)
    app.config.update(SESSIONS_CONTEXT=records, PLANS_CONTEXT=documents)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    agent_routes.register_agent_routes(app, records, None)
    store = retained.for_app(app)
    del store.sources["catalog"]
    await app.startup()
    sessions.start_remote_clients(records)
    plans.start_remote_watchers(documents)
    try:
        await store.get("local-settings").ready.wait()
        old = [*records.state.tasks, *documents.state.remote_tasks]
        assert [task.get_name() for task in old] == ["zeta", "alpha"] * 2
        await sessions.list_sessions(records)
        documents.state.remote_files["alpha"] = [_plan_entry("alpha")]
        documents.state.host_status["alpha"] = "disconnected"
        notices = await plans.subscribe(documents.state)

        save("beta", "zeta")
        await store.reread("local-settings", "")

        assert records.remote_hosts == tuple(documents.remote_hosts) == ("beta", "zeta")
        await asyncio.wait([task for task in old if task.get_name() == "alpha"])
        assert not any(task.done() for task in old if task.get_name() == "zeta")
        tasks = [*records.state.tasks, *documents.state.remote_tasks]
        assert sorted(task.get_name() for task in tasks) == ["beta", "beta", "zeta", "zeta"]
        assert set(records.state.clients) == set(documents.state.remote_watchers) == {"beta", "zeta"}
        assert "alpha" not in records.state.remote_lists
        assert await plans.all_entries(documents) == []
        client = app.test_client()
        assert (await (await client.get("/api/agents/hosts")).get_json())["remote"] == ["beta", "zeta"]
        assert (await client.post("/api/review-records/retry-host?host=beta")).status_code == 204
        assert (await client.post("/api/review-records/retry-host?host=alpha")).status_code == 404
        assert {host for kind, host in store.samples if kind in {"agents-list", "settings"}} == {"beta", "zeta"}
        sent = [json.loads(await notices.get()) for _ in range(4)]
        assert {"type": "host-status", "host": "alpha", "status": None} in sent
        assert {"type": "refresh"} in sent
    finally:
        await sessions.stop_remote_clients(records)
        await plans.stop_remote_watchers(documents)
        await app.shutdown()


def _plan_entry(host: str) -> plans_roots.FileEntry:
    return plans_roots.FileEntry(host, "p.md", "p.md", "", "", 0, 0)


@pytest.mark.asyncio
async def test_the_later_of_two_host_changes_wins(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = ("first",)
    started, release = threading.Event(), threading.Event()

    def read() -> tuple[str, ...]:
        hosts = saved
        if hosts == ("first",):
            started.set()
            release.wait()
        return hosts

    monkeypatch.setattr(config_access, "remote_hosts", read)
    app = quart.Quart(__name__)
    records = app.config["SESSIONS_CONTEXT"] = _context(tmp_path)
    documents = app.config["PLANS_CONTEXT"] = plans.create_context(root=tmp_path, hostname=records.hostname)
    store = retained.for_app(app)
    earlier = asyncio.create_task(store.follow_hosts("settings"))
    await asyncio.to_thread(started.wait)
    saved = ("second",)
    later = asyncio.create_task(store.follow_hosts("settings"))
    if not store._hosts_lock.locked():
        await later
    release.set()
    await asyncio.gather(earlier, later)
    assert records.remote_hosts == tuple(documents.remote_hosts) == ("second",)


@pytest.mark.asyncio
async def test_a_disconnected_request_still_announces_the_changed_hosts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_access, "remote_hosts", lambda: ("new",))
    app = quart.Quart(__name__)
    records = app.config["SESSIONS_CONTEXT"] = _context(tmp_path)
    app.config["PLANS_CONTEXT"] = plans.create_context(root=tmp_path, hostname=records.hostname)
    store = retained.for_app(app)
    started, release, announced = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def configure() -> None:
        started.set()
        await release.wait()

    async def publish(kind: str, _host: str) -> None:
        if kind == "hosts":
            announced.set()

    monkeypatch.setattr(store, "configure", configure)
    monkeypatch.setattr(store, "publish", publish)
    request = asyncio.create_task(store.follow_hosts("settings"))
    await started.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    release.set()
    await announced.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["list", "search", "failed-search"])
async def test_a_removed_host_leaves_no_result_of_a_read_in_progress(tmp_path: pathlib.Path, held: str) -> None:
    asked: list[str] = []
    release = asyncio.Event()

    async def answer(_host, operation, _args):
        asked.append(operation)
        if operation in {held, "search"}:
            await release.wait()
        if held == "failed-search" and operation == "search":
            raise TimeoutError
        if operation == "search":
            return json.dumps({"paths": ["/records/one.jsonl", "p.md"]})
        return json.dumps({"entries": [{"engine": "claude", "path": "/records/one.jsonl"}]})

    app = quart.Quart(__name__)
    records = app.config["SESSIONS_CONTEXT"] = _context(tmp_path / "home", remote_hosts=["gone"], ssh_runner=answer)
    documents = app.config["PLANS_CONTEXT"] = plans.create_context(
        root=tmp_path, hostname=records.hostname, remote_hosts=["gone"], ssh_runner=answer
    )
    documents.state.remote_files["gone"] = [_plan_entry("gone")]
    failures: dict[str, int] = {}
    listed = asyncio.create_task(sessions.list_sessions(records))
    if held != "list":
        await listed
    searched = asyncio.create_task(sessions.search_sessions(records, "word"))
    found = asyncio.create_task(plans.search_entries(documents, "word", failures=failures))
    while asked.count("search") < (1 if held == "list" else 2):
        await asyncio.sleep(0)
    await retained.for_app(app).follow_hosts("settings")
    release.set()
    if held == "list":
        assert await listed == ([], [])
    assert await searched == ([], [], {})
    assert (await found, failures) == ([], {})


@pytest.mark.asyncio
async def test_initial_reads_share_inflight_local_samples(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = quart.Quart(__name__)
    context = _context(tmp_path, remote_hosts=[])
    store = retained.for_app(app)
    calls = {"settings": 0, "agents": 0}

    def settings(_home: pathlib.Path) -> dict[str, typing.Any]:
        calls["settings"] += 1
        return {"settings": {"number": calls["settings"]}}

    def listing() -> list[dict[str, typing.Any]]:
        calls["agents"] += 1
        return []

    monkeypatch.setattr(settings_routes.config_screen, "settings_snapshot", settings)
    settings_routes.register_settings_routes(app, ServeConfig("127.0.0.1", 8080))
    agent_routes.register_agent_routes(app, context, listing)
    del store.sources["catalog"]
    await app.startup()
    try:
        await asyncio.gather(store.get("local-settings").ready.wait(), store.get("local-agents").ready.wait())
        assert calls == {"settings": 1, "agents": 1}
        client = app.test_client()
        for path in ("/api/settings", "/api/agents/list"):
            assert (await client.get(path, headers={"X-Atk-Preload": "1"})).status_code == 200
        assert calls == {"settings": 1, "agents": 1}
        store.request("local-settings", invalidate=True)
        response = await client.get("/api/settings", headers={"X-Atk-Preload": "1"})
        assert (await response.get_json())["settings"]["number"] == 2
        assert (await client.get("/api/agents/list")).status_code == 200
        assert calls == {"settings": 2, "agents": 2}
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_watched_only_observation_stops_while_no_screen_subscribes(monkeypatch: pytest.MonkeyPatch) -> None:
    app = quart.Quart(__name__)
    subscribers: set[NoticeQueue] = set()
    app.config["SESSIONS_CONTEXT"] = types.SimpleNamespace(
        state=types.SimpleNamespace(subscribers=subscribers, lock=asyncio.Lock())
    )
    monkeypatch.setattr(retained, "_WATCH_CHECK_SECONDS", 0.01)
    store = retained.for_app(app)
    calls = {"watched": 0, "always": 0}

    def reader(kind: str) -> retained.Reader:
        async def read(_host: str) -> dict[str, typing.Any]:
            calls[kind] += 1
            return {"count": calls[kind]}

        return read

    store.register("watched", reader("watched"), 0.05, watched_only=True)
    store.register("always", reader("always"), 0.05)
    await store.start()
    try:
        await store.get("watched").ready.wait()
        while calls["always"] < 4:
            await asyncio.sleep(0.01)
        assert calls["watched"] == 1
        subscribers.add(NoticeQueue())
        while calls["watched"] < 3:
            await asyncio.sleep(0.01)
        subscribers.clear()
        settled = calls["always"] + 2
        while calls["always"] < settled:
            await asyncio.sleep(0.01)
        paused, resumed = calls["watched"], calls["always"] + 4
        while calls["always"] < resumed:
            await asyncio.sleep(0.01)
        assert calls["watched"] == paused
        store.request("watched")
        while calls["watched"] == paused:
            await asyncio.sleep(0.01)
    finally:
        await store.stop()


@pytest.mark.asyncio
async def test_preload_reads_again_when_the_unwatched_agents_sample_is_stale(tmp_path: pathlib.Path) -> None:
    app = quart.Quart(__name__)
    context = _context(tmp_path, remote_hosts=[])
    app.config["SESSIONS_CONTEXT"] = context
    store = retained.for_app(app)
    calls = []

    def listing() -> list[dict[str, typing.Any]]:
        calls.append(1)
        return []

    agent_routes.register_agent_routes(app, context, listing)
    await app.startup()
    try:
        await store.get("local-agents").ready.wait()
        client = app.test_client()
        assert (await client.get("/api/agents/list", headers={"X-Atk-Preload": "1"})).status_code == 200
        assert len(calls) == 1
        sample = store.get("local-agents")
        assert sample.refreshed_at is not None
        sample.refreshed_at -= 100
        assert (await client.get("/api/agents/list", headers={"X-Atk-Preload": "1"})).status_code == 200
        assert len(calls) == 2
    finally:
        await app.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [False, True])
async def test_requests_during_a_stale_reread_share_it_unless_a_save_discards_it(saved: bool) -> None:
    app = quart.Quart(__name__)
    store = retained.for_app(app)
    started: asyncio.Queue[asyncio.Future[int]] = asyncio.Queue()

    async def read(_host: str) -> dict[str, typing.Any]:
        result = asyncio.get_running_loop().create_future()
        started.put_nowait(result)
        return {"version": await result}

    async def preload(asked: asyncio.Event) -> typing.Any:
        async with app.test_request_context("/", headers={"X-Atk-Preload": "1"}):
            asked.set()
            return await store.local("listing")

    store.register("listing", read, 10, watched_only=True)
    await store.start()
    try:
        (await started.get()).set_result(1)
        sample = store.get("listing")
        await sample.ready.wait()
        assert sample.refreshed_at is not None
        sample.refreshed_at -= 100
        first = asyncio.create_task(preload(asyncio.Event()))
        reread = await started.get()
        asked = asyncio.Event()
        second = asyncio.create_task(preload(asked))
        await asked.wait()
        if saved:
            store.request("listing", invalidate=True)
        reread.set_result(2)
        if saved:
            (await started.get()).set_result(3)
        assert await asyncio.gather(first, second) == [{"version": 3 if saved else 2}] * 2
        assert started.empty()
    finally:
        await store.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failure", "asked", "peeked", "hidden", "slow"])
async def test_after_a_restart_the_agents_listing_is_read_before_other_local_values(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    if outcome == "slow":
        monkeypatch.setattr(retained, "_FOREMOST_LIMIT_SECONDS", 0.05)
    app = quart.Quart(__name__)
    store = retained.for_app(app)
    order: list[str] = []
    release = asyncio.Event()

    async def agents(_host: str) -> dict[str, typing.Any]:
        order.append("agents")
        await release.wait()
        order.append("agents-end")
        if outcome == "failure":
            raise OSError("読めない")
        return {}

    def other(name: str) -> typing.Callable[[str], typing.Awaitable[dict[str, typing.Any]]]:
        async def read(host: str) -> dict[str, typing.Any]:
            order.append(name + host)
            return {}

        return read

    async def texts() -> None:
        await store.after_foremost()
        order.append("texts")

    store.register("budget", other("budget"), 300)
    store.register("settings", other("settings@"), 300, lambda: ("zeta",))
    store.register("local-agents", agents, 300)
    await store.start()
    warmup = asyncio.create_task(texts())
    try:
        await store.get("settings", "zeta").ready.wait()
        while "agents" not in order:
            await asyncio.sleep(0)
        if outcome == "asked":
            async with app.test_request_context("/", headers={"X-Atk-Preload": "1"}):
                await store.local("budget")
        elif outcome == "peeked":
            async with app.test_request_context("/"):
                await store.get("budget").ready.wait()
        elif outcome == "slow":
            await store.get("budget").ready.wait()
            await warmup
        else:
            if outcome == "hidden":
                async with app.test_request_context("/", headers={"X-Atk-Hidden-Screen": "1"}):
                    store.get("budget")
                    await asyncio.sleep(0.05)
            assert set(order) == {"agents", "settings@zeta"}
        before = list(order)
        release.set()
        await store.get("local-agents").ready.wait()
        await store.get("budget").ready.wait()
        await warmup
        ended = order.index("agents-end")
        assert ("budget" in before) == (outcome in {"asked", "peeked", "slow"})
        assert (order.index("texts") < ended) == (outcome == "slow")
        assert order.count("budget") == 1
    finally:
        await store.stop()
        warmup.cancel()


@pytest.mark.asyncio
async def test_reread_waits_for_a_read_that_starts_after_the_request() -> None:
    gates = [asyncio.Event(), asyncio.Event()]
    started = asyncio.Event()
    calls = 0

    async def read(_host: str) -> dict[str, typing.Any]:
        nonlocal calls
        calls += 1
        started.set()
        await gates[calls - 1].wait()
        return {"number": calls}

    store = retained.Observations(quart.Quart(__name__))
    hosts = ("peer",)
    store.register("kind", read, 600, lambda: hosts)
    await store.start()
    await started.wait()
    asked = asyncio.create_task(store.reread("kind", "peer"))
    await asyncio.sleep(0)
    started.clear()
    gates[0].set()
    await started.wait()
    assert not asked.done()
    gates[1].set()
    await asked
    assert store.get("kind", "peer").value == {"number": 2}

    gates.append(asyncio.Event())
    removed = asyncio.create_task(store.reread("kind", "peer"))
    await asyncio.sleep(0.01)
    hosts = ()
    await store.configure()
    await removed
    await store.stop()


@pytest.mark.asyncio
async def test_failed_reads_leave_their_reason_in_the_log_once(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger=retained.logger.name)
    outcomes: list[Exception | None] = []

    async def read(_host: str) -> dict[str, typing.Any]:
        if (error := outcomes.pop(0)) is not None:
            raise error
        return {}

    async def refresh(*planned: Exception | None) -> list[tuple[str, str]]:
        caplog.clear()
        outcomes.extend(planned)
        for _ in planned:
            await store.refresh("kind", "peer", sample)
        return [(record.levelname, record.getMessage()) for record in caplog.records]

    store = retained.Observations(quart.Quart(__name__))
    store.register("kind", read, 600)
    sample = retained.Sample()

    def slow(seconds: float) -> Exception:
        error = subprocess.TimeoutExpired(["ssh", "peer", "長いスクリプト"], seconds)
        error.add_note("設定取得")
        return error

    [(level, message)] = await refresh(slow(4.9), slow(5.0), slow(5.1))
    assert level == "WARNING", "値が1つもない間は、1回目から画面に失敗を出す"
    assert "kind=kind host=peer: TimeoutExpired: 4.9秒で時間切れ。設定取得" in message and "長いスクリプト" not in message
    [(level, message)] = await refresh(None, None)
    assert level == "INFO" and "回復" in message
    rows = await refresh(OSError("切断"), OSError("切断"), OSError("切断"), PermissionError("拒否"), OSError("切断"))
    assert [level for level, _ in rows] == ["INFO", "WARNING", "WARNING"]
    assert "Traceback" not in caplog.text and __file__ not in caplog.text
    await refresh(None)
    [(level, message)] = await refresh(ValueError("password=dummy-value"))
    assert level == "INFO"
    assert "ValueError" in message and __file__ in message and "dummy-value" not in message
