import asyncio
import functools

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _hold_route,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.asyncio(loop_scope="session")
async def test_initial_sync_shows_work_item_loading(browser_harness: _BrowserHarness) -> None:
    """初回表示はGit同期を待たず、一覧取得中だけナビゲーションへ表示する。"""
    page = browser_harness.page
    entries_started = asyncio.Event()
    release_entries = asyncio.Event()
    sync_calls: list[str] = []

    async def track_sync(route: playwright.async_api.Route) -> None:
        sync_calls.append(route.request.url)
        await route.continue_()

    await page.route("**/api/sync", track_sync)
    await page.route("**/api/entries?*", functools.partial(_hold_route, started=entries_started, release=release_entries))
    try:
        await page.goto(browser_harness.base_url + "/")
        await entries_started.wait()
        await playwright.async_api.expect(page.locator("#loading-indicator")).to_be_visible()
        await playwright.async_api.expect(page.locator("#loading-indicator .visually-hidden")).to_have_text("読み込み中")
        await playwright.async_api.expect(page.locator("#wi-effective-conditions")).to_be_hidden()
        await playwright.async_api.expect(page.locator("#entry-list")).to_have_attribute("aria-busy", "true")
        await playwright.async_api.expect(page.locator("#pagination")).to_be_hidden()
    finally:
        release_entries.set()
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    await playwright.async_api.expect(page.locator("#loading-indicator")).to_be_hidden()
    await playwright.async_api.expect(page.locator("#pagination")).to_be_visible()
    assert not sync_calls


@pytest.mark.asyncio(loop_scope="session")
async def test_external_work_item_refresh_keeps_existing_list(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()

    async def delay_background_entries(route: playwright.async_api.Route) -> None:
        if "status=active" in route.request.url:
            fetch_started.set()
            await release_fetch.wait()
        await route.continue_()

    await page.route("**/api/entries?*", delay_background_entries)
    (_entry_path(harness.root, "background.md")).write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n背景更新\n",
        encoding="utf-8",
    )
    harness.current_state.publish()
    try:
        await fetch_started.wait()
        await playwright.async_api.expect(page.locator('.entry-select[data-key="awi.md"]')).to_be_visible()
    finally:
        release_fetch.set()
    await page.locator('.entry-select[data-key="background.md"]').wait_for(state="visible")


@pytest.mark.asyncio(loop_scope="session")
async def test_switching_between_normal_and_waiting_does_not_wait_for_the_server(browser_harness: _BrowserHarness) -> None:
    """通常表示と判断待ちの両方を持っておき、切り替えた瞬間に表示してから裏で取り直す。  pyfltr: allow-comment"""
    page = browser_harness.page
    expect = playwright.async_api.expect
    async with page.expect_request_finished(lambda request: "/api/entries?view=waiting" in request.url):
        await page.goto(browser_harness.base_url + "/")
    normal = page.locator('.entry-select[data-key="awi.md"]')
    waiting = page.locator('.entry-select[data-key="question.md"]')
    await expect(normal).to_be_visible()
    started, release = asyncio.Event(), asyncio.Event()
    await page.route("**/api/entries?*", functools.partial(_hold_route, started=started, release=release))
    try:
        for _ in range(2):
            await page.get_by_role("radio", name="判断待ち", exact=True).check()
            await expect(normal).to_have_count(0)
            await expect(waiting).to_be_visible()
            await expect(page.locator("#loading-indicator")).to_be_hidden()
            await page.get_by_role("radio", name="通常表示", exact=True).check()
            await expect(normal).to_be_visible()
            await expect(page.locator("#wi-state-counts")).to_be_visible()
        await started.wait()
    finally:
        release.set()


@pytest.mark.cpu_limit(1.0, reason="同期か状態の変更の後に、2つの一覧を描画し直して往復する")
@pytest.mark.parametrize("operation", ["sync", "hold"])
@pytest.mark.asyncio(loop_scope="session")
async def test_switching_does_not_wait_after_an_operation(browser_harness: _BrowserHarness, operation: str) -> None:
    """同期や状態の変更の後も両方の一覧を持ち直し、切り替えを待たせない。  pyfltr: allow-comment"""
    page = browser_harness.page
    expect = playwright.async_api.expect

    def waiting_list(request: playwright.async_api.Request) -> bool:
        return "/api/entries?view=waiting" in request.url

    async with page.expect_request_finished(waiting_list):
        await page.goto(browser_harness.base_url + "/")
    normal = page.locator('.entry-select[data-key="awi.md"]')
    waiting = page.locator('.entry-select[data-key="question.md"]')
    await expect(normal).to_be_visible()
    async with page.expect_request_finished(waiting_list):
        if operation == "sync":
            await page.locator("#refresh-button").click()
        else:
            await normal.click()
            await page.locator("#hold-button").click()
    await expect(page.locator("#detail-dialog")).to_be_hidden()
    await expect(page.locator("#loading-indicator")).to_be_hidden()
    started, release = asyncio.Event(), asyncio.Event()
    await page.route("**/api/entries?*", functools.partial(_hold_route, started=started, release=release))
    try:
        await page.get_by_role("radio", name="判断待ち", exact=True).check()
        await expect(normal).to_have_count(0)
        await expect(waiting).to_be_visible()
        await page.get_by_role("radio", name="通常表示", exact=True).check()
        await expect(normal).to_be_visible()
        await expect(page.locator("#wi-state-counts")).to_be_visible()
        await started.wait()
    finally:
        release.set()


@pytest.mark.asyncio(loop_scope="session")
async def test_proxy_page_instead_of_the_list_is_not_shown_as_an_empty_list(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    pattern = "**/api/entries?*"
    await page.route(pattern, lambda route: route.fulfill(content_type="text/html", body="<!doctype html><title>login</title>"))
    await page.goto(browser_harness.base_url + "/")
    notice = page.locator("#update-status")
    await expect(notice).to_contain_text("WI一覧を取得できません。", timeout=15_000)
    await page.unroute(pattern)
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    await expect(notice).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_manual_sync_refreshes_work_items_without_page_reload(browser_harness: _BrowserHarness) -> None:
    """同期後の一覧取得で新着がページ再読込なしに現れる。"""
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    navigation_count = await page.evaluate("performance.getEntriesByType('navigation').length")
    (_entry_path(browser_harness.root, "new-item.md")).write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\nsource: browser\n---\n\n新着の本文\n",
        encoding="utf-8",
    )

    await page.locator("#refresh-button").click()

    await page.locator('.entry-select[data-key="new-item.md"]').wait_for(state="visible")
    assert await page.evaluate("performance.getEntriesByType('navigation').length") == navigation_count
