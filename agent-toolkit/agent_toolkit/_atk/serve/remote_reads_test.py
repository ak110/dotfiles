# pylint: disable=protected-access

import asyncio
import pathlib
import subprocess
import threading
import time
import typing

import pytest
import quart

from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import config, remote_reads, settings_routes, state, usage_routes
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import sessions as serve_sessions

_HOST = "remote-host"
_SNAPSHOT = {"settings": {"serve_host": {}}, "model_candidates": {}, "model_candidate_engines": ["agy"]}


class _SlowRead:
    """解放されるまで返らない遠隔取得の偽物。実際のsshは起動しない。  pyfltr: allow-comment"""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.started = asyncio.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def block(self) -> None:
        self.loop.call_soon_threadsafe(self.started.set)
        try:
            self.release.wait(30)
        finally:
            self.finished.set()


def _app(tmp_path: pathlib.Path) -> quart.Quart:
    return serve_app.create_app(
        tmp_path,
        config.ServeConfig("127.0.0.1", 28766),
        state.ServeState(tmp_path),
        plans_context=serve_plans.create_context(root=tmp_path / "plans", hostname="local-host", remote_hosts=[]),
        sessions_context=serve_sessions.create_context(
            hostname="local-host", claude_home=tmp_path / "claude", codex_home=tmp_path / "codex", remote_hosts=[]
        ),
    )


async def _start_settings_read(app: quart.Quart, read: _SlowRead, monkeypatch: pytest.MonkeyPatch) -> None:
    def snapshot(_host: str, **_kwargs: typing.Any) -> tuple[dict[str, typing.Any], typing.Any]:
        read.block()
        return {"settings": {}}, settings_routes._ssh

    monkeypatch.setattr(settings_routes, "_remote_snapshot", snapshot)
    response = await app.test_client().get(f"/api/settings?host={_HOST}&selection=1")
    assert (await response.get_json())["settings_state"] == "pending"


async def _start_usage_read(app: quart.Quart, read: _SlowRead, monkeypatch: pytest.MonkeyPatch) -> None:
    def usage(_host: str) -> dict[str, typing.Any]:
        read.block()
        return {"error": "偽物"}

    monkeypatch.setattr(usage_routes, "_remote_usage", usage)
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: (_HOST,))
    client = app.test_client()
    # 要求は取得の終わりまで応答しないため、取得を始めたところで要求だけを打ち切る。  # pyfltr: allow-comment
    request = asyncio.create_task(client.post("/api/usage/remote", json={"host": _HOST, "force": True}))
    await asyncio.wait_for(read.started.wait(), 5)
    request.cancel()
    await asyncio.gather(request, return_exceptions=True)


async def _start_catalog_read(app: quart.Quart, read: _SlowRead, monkeypatch: pytest.MonkeyPatch) -> None:
    def runner(_host: str, operation: str, _payload: typing.Any) -> subprocess.CompletedProcess[bytes]:
        assert operation == "atk config snapshot --read-only --observe-model-catalog"
        read.block()
        return subprocess.CompletedProcess([], 1, b"", b"")

    monkeypatch.setattr(settings_routes, "_remote_snapshot", lambda _host, **_kwargs: (dict(_SNAPSHOT), runner))
    # Quartの停止処理が背景のタスクを待つ時間を縮め、取り消しの後もスレッドが残る状況にする。  # pyfltr: allow-comment
    app.config["BACKGROUND_TASK_SHUTDOWN_TIMEOUT"] = 0.05
    assert (await app.test_client().get(f"/api/settings?host={_HOST}&selection=1")).status_code == 200


_STARTS = {
    "start_remote": _start_settings_read,
    "refresh_remote_usage": _start_usage_read,
    "refresh_remote_catalog": _start_catalog_read,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("route", list(_STARTS))
async def test_shutdown_waits_for_remote_reads_started_apart_from_requests(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """待たないと、取得のスレッドが停止の後もsshを起動し、次の試験の時間帯へ持ち越す。  pyfltr: allow-comment"""
    monkeypatch.setattr(settings_routes, "_remote_hosts", lambda: (_HOST,))
    read = _SlowRead(asyncio.get_running_loop())
    app = _app(tmp_path)
    await app.startup()
    try:
        await _STARTS[route](app, read, monkeypatch)
        await asyncio.wait_for(read.started.wait(), 5)
    finally:
        shutdown = asyncio.create_task(app.shutdown())
        try:
            done, _pending = await asyncio.wait({shutdown}, timeout=1.0)
        finally:
            read.release.set()
            await shutdown
    assert not done, "停止処理が遠隔取得の終わりを待たずに戻った"
    assert read.finished.is_set()
    with pytest.raises(remote_reads.Stopped):
        await remote_reads.run(app, read.block)


@pytest.mark.asyncio
async def test_shutdown_gives_up_unfinished_remote_reads_at_the_limit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = 0.5
    monkeypatch.setattr(remote_reads, "STOP_SECONDS", limit)
    monkeypatch.setattr(settings_routes, "_remote_hosts", lambda: (_HOST,))
    read = _SlowRead(asyncio.get_running_loop())
    app = _app(tmp_path)
    await app.startup()
    try:
        await _start_settings_read(app, read, monkeypatch)
        await asyncio.wait_for(read.started.wait(), 5)
        started = time.monotonic()
        await app.shutdown()
        elapsed = time.monotonic() - started
        assert limit <= elapsed < limit + 5
        assert not read.finished.is_set()
    finally:
        read.release.set()


def test_stop_limit_covers_the_longest_remote_read() -> None:
    longest = sum(
        settings_routes._setting_timeout(operation, None)
        for operation in ("uname -s", "atk config snapshot --read-only --observe-usage", "atk config snapshot --help")
    )
    catalog = settings_routes._setting_timeout("atk config snapshot --read-only --observe-model-catalog", None)
    assert remote_reads.STOP_SECONDS == longest >= catalog
