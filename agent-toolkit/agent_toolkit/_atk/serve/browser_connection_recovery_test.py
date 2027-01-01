import asyncio
import contextlib
from collections.abc import AsyncGenerator

import playwright.async_api
import pytest
import quart

from agent_toolkit._atk.serve.browser_read_turns_test import _FILENAME, _app
from agent_toolkit._testing.serve_browser_support import _serve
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
        self.unanswered_requests = 0

    def silence_open_connections(self) -> None:
        for alive in self._open.values():
            alive.clear()

    def revive(self) -> None:
        for alive in self._open.values():
            alive.set()

    def silence(self, upstream_port: int) -> None:
        self._open[upstream_port].clear()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_reader, upstream_writer = await asyncio.open_connection("127.0.0.1", self._port)
        alive = asyncio.Event()
        alive.set()
        self._open[upstream_writer.get_extra_info("sockname")[1]] = alive

        async def copy(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
            while data := await source.read(65536):
                self.unanswered_requests += source is reader and not alive.is_set()
                await alive.wait()
                target.write(data)
                await target.drain()
            # サーバーは使われない接続を5秒で閉じる。沈黙した接続では、その知らせも画面へ届かない。
            # pyfltr: allow-comment(外部制約)
            if source is upstream_reader:
                await alive.wait()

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
        relay.revive()
        server.close()


class _HeldList:
    def __init__(self, app: quart.Quart, *, body_started: bool, target_query: str | None = None) -> None:
        self.holding = False
        self.received = 0
        self.target_query = target_query
        self.queries: list[str] = []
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
            query = quart.request.query_string.decode("utf-8", errors="replace")
            self.queries.append(query)
            if self.target_query is not None and query != self.target_query:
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
                await page.evaluate("""() => Promise.all(Array.from({length: 2}, () =>
                    fetch("/api/runtime-identity", {cache: "no-store"}).then(response => response.arrayBuffer())))""")
                relay.silence_open_connections()
            listing.holding = False
            entry = _entry_path(tmp_path, _FILENAME)
            entry.write_text(
                entry.read_text(encoding="utf-8").replace("表示する項目", "離れている間に変わった項目"), encoding="utf-8"
            )
            relay.unanswered_requests = 0
            await page.evaluate(_SHOW, "visible")
            await _expect(page.get_by_text("離れている間に変わった項目")).to_be_visible(timeout=20_000)
            if not others_alive:
                assert relay.unanswered_requests, "前提の不足: 沈黙した接続で確認の要求を送っていない"
                assert "pytilpack-transport-release-reads" in await page.evaluate("workerMessages")
        finally:
            listing.release.set()
            await page.close()


@pytest.mark.parametrize("first_absence_ms", [0, 11_000])
@pytest.mark.asyncio(loop_scope="session")
async def test_repeated_absences_restart_a_slow_read_only_once(browser, tmp_path, monkeypatch, first_absence_ms):
    app = _app(tmp_path, monkeypatch)
    initial_queries: list[str] = []
    sse_connections: dict[str, int] = {}
    sse_tracking = False
    slow_identity = False
    hold_extra = False
    extra_held = asyncio.Event()
    extra_release = asyncio.Event()
    second_held = asyncio.Event()

    @app.before_request
    async def record_initial() -> None:
        if quart.request.path == "/api/entries" and not initial_queries:
            initial_queries.append(quart.request.query_string.decode("utf-8", errors="replace"))
        elif sse_tracking and quart.request.path == "/api/updates":
            sse_connections[quart.request.path] = sse_connections.get(quart.request.path, 0) + 1
        elif slow_identity and quart.request.path == "/api/runtime-identity":
            await asyncio.sleep(0.5)
        elif hold_extra and quart.request.path == "/api/entries" and (page := quart.request.args.get("page")) in {"2", "3"}:
            (extra_held if page == "2" else second_held).set()
            await extra_release.wait()

    listing = _HeldList(app, body_started=False)
    async with _serve(app, browser) as (context, page, port):
        other_page = None
        try:
            url = f"http://127.0.0.1:{port}/"
            await page.goto(url)
            await _expect(page.get_by_text("表示する項目")).to_be_visible()
            await _expect(page.locator('#connection-status[data-connected="true"]')).to_be_attached(timeout=15_000)
            assert initial_queries
            listing.target_query = initial_queries[0]
            sse_tracking = True
            await page.evaluate(
                """() => {
                    globalThis.connectionsLost = 0;
                    globalThis.workerMessages = [];
                    document.addEventListener("atk-connections-lost", () => { globalThis.connectionsLost += 1; });
                    const worker = navigator.serviceWorker?.controller;
                    if (worker) {
                        const post = worker.postMessage.bind(worker);
                        worker.postMessage = (message, transfer) => {
                            globalThis.workerMessages.push(message.type);
                            post(message, transfer);
                        };
                    }
                }"""
            )
            other_page = await context.new_page()
            await other_page.goto(url)
            await _expect(other_page.get_by_text("表示する項目")).to_be_visible()
            hold_extra = True
            await other_page.evaluate(
                """() => {
                    globalThis.otherReadPromise = fetch("/api/entries?view=waiting&page=2", {cache: "no-store"}).then(r => r.status);
                }"""
            )
            await extra_held.wait()
            slow_identity = True
            listing.holding = True
            await page.evaluate(_SHOW, "visible")
            await listing.held.wait()
            listing.held.clear()
            # 1つの画面は、`READS_AT_ONCE`の本数まで遅い読み取りを同時に送る。 pyfltr: allow-comment(連動先)
            await page.evaluate(
                """async () => {
                    const {sendWhenConnected} = await import("/static/connection_recovery.js");
                    void sendWhenConnected((signal, headers) => fetch(
                        "/api/entries?view=waiting&page=3", {cache: "no-store", headers, signal},
                    ));
                }"""
            )
            await second_held.wait()
            await page.evaluate(_SHOW, "hidden")
            await page.evaluate("ms => { const now = Date.now; Date.now = () => now() + ms; }", first_absence_ms)
            await page.evaluate(_SHOW, "visible")
            await listing.held.wait()
            await page.evaluate(_SHOW, "hidden")
            await page.evaluate(_SHOW, "visible")
            await page.evaluate('async () => (await import("/static/connection_recovery.js")).connectionsReady()')
            slow_identity = False
            # 送り直しすぎた一覧の要求と同じ、暗号化した経路で1往復する。 pyfltr: allow-comment(判断の理由)
            await page.evaluate('async () => (await fetch("/api/entries?view=waiting&page=9", {cache: "no-store"})).text()')
            connections_lost = await page.evaluate("globalThis.connectionsLost")
            worker_messages = await page.evaluate("globalThis.workerMessages")
            sse_reconnects = dict(sse_connections)
            assert listing.received == 2, (
                f"received={listing.received} target_query={listing.target_query!r} "
                f"queries={listing.queries!r} connections_lost={connections_lost} sse_reconnects={sse_reconnects!r}"
            )
            assert connections_lost == 0, (
                f"connections_lost={connections_lost} sse_reconnects={sse_reconnects!r} messages={worker_messages!r}"
            )
            assert not sse_reconnects, f"sse_reconnects={sse_reconnects!r} messages={worker_messages!r}"
            assert "pytilpack-transport-release-reads" not in worker_messages
            assert "pytilpack-transport-release-read" in worker_messages
            await _expect(page.get_by_text("更新情報を取得できません。")).to_be_hidden()
            extra_release.set()
            assert await other_page.evaluate("globalThis.otherReadPromise") == 200
        finally:
            extra_release.set()
            listing.release.set()
            if other_page is not None:
                await other_page.close()
