from __future__ import annotations

import asyncio
import threading
import time

import pytest

from agent_toolkit._atk import config_screen, usage_refresh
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
    monkeypatch.setattr(usage_refresh, "refresh", lambda **kwargs: [])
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

    def listing(all_sessions):
        if screen == "agents" and not all_sessions:
            hold()
            obtained.set()
        return [{"id": "fake", "status": "稼働中", "engine": "claude", "children": []}]

    monkeypatch.setattr(config_screen, "settings_snapshot", read)
    plans = tmp_path / "plans"
    plans.mkdir()
    app = _browser_app(tmp_path, plans, agent_listing=listing)
    async with _serve(app, browser) as (_, page, port):
        try:
            assert await asyncio.to_thread(started.wait, 4), "画面を開く前にサーバーが取得を始める"
            if preloaded:
                assert await asyncio.to_thread(obtained.wait, 6)
            await page.goto(f"http://127.0.0.1:{port}/" + (screen if direct else ""))
            if not direct:
                await page.locator(f'.app-nav a[href$="/{screen}"]:visible').click()
            if not preloaded:
                assert len(times) == 1
                resume.set()
            await page.locator(selector).first.wait_for(state="attached", timeout=6000)
        finally:
            resume.set()
