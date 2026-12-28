import asyncio
import functools
import re

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _AnsweredClock,
    _at_viewport,
    _browser_fixture,
    _BrowserHarness,
    _hold_route,
    _pause_clock,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import (
    _entry_path,
    _open_detail_more_if_needed,
)

pytestmark = [
    pytest.mark.browser,
]


async def _hold_push_check(route: playwright.async_api.Route, *, release: asyncio.Event) -> None:
    if route.request.method == "POST":
        await release.wait()
        await route.fulfill(json={"subscribed": True})
    else:
        await route.continue_()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_initial_sync_shows_work_item_loading(browser_harness: _BrowserHarness) -> None:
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


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_external_work_item_refresh_keeps_existing_list(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    kept = await page.locator(".entry-row", has_text="awi.md").first.evaluate_handle(
        """row => {
          const walker = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
          const texts = [];
          while (walker.nextNode()) texts.push(walker.currentNode);
          return texts;
        }"""
    )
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
    # 作り直すと、押している途中のクリックと選択中の文字が失われる。 pyfltr: allow-comment(外部制約)
    assert await kept.evaluate("texts => texts.length > 3 && texts.every(text => text.isConnected)")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_switching_between_normal_and_waiting_does_not_wait_for_the_server(browser_harness: _BrowserHarness) -> None:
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


@routed_responses
@pytest.mark.cpu_limit(1.0, reason="同期か状態の変更の後に、2つの一覧を描画し直して往復する")
@pytest.mark.parametrize("operation", ["sync", "hold"])
@pytest.mark.asyncio(loop_scope="session")
async def test_switching_does_not_wait_after_an_operation(browser_harness: _BrowserHarness, operation: str) -> None:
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
            await _open_detail_more_if_needed(page, "#hold-button")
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


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_switching_does_not_wait_after_checking_the_push_subscription(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    await page.add_init_script(
        """PushManager.prototype.getSubscription = async () => ({endpoint: "https://fcm.googleapis.com/fcm/send/fixture"});"""
    )
    release_check = asyncio.Event()
    await page.route("**/api/web-push", functools.partial(_hold_push_check, release=release_check))
    async with page.expect_request_finished(lambda request: "/api/entries?view=waiting" in request.url):
        await page.goto(browser_harness.base_url + "/")
    normal = page.locator('.entry-select[data-key="awi.md"]')
    waiting = page.locator('.entry-select[data-key="question.md"]')
    await expect(normal).to_be_visible()
    release_check.set()
    await expect(page.get_by_role("button", name="Web Pushを解除")).to_be_visible()
    started, release = asyncio.Event(), asyncio.Event()
    await page.route("**/api/entries?*", functools.partial(_hold_route, started=started, release=release))
    try:
        await page.get_by_role("radio", name="判断待ち", exact=True).check()
        await expect(normal).to_have_count(0)
        await expect(waiting).to_be_visible()
        await started.wait()
    finally:
        release.set()


@routed_responses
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


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_unknown_counts_are_not_shown_before_the_first_list(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    started, release = asyncio.Event(), asyncio.Event()

    async def fail_after_release(route: playwright.async_api.Route) -> None:
        started.set()
        await release.wait()
        await route.fulfill(status=500, json={"error": "一覧を読めません。"})

    # 自動のやり直しの間は欄が隠れる。時計を止めて、次のやり直しを始めさせない。 pyfltr: allow-comment(判断の理由)
    await _pause_clock(page)
    clock = _AnsweredClock(page)
    await page.route("**/api/entries?*", fail_after_release)
    status = page.locator("#pagination-status")
    try:
        await page.goto(browser_harness.base_url + "/")
        await started.wait()
        await expect(page.locator("#loading-indicator")).to_be_visible()
        await expect(status).to_have_text("")
        await expect(page.get_by_text("0件")).to_have_count(0)
    finally:
        release.set()
    while await page.locator("#entry-list").get_attribute("aria-busy") != "false":
        await clock.run_for(100)
    await expect(page.locator("#pagination")).to_be_visible()
    await expect(status).to_have_text("")
    await expect(page.get_by_text("0件")).to_have_count(0)
    failed = await _pagination_boxes(page)
    await page.unroute("**/api/entries?*")
    await page.clock.resume()
    await page.reload()
    await expect(status).to_have_text(re.compile(r"^ページ 1 / 1（全[1-9][0-9]*件）$"))
    loaded = await _pagination_boxes(page)
    # 上に出る失敗の帯の分だけ、縦の位置は変わる。 pyfltr: allow-comment(判断の理由)
    assert failed == loaded


_PAGINATION_BOXES = """() => {
  const names = ['pagination', 'previous-page-button', 'next-page-button'];
  const boxes = names.map(id => document.getElementById(id).getBoundingClientRect());
  return boxes.map(box => [box.x, box.y - boxes[0].y, box.width, box.height]);
}"""


async def _pagination_boxes(page: playwright.async_api.Page) -> list[list[list[float]]]:
    result = []
    for width, height in ((1280, 800), (320, 640)):
        async with _at_viewport(page, width, height):
            boxes = await page.evaluate(_PAGINATION_BOXES)
            assert boxes[1][1] == boxes[2][1], "前後のボタンは同じ行に並ぶ"
            result.append(boxes)
    return result
