import asyncio
import pathlib
import sys
import threading
import time
import typing

import pytest
import quart

from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import config, remote_reads, retained, settings_routes, state, usage_routes
from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import codex_models, process_tree

pytestmark = pytest.mark.usefixtures("own_process_tree")

_HOST = "remote-host"


class _SlowRead:
    """終わらない遠隔取得の偽物。sshの代わりに眠り続ける子プロセスを起動する。  pyfltr: allow-comment"""

    def __init__(self, loop: asyncio.AbstractEventLoop, *, child: bool = True) -> None:
        self.loop = loop
        self.child = child
        self.started = asyncio.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def block(self) -> None:
        self.loop.call_soon_threadsafe(self.started.set)
        try:
            if self.child:
                process_tree.run_with_timeout([sys.executable, "-c", "import time; time.sleep(20)"], timeout=20)
            else:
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
        return {"settings": {}}, config_access.run_posix

    monkeypatch.setattr(config_access, "remote_snapshot", snapshot)
    store = retained.for_app(app)
    store.sources = {"settings": store.sources["settings"]}
    await app.startup()
    response = await app.test_client().get(f"/api/settings?host={_HOST}&selection=1")
    assert (await response.get_json())["settings_state"] == "pending"


async def _start_usage_read(app: quart.Quart, read: _SlowRead, monkeypatch: pytest.MonkeyPatch) -> None:
    def usage(_host: str) -> dict[str, typing.Any]:
        read.block()
        return {"error": "偽物"}

    monkeypatch.setattr(usage_routes, "_remote_usage", usage)
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: (_HOST,))
    store = retained.for_app(app)
    store.sources = {"usage": store.sources["usage"]}
    await app.startup()
    await read.started.wait()
    response = await app.test_client().post("/api/usage/remote", json={"host": _HOST, "force": False})
    assert (await response.get_json())["pending"]


async def _start_local_usage_read(app: quart.Quart, read: _SlowRead, monkeypatch: pytest.MonkeyPatch) -> None:
    """手元の利用枠の照会も停止で打ち切る（2026-12-15、停止後に照会の子を待ってSIGKILLされた）。  pyfltr: allow-comment"""

    def refresh(**_kwargs: typing.Any) -> dict[str, typing.Any]:
        read.block()
        return {}

    monkeypatch.setattr(usage_routes.usage_refresh, "refresh_for_display", refresh)
    store = retained.for_app(app)
    store.sources = {"local-usage": store.sources["local-usage"]}
    await app.startup()


async def _start_catalog_read(app: quart.Quart, read: _SlowRead, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_routes.config_stage_models, "refresh_model_catalogs", read.block)
    store = retained.for_app(app)
    store.sources = {"catalog": store.sources["catalog"]}
    await app.startup()


async def _start_local_settings_read(app: quart.Quart, read: _SlowRead, monkeypatch: pytest.MonkeyPatch) -> None:
    """設定の照会も停止で打ち切る（2026-12-24、利用枠の確認の子を待ってSIGKILLされた）。  pyfltr: allow-comment"""

    def snapshot(_home: pathlib.Path) -> dict[str, typing.Any]:
        read.block()
        return {"settings": {}}

    monkeypatch.setattr(settings_routes.config_screen, "settings_snapshot", snapshot)
    store = retained.for_app(app)
    store.sources = {"local-settings": store.sources["local-settings"]}
    await app.startup()


_STARTS = {
    "start_remote": _start_settings_read,
    "refresh_remote_usage": _start_usage_read,
    "refresh_local_usage": _start_local_usage_read,
    "refresh_catalogs": _start_catalog_read,
    "read_local_settings": _start_local_settings_read,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("route", list(_STARTS))
async def test_shutdown_waits_for_remote_reads_started_apart_from_requests(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """待たないと、取得のスレッドが停止の後もsshを起動し、次の試験の時間帯へ持ち越す。  pyfltr: allow-comment"""
    monkeypatch.setattr(config_access, "remote_hosts", lambda: (_HOST,))
    read = _SlowRead(asyncio.get_running_loop())
    app = _app(tmp_path)
    try:
        await _STARTS[route](app, read, monkeypatch)
        await read.started.wait()
    finally:
        await app.shutdown()
    assert read.finished.is_set(), "停止処理が遠隔取得を打ち切らずに戻った"
    with pytest.raises(remote_reads.Stopped):
        await remote_reads.run(app, read.block)


@pytest.mark.asyncio
async def test_shutdown_gives_up_unfinished_remote_reads_at_the_limit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = 0.5
    monkeypatch.setattr(remote_reads, "STOP_SECONDS", limit)
    monkeypatch.setattr(config_access, "remote_hosts", lambda: (_HOST,))
    read = _SlowRead(asyncio.get_running_loop(), child=False)
    app = _app(tmp_path)
    try:
        await _start_settings_read(app, read, monkeypatch)
        await read.started.wait()
        started = time.monotonic()
        await app.shutdown()
        elapsed = time.monotonic() - started
        assert elapsed >= limit
        assert not read.finished.is_set()
    finally:
        read.release.set()


def test_process_ends_while_a_settings_read_is_still_running(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`asyncio.run`は既定executorのスレッドを待つため、照会をそこへ置くと停止の上限を超える。  pyfltr: allow-comment"""
    monkeypatch.setattr(remote_reads, "STOP_SECONDS", 0.1)
    reads: list[_SlowRead] = []

    async def serve() -> None:
        read = _SlowRead(asyncio.get_running_loop(), child=False)
        reads.append(read)
        app = _app(tmp_path)
        try:
            await _start_local_settings_read(app, read, monkeypatch)
            await read.started.wait()
        finally:
            await app.shutdown()

    try:
        asyncio.run(serve())
        assert not reads[0].finished.is_set(), "終了処理が照会の終わりを待った"
    finally:
        reads[0].release.set()


def test_app_server_wait_is_cut_short_by_the_cancel_signal() -> None:
    """atk serveの停止の合図で、応答しないApp Serverを待たずに打ち切る（2026-12-15のSIGKILL）。  pyfltr: allow-comment"""
    cancelled = threading.Event()
    cancelled.set()
    command = (sys.executable, "-c", "import time; time.sleep(60)")
    started = time.monotonic()
    with codex_models.process_tree.cancel_scope(cancelled), pytest.raises(codex_models.process_tree.ProcessCancelled):
        asyncio.run(codex_models.with_app_server(lambda request: request("probe", {}), command=command))
    assert time.monotonic() - started < remote_reads.STOP_SECONDS, "atk serveの停止処理が子の回収を待つ上限より前に戻る"
