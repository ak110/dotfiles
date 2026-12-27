import asyncio

import playwright.async_api
import pytest
import quart

from agent_toolkit._atk import usage_refresh
from agent_toolkit._testing.serve_browser_harness_support import _isolate_screen_server
from agent_toolkit._testing.serve_browser_support import (
    _browser_app,
    _browser_fixture,  # noqa: F401
    _serve,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect

_FILENAME = "20261001-100000-001.md"


def _app(tmp_path, monkeypatch) -> quart.Quart:
    _isolate_screen_server(tmp_path, monkeypatch)
    monkeypatch.setattr(usage_refresh, "refresh", lambda **kwargs: [])
    _entry_path(tmp_path, _FILENAME).write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n# 表示する項目\n", encoding="utf-8"
    )
    plans = tmp_path / "plans"
    plans.mkdir()
    return _browser_app(tmp_path, plans, agent_listing=list)


@pytest.mark.asyncio(loop_scope="session")
async def test_shown_screen_loads_while_every_hidden_screen_waits_for_slow_answers(browser, tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    release = asyncio.Event()
    # 開いた直後の画面は、同じ読み取りを2回送ることがあるため、種類で数える。 pyfltr: allow-comment(外部制約)
    held: list[str] = []

    @app.before_request
    async def hold() -> None:
        if quart.request.headers.get("X-Atk-Hidden-Screen") == "1":
            held.append(quart.request.path)
            await release.wait()

    async with _serve(app, browser) as (_, page, port):
        try:
            await page.goto(f"http://127.0.0.1:{port}/")
            await _expect(page.get_by_text("表示する項目")).to_be_visible()
            assert len(set(held)) == 1
            await page.locator('.app-nav a[href$="/settings"]:visible').click()
            await _expect(page.locator("[data-setting]").first).to_be_visible()
            await page.evaluate(
                """async name => {
                    const link = (await import("/static/wi_reference.js")).wiLink(name);
                    document.querySelector("#screen-settings main").append(link);
                    link.click();
                }""",
                _FILENAME,
            )
            await _expect(page.locator(".wi-reference-layer").get_by_text("表示する項目")).to_be_visible()
            assert len(set(held)) == 1
        finally:
            release.set()


@pytest.mark.parametrize(("switched", "opening"), [(True, False), (False, False), (True, True)])
@pytest.mark.asyncio(loop_scope="session")
async def test_pressed_item_opens_while_other_reads_are_slow(
    browser, tmp_path, monkeypatch, switched: bool, opening: bool
) -> None:
    app = _app(tmp_path, monkeypatch)
    release = asyncio.Event()
    held: list[str] = []

    @app.before_request
    async def hold() -> None:
        if "slow" in quart.request.args:
            held.append(quart.request.args["slow"])
            await release.wait()

    async with _serve(app, browser) as (_, page, port):
        try:
            await page.goto(f"http://127.0.0.1:{port}/")
            await _expect(page.get_by_text("表示する項目")).to_be_visible()
            if switched:
                await page.locator('.app-nav a[href$="/process-loop"]:visible').click()
                await _expect(page.locator("body")).to_have_attribute("data-screen", "process-loop")
            await page.evaluate(
                """async ([shown, opening]) => {
                    const {recoverRead} = await import("/static/common.js");
                    if (opening) {
                        void recoverRead(shown, "/api/runtime-identity?slow=opening", {urgent: true}).catch(() => {});
                    }
                    for (const [screen, count] of [["usage", 3], [shown, 6]]) {
                        for (let i = 0; i < count; i++) {
                            void recoverRead(screen, `/api/runtime-identity?slow=${screen}-${i}`).catch(() => {});
                        }
                    }
                }""",
                ["process-loop" if switched else "wi", opening],
            )
            while len(held) < 2:
                await asyncio.sleep(0.05)
            if switched:
                await page.locator('.app-nav a[href$="/"]:visible').click()
            await page.locator(".entry-select").first.click()
            await _expect(page.locator("#detail-dialog")).to_be_visible()
            assert len(held) == 2
        finally:
            release.set()


@pytest.mark.asyncio(loop_scope="session")
async def test_shown_screen_read_goes_before_hidden_reads_that_waited_longer(browser, tmp_path, monkeypatch) -> None:
    app = _app(tmp_path, monkeypatch)
    release = asyncio.Event()
    hidden_release = asyncio.Event()
    received: list[str] = []

    @app.before_request
    async def hold() -> None:
        if name := quart.request.args.get("slow"):
            received.append(name)
            await (hidden_release if name == "usage-0" else release).wait()

    async with _serve(app, browser) as (_, page, port):
        try:
            await page.goto(f"http://127.0.0.1:{port}/")
            await _expect(page.get_by_text("表示する項目")).to_be_visible()
            for count, names in enumerate((["usage-0"], ["wi-0"], ["usage-1", "usage-2", "wi-1"]), 1):
                await page.evaluate(
                    """async names => {
                        const {recoverRead} = await import("/static/common.js");
                        for (const name of names) {
                            void recoverRead(name.split("-")[0], `/api/runtime-identity?slow=${name}`).catch(() => {});
                        }
                    }""",
                    names,
                )
                while len(received) < min(count, 2):
                    await asyncio.sleep(0.05)
            hidden_release.set()
            while len(received) < 3:
                await asyncio.sleep(0.05)
            assert received[2] == "wi-1"
        finally:
            hidden_release.set()
            release.set()
