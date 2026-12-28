from __future__ import annotations

import asyncio
import threading
import time
import typing

import pytest
import quart

from agent_toolkit._atk import config_screen, usage_refresh
from agent_toolkit._atk.serve import retained
from agent_toolkit._testing.screen_order import SLOW_READS
from agent_toolkit._testing.serve_browser_harness_support import _isolate_screen_server
from agent_toolkit._testing.serve_browser_support import (
    _browser_app,
    _browser_fixture,  # noqa: F401
    _serve,
)

pytestmark = [pytest.mark.browser]


@pytest.mark.parametrize(("screen", "selector"), [("settings", "[data-setting]"), ("agents", '[data-agent-id="fake"]')])
@pytest.mark.parametrize("preloaded", [True, False])
@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.asyncio(loop_scope="session")
async def test_initial_read_uses_preloaded_or_inflight_local_sample(
    browser, tmp_path, monkeypatch, screen, selector, preloaded, direct
):
    _isolate_screen_server(tmp_path, monkeypatch)
    monkeypatch.setattr(usage_refresh, "refresh", lambda **kwargs: usage_refresh.RefreshResult([]))
    original = config_screen.settings_snapshot
    times: list[float] = []
    started = threading.Event()
    resume = threading.Event()
    obtained = threading.Event()

    def hold() -> None:
        times.append(time.monotonic())
        started.set()
        if len(times) == 1:
            if not preloaded:
                assert resume.wait(15)
        else:
            assert resume.wait(15)

    def read(*args, **kwargs):
        if screen == "settings":
            hold()
        result = original(*args, **kwargs)
        if screen == "settings":
            obtained.set()
        return result

    def listing():
        if screen == "agents":
            hold()
            obtained.set()
        return [{"id": "fake", "status": "稼働中", "engine": "claude", "children": []}]

    monkeypatch.setattr(config_screen, "settings_snapshot", read)
    plans = tmp_path / "plans"
    plans.mkdir()
    app = _browser_app(tmp_path, plans, agent_listing=listing)
    async with _serve(app, browser) as (_, page, port):
        try:
            await asyncio.to_thread(started.wait)
            if preloaded:
                await asyncio.to_thread(obtained.wait)
            await page.goto(f"http://127.0.0.1:{port}/" + (screen if direct else ""))
            if not direct:
                await page.locator(f'.app-nav a[href$="/{screen}"]:visible').click()
            if not preloaded:
                assert len(times) == 1
                resume.set()
            await page.locator(selector).first.wait_for(state="attached", timeout=6000)
        finally:
            resume.set()


@pytest.mark.parametrize(
    ("screen", "wanted"),
    [
        pytest.param(
            "agents",
            None,
            marks=pytest.mark.without_screen_order(
                SLOW_READS, "読み取りの時間切れを0.5秒に縮めて試す。応答を0.5秒遅らせると、どの読み取りも時間切れになる"
            ),
        ),
        ("usage", "budget"),
        ("process-loop", "loop-status"),
        ("settings", "local-settings"),
    ],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_only_the_shown_screen_reads_beside_the_first_agents_listing(browser, tmp_path, monkeypatch, screen, wanted):
    _isolate_screen_server(tmp_path, monkeypatch)
    monkeypatch.setattr(usage_refresh, "refresh", lambda **kwargs: usage_refresh.RefreshResult([]))
    monkeypatch.setattr(retained, "_FOREMOST_LIMIT_SECONDS", 600.0)
    plans = tmp_path / "plans"
    plans.mkdir()
    app = _browser_app(tmp_path, plans, agent_listing=list)
    store = retained.for_app(app)
    listed, held = asyncio.Event(), asyncio.Event()
    hold_hidden_screen = store.hold_hidden_screen

    async def hold() -> None:
        if store._hidden_screen():
            held.set()
        await hold_hidden_screen()

    monkeypatch.setattr(store, "hold_hidden_screen", hold)

    @app.before_request
    async def hidden_listing() -> None:
        # 隠れた画面は1つずつ読むため、この応答を待つ間は、ほかの隠れた画面の読み取りが始まらない。
        # pyfltr: allow-comment(判断の理由)
        if quart.request.path == "/api/agents/list" and store._hidden_screen():
            held.set()

    started: dict[str, asyncio.Event] = {}

    def recorded(kind: str, read: retained.Reader) -> retained.Reader:
        begun = started[kind] = asyncio.Event()

        async def run(host: str) -> typing.Any:
            begun.set()
            if kind == "local-agents":
                await listed.wait()
            return await read(host)

        return run

    for kind, (read, interval, hosts) in list(store.sources.items()):
        store.sources[kind] = recorded(kind, read), interval, hosts
    async with _serve(app, browser) as (_, page, port):
        try:
            if screen == "agents":
                # 一覧を待つ見えている画面の読み取りが時間切れになるまで、隠れた画面は読み始めない。
                # pyfltr: allow-comment(判断の理由)
                await page.add_init_script(
                    "(() => { const timeout = AbortSignal.timeout;"
                    " AbortSignal.timeout = ms => timeout.call(AbortSignal, Math.min(ms, 500)); })();"
                )
            await page.goto(f"http://127.0.0.1:{port}/{screen}")
            await held.wait()
            if wanted:
                await started[wanted].wait()
            heavy = {kind for kind in ("budget", "loop-repositories") if started[kind].is_set()}
            assert heavy <= {"usage": {"budget"}, "process-loop": {"loop-repositories"}}.get(screen, set())
            assert not listed.is_set()
        finally:
            listed.set()
        await asyncio.gather(*(started[kind].wait() for kind in ("budget", "loop-status")))
