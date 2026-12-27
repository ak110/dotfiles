import asyncio
import contextlib
from collections.abc import AsyncGenerator

import playwright.async_api
import pytest
import quart

from agent_toolkit._atk.serve.browser_read_turns_test import _FILENAME, _app
from agent_toolkit._testing.screen_order import SLOW_READS
from agent_toolkit._testing.serve_browser_support import (
    _browser_fixture,  # noqa: F401
    _observe_screen_requests,
    _serve,
    _wait_wi_initial_load,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect

_SHOW = """state => {
    Object.defineProperty(document, "visibilityState", {configurable: true, get: () => state});
    Object.defineProperty(document, "hidden", {configurable: true, get: () => state === "hidden"});
    document.dispatchEvent(new Event("visibilitychange", {bubbles: true}));
}"""


class _SilenceableRelay:
    def __init__(self, port: int) -> None:
        self._port = port
        self._open: dict[int, asyncio.Event] = {}

    def silence_open_connections(self) -> None:
        for alive in self._open.values():
            alive.clear()

    def silence(self, upstream_port: int) -> None:
        self._open[upstream_port].clear()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_reader, upstream_writer = await asyncio.open_connection("127.0.0.1", self._port)
        alive = asyncio.Event()
        alive.set()
        self._open[upstream_writer.get_extra_info("sockname")[1]] = alive

        async def copy(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
            while data := await source.read(65536):
                await alive.wait()
                target.write(data)
                await target.drain()

        copies = [asyncio.create_task(copy(reader, upstream_writer)), asyncio.create_task(copy(upstream_reader, writer))]
        try:
            await asyncio.wait(copies, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in copies:
                task.cancel()
            await asyncio.gather(*copies, return_exceptions=True)
            for side in (writer, upstream_writer):
                side.close()


@contextlib.asynccontextmanager
async def _relayed(port: int) -> AsyncGenerator[tuple[_SilenceableRelay, str]]:
    relay = _SilenceableRelay(port)
    server = await asyncio.start_server(relay.handle, "127.0.0.1", 0)
    try:
        yield relay, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
    finally:
        server.close()


class _HeldList:
    def __init__(self, app: quart.Quart, *, body_started: bool) -> None:
        self.holding = False
        self.received = 0
        self.connection = 0
        self.held = asyncio.Event()
        self.release = asyncio.Event()

        async def partial_body() -> AsyncGenerator[bytes]:
            yield b"{"
            self.held.set()
            await self.release.wait()

        @app.before_request
        async def hold() -> quart.Response | None:
            # 同じ画面は、回答待ちの一覧も同じパスで別に読む。1つの読み取りの送り直しだけを数える。 pyfltr: allow-comment(判断の理由)
            if not self.holding or quart.request.path != "/api/entries" or quart.request.args.get("view") != "normal":
                return None
            self.received += 1
            client = quart.request.scope["client"]
            assert client is not None
            self.connection = client[1] or 0
            if body_started:
                return quart.Response(partial_body(), content_type="application/json")
            self.held.set()
            await self.release.wait()
            return None


@pytest.mark.parametrize("others_alive", [False, True])
@pytest.mark.parametrize("body_started", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_returning_to_the_page_reads_again_without_waiting_for_silent_connections(
    browser, tmp_path, monkeypatch, body_started, others_alive
):
    app = _app(tmp_path, monkeypatch)
    listing = _HeldList(app, body_started=body_started)
    async with _serve(app, browser) as (_, page, port), _relayed(port) as (relay, url):
        try:
            await page.goto(url)
            await _expect(page.get_by_text("表示する項目")).to_be_visible()
            await page.evaluate(
                """() => {
                    globalThis.workerMessages = [];
                    const worker = navigator.serviceWorker.controller;
                    const post = worker.postMessage.bind(worker);
                    worker.postMessage = message => { workerMessages.push(message.type); post(message); };
                }"""
            )
            listing.holding = True
            await page.evaluate(_SHOW, "visible")
            await listing.held.wait()
            await page.evaluate(_SHOW, "hidden")
            if others_alive:
                relay.silence(listing.connection)
            else:
                relay.silence_open_connections()
            listing.holding = False
            entry = _entry_path(tmp_path, _FILENAME)
            entry.write_text(
                entry.read_text(encoding="utf-8").replace("表示する項目", "離れている間に変わった項目"), encoding="utf-8"
            )
            await page.evaluate(_SHOW, "visible")
            await _expect(page.get_by_text("離れている間に変わった項目")).to_be_visible(timeout=20_000)
            if not others_alive:
                assert "pytilpack-transport-release-reads" in await page.evaluate("workerMessages")
        finally:
            listing.release.set()
            await page.close()


@pytest.mark.without_screen_order(
    SLOW_READS, "接続が応答する時の動きを確かめる。応答を遅らせると、接続の確認が3秒を超え、応答しない接続として全部を送り直す"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_repeated_brief_absences_restart_a_slow_read_only_once(browser, tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    listing = _HeldList(app, body_started=False)
    async with _serve(app, browser) as (_, page, port):
        try:
            await _observe_screen_requests(page)
            await page.goto(f"http://127.0.0.1:{port}/")
            await _expect(page.get_by_text("表示する項目")).to_be_visible()
            await _wait_wi_initial_load(page)
            listing.holding = True
            await page.evaluate(_SHOW, "visible")
            await listing.held.wait()
            listing.held.clear()
            await page.evaluate(_SHOW, "hidden")
            await page.evaluate(_SHOW, "visible")
            await listing.held.wait()
            await page.evaluate(_SHOW, "hidden")
            await page.evaluate(_SHOW, "visible")
            await page.evaluate('async () => (await import("/static/connection_recovery.js")).connectionsReady()')
            assert listing.received == 2
        finally:
            listing.release.set()
