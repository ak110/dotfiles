import asyncio

import playwright.async_api
import pytest
import quart

from agent_toolkit._atk.serve import assets
from agent_toolkit._atk.serve.browser_read_turns_test import _FILENAME, _app
from agent_toolkit._testing.serve_browser_harness_support import _write_session_records
from agent_toolkit._testing.serve_browser_support import (
    _browser_fixture,  # noqa: F401
    _serve,
    _wait_async_condition,
    browser_timing_records,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect

_KEPT = """async paths => {
    const cache = await caches.open("atk-kept:/");
    const kept = new Set((await cache.keys()).map(request => new URL(request.url).pathname));
    return paths.every(path => kept.has(path));
}"""
_CONTENTS = {
    "": ("#entry-list [data-key]", "/api/entries"),
    "plans": ("#files [data-key]", "/api/plans/files"),
    "process-loop": ("#process-loop-report-state", "/api/process-loop/reports"),
    "agents": ("#agents-hosts .empty-state", "/api/agents/list"),
    "sessions": ("#sessions [data-key]", "/api/sessions/list"),
    "usage": ("#usage-content .empty-state", "/api/usage"),
}
_UNLOADED = "() => window.beforeReload === undefined"


class _Answers:
    def __init__(self, app: quart.Quart) -> None:
        self.arriving = asyncio.Event()
        self.arriving.set()

        @app.before_request
        async def hold() -> None:
            await self.arriving.wait()


async def _reload(page: playwright.async_api.Page) -> None:
    await page.evaluate("window.beforeReload = true; setTimeout(() => location.reload())")
    await page.wait_for_function(_UNLOADED)


@pytest.mark.cpu_limit(3.0, reason="設定以外の6つの画面を、応答を止めて読み直し、前回の内容と記録を確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_every_screen_shows_its_last_content_before_any_answer(browser, tmp_path, monkeypatch):
    _write_session_records(tmp_path)
    app = _app(tmp_path, monkeypatch)
    (tmp_path / "plans" / "plan.md").write_text("# 計画\n", encoding="utf-8")
    answers = _Answers(app)
    async with _serve(app, browser) as (_, page, port):
        try:
            for screen, (content, path) in _CONTENTS.items():
                await page.goto(f"http://127.0.0.1:{port}/{screen}")
                await _expect(page.locator(content).first).to_be_visible()
                await _wait_async_condition(page, _KEPT, ["/api/shell", path])
                answers.arriving.clear()
                await _reload(page)
                await _expect(page.locator(content).first).to_be_visible()
                if not screen:
                    entry = _entry_path(tmp_path, _FILENAME)
                    entry.write_text(
                        entry.read_text(encoding="utf-8").replace("表示する項目", "間に変わった項目"), encoding="utf-8"
                    )
                    await _expect(page.get_by_text("表示する項目")).to_be_visible()
                answers.arriving.set()
                if not screen:
                    await _expect(page.get_by_text("間に変わった項目")).to_be_visible()
        finally:
            answers.arriving.set()
        await page.goto("about:blank")
        log = tmp_path / "state" / "serve" / "timings.jsonl"
        async with asyncio.timeout(10):
            while not (opened := [item for item in browser_timing_records(log) if item["operation"] == "open-kept"]):
                await asyncio.sleep(0.05)
        assert opened[0]["narrow"] is False and opened[0]["total_ms"] > 0


@pytest.mark.asyncio(loop_scope="session")
async def test_new_assets_arrive_behind_the_last_content(browser, tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    answers = _Answers(app)
    async with _serve(app, browser) as (_, page, port):
        try:
            await page.goto(f"http://127.0.0.1:{port}/")
            await _expect(page.get_by_text("表示する項目")).to_be_visible()
            await _wait_async_condition(page, _KEPT, ["/api/shell", "/api/entries"])
            monkeypatch.setattr(assets, "ASSET_VERSION", "newer")
            monkeypatch.setitem(assets.SCRIPTS, "shell.js", assets.SCRIPTS["shell.js"] + "\nwindow.newerAssets = true;\n")
            answers.arriving.clear()
            await _reload(page)
            await _expect(page.get_by_text("表示する項目")).to_be_visible()
            assert await page.evaluate("window.newerAssets === undefined")
            await page.get_by_role("button", name="新規追加").click()
            dialog = page.get_by_role("dialog", name="新規追加")
            await dialog.locator("#create-content").fill("書きかけの本文")
            answers.arriving.set()
            await _wait_async_condition(
                page,
                """async () => (await (await (await caches.open("atk-kept:/")).match("/api/shell")).json())
                    .bootstrap.assets === "newer" """,
            )
            await page.evaluate("fetch('/api/branches').then(response => response.text())")
            assert await page.evaluate("window.newerAssets === undefined")
            answers.arriving.clear()
            await dialog.locator("#create-content").fill("")
            await page.evaluate("setTimeout(() => document.dispatchEvent(new Event('visibilitychange')))")
            await page.wait_for_function("() => window.newerAssets === true")
            await _expect(page.get_by_text("表示する項目")).to_be_visible()
        finally:
            answers.arriving.set()
        await _expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
        await page.evaluate("window.settled = true")
        await page.evaluate("fetch('/api/branches').then(response => response.text())")
        assert await page.evaluate("window.settled === true")
