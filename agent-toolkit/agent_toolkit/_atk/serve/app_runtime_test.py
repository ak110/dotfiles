import asyncio
import datetime
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import typing

import pytest
import quart
import quart.testing.app

from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import runtime as serve_runtime
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import sessions_remote, state, timings, wi_operations
from agent_toolkit._atk.serve.plans import remote as serve_plan_remote
from agent_toolkit._atk.ssh import config_access, ssh_transport
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._testing.serve_app_support import _REBASE_AWI, _rebasing_notes
from agent_toolkit._testing.serve_support import serving


@pytest.mark.asyncio
async def test_worker_exit_is_request_failure(tmp_path: pathlib.Path) -> None:

    class ExitingOperations(wi_operations.Operations):
        def target_repos(self, status: str = "active", *, now: datetime.datetime | None = None) -> list[str]:
            raise SystemExit(2)

    current = state.ServeState(tmp_path)
    app = serve_app.create_app(
        tmp_path, config.ServeConfig("127.0.0.1", 28766), current, operations=ExitingOperations(tmp_path)
    )
    client = app.test_client()
    for _attempt in range(2):
        response = await client.get("/api/repos")
        assert 400 <= response.status_code < 600
        assert "標準エラー" in (await response.get_json())["error"]
        assert (await client.get("/")).status_code == 200


@pytest.mark.asyncio
async def test_shutdown_request_stops_remote_connections_without_reconnecting(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    started: list[str] = []
    expected_helpers = {f'"{serve_plan_remote.REMOTE_BOOTSTRAP}"', f'"{sessions_remote.REMOTE_BOOTSTRAP}"'}
    started_helpers: set[str] = set()
    helpers_ready = asyncio.Event()
    masters: list[subprocess.Popen[typing.Any]] = []
    real_exec = asyncio.create_subprocess_exec
    real_popen = subprocess.Popen

    def clean_up_masters() -> None:
        for process in masters:
            if process.poll() is None:
                process.kill()
                process.wait()

    request.addfinalizer(clean_up_masters)

    def fake_popen(cmd: typing.Any, *args: typing.Any, **kwargs: typing.Any) -> subprocess.Popen[typing.Any]:
        if isinstance(cmd, list) and cmd[:2] == ["ssh", "-MN"]:
            path = pathlib.Path(cmd[cmd.index("-S") + 1].replace("%%", "%"))
            script = (
                "import socket, sys, threading; s = socket.socket(socket.AF_UNIX); "
                "s.bind(sys.argv[1]); threading.Event().wait()"
            )
            assert not args and kwargs.keys() == {"stdin", "stdout", "stderr", "start_new_session"}
            process = real_popen(
                [sys.executable, "-c", script, path.name],
                cwd=path.parent,
                stdin=kwargs["stdin"],
                stdout=kwargs["stdout"],
                stderr=kwargs["stderr"],
                start_new_session=kwargs["start_new_session"],
            )
            masters.append(process)
            return process
        return real_popen(cmd, *args, **kwargs)

    async def fake_exec(*cmd: typing.Any, **kwargs: typing.Any) -> asyncio.subprocess.Process:
        started.append(" ".join(str(part) for part in cmd))

        remote = str(cmd[-1])
        if not remote.endswith(" serve"):
            return await real_exec(sys.executable, "-c", "print('[]')", **kwargs)
        script = "import os, sys; os.close(1); sys.stdin.read()"
        process = await real_exec(sys.executable, "-c", script, **kwargs)
        if helper := next((name for name in expected_helpers if remote.endswith(f" {name} serve")), None):
            started_helpers.add(helper)
            if started_helpers == expected_helpers:
                helpers_ready.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ssh_transport, "_runtime_directory", lambda: tmp_path if os.name == "posix" else None)
    monkeypatch.setattr(ssh_transport, "_can_own_control", lambda *_args: True)
    monkeypatch.setattr(sessions_remote, "BACKOFF_INITIAL_SEC", 0.01)
    monkeypatch.setattr(serve_plan_remote, "REMOTE_BACKOFF_INITIAL_SEC", 0.01)
    monkeypatch.setattr(config_access, "remote_hosts", lambda: ("remote-host",))
    monkeypatch.setattr(config_access, "remote_snapshot", lambda *_args, **_options: ({"settings": {}}, None))
    current_state = state.ServeState(tmp_path)
    sessions_context = serve_sessions.create_context(
        hostname="local-host",
        claude_home=tmp_path / "claude",
        codex_home=tmp_path / "codex",
        remote_hosts=["remote-host"],
    )
    plans_context = serve_plans.create_context(root=tmp_path / "plans", hostname="local-host", remote_hosts=["remote-host"])
    app = serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        current_state,
        plans_context=plans_context,
        sessions_context=sessions_context,
    )
    async with serving(app):
        assert plans_context.state.remote_tasks, "リモート計画の監視を起動していない"
        assert sessions_context.state.tasks, "リモートセッションの監視を起動していない"
        await helpers_ready.wait()
        assert len(masters) == (1 if os.name == "posix" else 0)
        assert all(process.poll() is None for process in masters)

        tasks = [*sessions_context.state.tasks, *plans_context.state.remote_tasks]
        current_state.request_shutdown()
        while sessions_context.state.tasks or plans_context.state.remote_tasks:
            await asyncio.sleep(0.01)
        count = len(started)
        assert all(task.done() for task in tasks)

    assert len(started) == count
    assert len(masters) == (1 if os.name == "posix" else 0)
    assert all(process.poll() is not None for process in masters)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing", "slow"),
    [
        (("sessions",), False),
        (("plans",), False),
        (("sessions", "plans"), False),
        (("sessions",), True),
        (("plans",), True),
    ],
)
async def test_shutdown_request_releases_both_remote_watches_after_failures(
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    failing: tuple[str, ...],
    slow: bool,
) -> None:
    closing = asyncio.Event()
    stop_reads = serve_runtime.remote_reads.stop

    async def stop_reads_after_marking(app: quart.Quart) -> None:
        closing.set()
        await stop_reads(app)

    monkeypatch.setattr(serve_runtime.remote_reads, "stop", stop_reads_after_marking)

    async def watch(error: Exception | None) -> None:
        if error is not None:
            raise error
        try:
            await asyncio.Event().wait()
        finally:
            if slow:
                await closing.wait()

    def tasks(name: str) -> list[asyncio.Task[None]]:
        errors = [ValueError(f"{name}の一件目"), OSError(f"{name}の二件目")] if name in failing else [None]
        return [asyncio.create_task(watch(error)) for error in errors]

    current_state = state.ServeState(tmp_path)
    sessions_context = serve_sessions.create_context(
        hostname="local-host", claude_home=tmp_path / "claude", codex_home=tmp_path / "codex", remote_hosts=[]
    )
    plans_context = serve_plans.create_context(root=tmp_path / "plans", hostname="local-host", remote_hosts=[])
    app = serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        current_state,
        plans_context=plans_context,
        sessions_context=sessions_context,
    )
    with pytest.raises(quart.testing.app.LifespanError):
        async with serving(app):
            sessions_context.state.tasks.extend(tasks("sessions"))
            sessions_context.state.clients["remote-host"] = serve_sessions.RemoteSessionClient(
                "remote-host", sessions_context.state
            )
            plans_context.state.remote_tasks.extend(tasks("plans"))
            plans_context.state.remote_watchers["remote-host"] = serve_plan_remote.RemoteWatcher(
                "remote-host", plans_context.state
            )
            await asyncio.sleep(0)
            current_state.request_shutdown()
            remaining = {"sessions": sessions_context.state.tasks, "plans": plans_context.state.remote_tasks}
            while any(remaining[name] for name in (failing if slow else remaining)):
                await asyncio.sleep(0.01)
            assert any(remaining.values()) is slow
        assert not sessions_context.state.clients and not plans_context.state.remote_watchers

    def messages(error: BaseException) -> list[str]:
        if isinstance(error, BaseExceptionGroup):
            return [message for nested in error.exceptions for message in messages(nested)]
        return [str(error)]

    logged = [record.exc_info[1] for record in caplog.records if record.exc_info and record.exc_info[1]]
    assert len(logged) == 1
    assert messages(logged[0]) == [f"{name}の{order}" for name in failing for order in ("一件目", "二件目")]


@pytest.mark.asyncio
async def test_reads_respond_while_updates_wait_for_lock(
    tmp_path: pathlib.Path, make_clean_repo: typing.Callable[..., pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = _rebasing_notes(tmp_path, make_clean_repo)
    rebase_dir = subprocess.run(
        ["git", "-C", str(notes), "rev-parse", "--git-path", "rebase-merge"], check=True, capture_output=True, text=True
    ).stdout.strip()
    (notes / rebase_dir).rmdir()
    timing_log = tmp_path / "timings.jsonl"
    app = serve_app.create_app(
        notes, config.ServeConfig("127.0.0.1", 28766), state.ServeState(notes), worker_limit=2, timing_log_path=timing_log
    )
    client = app.test_client()
    locked = threading.Event()
    release = threading.Event()

    def hold_lock() -> None:
        with _wi_sync.repo_lock(notes):
            locked.set()
            release.wait()

    holder = threading.Thread(target=hold_lock)
    holder.start()
    await asyncio.to_thread(locked.wait)
    attempting: asyncio.Queue[None] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    repo_lock = _wi_sync.repo_lock

    def observed_lock(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        loop.call_soon_threadsafe(attempting.put_nowait, None)
        return repo_lock(*args, **kwargs)

    monkeypatch.setattr(_wi_sync, "repo_lock", observed_lock)
    updates = [
        asyncio.ensure_future(
            client.put(
                "/api/entries/inbox/entry.md",
                json={"content": _REBASE_AWI.replace("本文", f"変更{index}"), "expected_content": _REBASE_AWI},
                headers={"X-Atk-Request-Id": f"update-{index}"},
            )
        )
        for index in range(3)
    ]
    for _ in range(2):
        await attempting.get()
    try:
        assert not any(update.done() for update in updates)
        listed, waiting, detail, searched, repos = await asyncio.gather(
            client.get("/api/entries?view=normal", headers={"X-Atk-Request-Id": "read-normal"}),
            client.get("/api/entries?view=waiting", headers={"X-Atk-Request-Id": "read-waiting"}),
            client.get("/api/entries/inbox/entry.md", headers={"X-Atk-Request-Id": "read-detail"}),
            client.get("/api/entries?status=all&q=%E7%A7%98%E5%8C%BF%E8%AA%9E"),
            client.get("/api/repos"),
        )
    finally:
        release.set()
    responses = await asyncio.gather(*updates)
    await asyncio.to_thread(holder.join)

    assert [response.status_code for response in (listed, waiting, detail, searched, repos)] == [200] * 5
    assert (await detail.get_json())["entry"]["content"] == _REBASE_AWI
    assert sorted(response.status_code for response in responses)[0] == 200
    records = [json.loads(line) for line in timing_log.read_text(encoding="utf-8").splitlines()]
    detail_record = next(record for record in records if record.get("request_id") == "read-detail")
    assert detail_record["route"] == "/api/entries/<state_name>/<filename>"
    assert detail_record["filename"] == "entry.md"
    assert detail_record["lock_wait_ms"] == 0
    views = {record["request_id"]: record.get("view") for record in records}
    assert (views["read-normal"], views["read-waiting"], views["read-detail"]) == ("normal", "waiting", None)
    update_records = [record for record in records if str(record.get("request_id", "")).startswith("update-")]
    assert len(update_records) == 3
    assert max(record["lock_wait_ms"] for record in update_records) > 0
    assert all({"total_ms", "queue_ms", "work_ms", "lock_hold_ms", "status"} <= record.keys() for record in update_records)
    raw = timing_log.read_text(encoding="utf-8")
    assert "変更0" not in raw
    assert "秘匿語" not in raw


@pytest.mark.asyncio
async def test_request_record_names_the_page_and_screen(tmp_path: pathlib.Path) -> None:
    timing_log = tmp_path / "timings.jsonl"
    app = serve_app.create_app(
        tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path), timing_log_path=timing_log
    )
    client = app.test_client()
    shown = {"X-Atk-Page": "page1", "X-Atk-Screen": "wi"}
    await client.get("/api/repos", headers=shown)
    await client.get("/api/repos", headers={**shown, "X-Atk-Screen": "usage", "X-Atk-Hidden-Screen": "1"})
    await client.get("/api/repos", headers={"X-Atk-Page": "不正 な値".encode().decode("latin-1")})

    records = [json.loads(line) for line in timing_log.read_text(encoding="utf-8").splitlines()]
    assert [(record.get("page"), record.get("screen"), record.get("hidden")) for record in records] == [
        ("page1", "wi", None),
        ("page1", "usage", True),
        (None, None, None),
    ]


@pytest.mark.asyncio
async def test_stall_is_recorded_only_when_processing_stops(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "timings.jsonl"
    monkeypatch.setattr(timings, "_STALL_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(timings, "_STALL_SECONDS", 0.3)
    task = asyncio.create_task(timings.record_stalls(timings.TimingLog(log)))
    await asyncio.sleep(0.03)
    time.sleep(0.4)  # noqa: ASYNC251  # イベントループの停止を作る
    while not log.exists():
        await asyncio.sleep(0.01)
    task.cancel()
    record = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert record["kind"] == "stall"
    assert record["total_ms"] >= 300
    assert record["cpu_ms"] < record["total_ms"]


@pytest.mark.asyncio
async def test_timing_api_records_only_allowed_browser_fields(tmp_path: pathlib.Path) -> None:
    timing_log = tmp_path / "timings.jsonl"
    app = serve_app.create_app(
        tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path), timing_log_path=timing_log
    )
    client = app.test_client()
    response = await client.post(
        "/api/timings",
        json={
            "records": [
                {"screen": "wi", "operation": "GET /api/entries", "fetch_ms": 12.34, "render_ms": 5, "content": "本文"},
                {
                    "screen": "wi",
                    "operation": "save",
                    "kind": "operation",
                    "operation_id": "abc123",
                    "queued_ms": 40,
                    "total_ms": 812.04,
                    "query": "検索語",
                },
                {"screen": "wi", "fetch_ms": 1},
                "不正",
            ]
        },
    )
    invalid = await client.post("/api/timings", json={"records": "x"})

    assert (response.status_code, invalid.status_code) == (204, 400)
    records = [json.loads(line) for line in timing_log.read_text(encoding="utf-8").splitlines()]
    assert [{key: value for key, value in record.items() if key != "at"} for record in records] == [
        {
            "source": "browser",
            "screen": "wi",
            "operation": "GET /api/entries",
            "fetch_ms": 12.3,
            "render_ms": 5.0,
        },
        {
            "source": "browser",
            "screen": "wi",
            "operation": "save",
            "kind": "operation",
            "operation_id": "abc123",
            "queued_ms": 40.0,
            "total_ms": 812.0,
        },
    ]


def test_timing_log_rotates_to_one_generation(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "serve" / "timings.jsonl"
    log = timings.TimingLog(path, max_bytes=200)
    for index in range(20):
        log.write({"index": index, "padding": "x" * 30})

    rotated = path.with_name("timings.jsonl.1")
    assert path.stat().st_size <= 200
    assert rotated.stat().st_size <= 200
    assert sorted(path.parent.iterdir()) == sorted([path, rotated])
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["index"] == 19
