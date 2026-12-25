import asyncio
import re
import time

import playwright.async_api
import pytest

from agent_toolkit._atk import glatasks
from agent_toolkit._testing.serve_browser_harness_support import _screen_harness_fixture, _ScreenHarness  # noqa: F401
from agent_toolkit._testing.serve_browser_support import _browser_fixture, browser_timing_records  # noqa: F401

pytestmark = [pytest.mark.browser]


@pytest.mark.cpu_limit(1.5, reason="設定画面から外部の認可画面へ移り、戻った後の設定画面までを実ブラウザーで通す。")
@pytest.mark.asyncio(loop_scope="session")
async def test_connecting_glatasks_goes_to_the_other_site_and_comes_back(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    expect = playwright.async_api.expect
    page, base = screen_harness.page, screen_harness.base_url
    finished: list[str] = []
    monkeypatch.setattr(glatasks, "configured_settings", lambda: ("http://tasks.test", "リスト"))
    monkeypatch.setattr(
        glatasks,
        "auth_status",
        lambda _url: {
            "connected": bool(finished),
            "url_matches": bool(finished),
            "auth_url": "http://tasks.test" if finished else None,
            "has_refresh_token": False,
        },
    )
    monkeypatch.setattr(
        glatasks,
        "start_oauth",
        lambda _url, redirect: (
            f"http://tasks.test/authorize?back={redirect}",
            {"state": "st-1", "created_at": time.time()},
        ),
    )
    monkeypatch.setattr(glatasks, "finish_oauth", lambda _pending, code: finished.append(code))

    async def authorize(route: playwright.async_api.Route) -> None:
        back = route.request.url.split("back=", 1)[1]
        await route.fulfill(content_type="text/html; charset=utf-8", body=f'<a href="{back}?state=st-1&code=ok">許可</a>')

    await page.route("http://tasks.test/**", authorize)
    await page.goto(f"{base}/settings")
    await page.locator("#settings-search").fill("GLATasks OAuth")
    card = page.locator("#settings-glatasks-oauth")
    await card.locator(":scope > summary").click()
    await card.get_by_role("button", name="GLATasksと連携").click()
    await page.get_by_role("link", name="許可").click()
    await expect(page).to_have_url(re.compile(rf"^{re.escape(base)}/settings$"))
    assert finished == ["ok"]
    await expect(card).to_contain_text("連携済み（http://tasks.test）")


@pytest.mark.parametrize("count", [pytest.param(1, id="未送信"), pytest.param(50, id="離れる直前に送信開始")])
@pytest.mark.asyncio(loop_scope="session")
async def test_timings_left_on_the_page_reach_the_server_when_leaving(screen_harness: _ScreenHarness, count: int) -> None:
    page = screen_harness.page
    # 離れる画面の要求をChromiumが捨てるのは負荷がある時だけなので、毎回捨てさせる。 pyfltr: allow-comment(外部制約)
    await page.add_init_script(
        """Object.defineProperty(navigator, "sendBeacon", {value: () => true});
        const originalFetch = window.fetch;
        window.fetch = (url, ...rest) =>
          String(url).endsWith("/api/timings") ? new Promise(() => {}) : originalFetch(url, ...rest);"""
    )
    log = screen_harness.root.parent / "state" / "serve" / "timings.jsonl"
    await page.goto(f"{screen_harness.base_url}/plans")
    await page.wait_for_function("() => document.querySelector('#connection-status')?.dataset.connected === 'true'")
    operation = "leaving-page"
    await page.evaluate(
        """async ([operation, count]) => {
          const {recordTiming} = await import("/static/common.js");
          recordTiming({operation, kind: "operation"});
          for (let index = 1; index < count; index++) recordTiming({operation: "filler", kind: "operation"});
        }""",
        [operation, count],
    )
    await page.goto("about:blank")
    async with asyncio.timeout(15):
        while operation not in {record["operation"] for record in browser_timing_records(log)}:
            await asyncio.sleep(0.05)
