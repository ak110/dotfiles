import asyncio
import functools
import urllib.parse
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _BrowserHarness,
    _hold_route,
    _observe_screen_requests,
    _open_filters,
    _wait_connected,
    _wait_screen_requests_consumed,
    assert_screen_layout,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [
    pytest.mark.browser,
]

_expect = playwright.async_api.expect

_RETURN_TO_TAB = """() => {
    Object.defineProperty(document, "hidden", {value: true, configurable: true});
    window.dispatchEvent(new Event("focus"));
    delete document.hidden;
    for (const state of ["hidden", "visible"]) {
        Object.defineProperty(document, "visibilityState", {value: state, configurable: true});
        document.dispatchEvent(new Event("visibilitychange"));
    }
    window.dispatchEvent(new Event("focus"));
}"""


@asynccontextmanager
async def _held(page: playwright.async_api.Page, *patterns: str) -> AsyncGenerator[asyncio.Event]:
    started, release = asyncio.Event(), asyncio.Event()
    for pattern in patterns:
        await page.route(pattern, functools.partial(_hold_route, started=started, release=release))
    try:
        yield started
    finally:
        release.set()
        for pattern in patterns:
            await page.unroute(pattern)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_review_records_appear_before_slow_source_states(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    files = page.locator("#files .file")
    async with _held(
        page, "**/api/review-records/host-status", "**/api/review-records/root-info", "**/api/review-records/root-status"
    ) as started:
        await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
        await started.wait()
        await _expect(files).to_have_count(1)
        await _expect(page.locator("#preview h1")).to_have_text("初回")
        (screen_harness.root / "later.md").write_text("# 後から\n", encoding="utf-8")
        await page.evaluate(_RETURN_TO_TAB)
        await _expect(files).to_have_count(2)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_late_source_information_updates_the_displayed_records(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    listed = [{"host": "remote", "source_id": source, "path": "same.md", "ctime": "", "mtime": 0} for source in ("one", "two")]
    roots = {"remote": {source: {"portable_root": f"~/{source}"} for source in ("one", "two")}}
    release = asyncio.Event()

    async def root_info(route: playwright.async_api.Route) -> None:
        await release.wait()
        await route.fulfill(json=roots)

    await page.route("**/api/review-records/files", lambda route: route.fulfill(json=listed))
    await page.route("**/api/review-records/root-info", root_info)
    try:
        await page.goto(screen_harness.base_url + "/plans")
        await _expect(page.locator("#files .file")).to_have_count(2)
        await _expect(page.locator("#files .file-origin").first).to_be_hidden()
    finally:
        release.set()
    await _expect(page.locator("#files .file-origin")).to_have_text(["~/one", "~/two"])


@routed_responses
@pytest.mark.cpu_limit(3.0, reason="4通りの画面サイズで遅れて届く保存先の警告を同じサーバーとブラウザーで順に検証する。")
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("count", [2, 40])
async def test_late_source_warning_does_not_move_the_records(screen_harness: _ScreenHarness, count: int) -> None:
    page = screen_harness.page
    listed = [{"host": "remote", "path": f"record-{index:02}.md", "ctime": "", "mtime": 0} for index in range(count)]
    warned = {"remote": {"one": {"status": "warning", "message": "保存先を読めません。" * 30}}}
    release = asyncio.Event()

    async def root_status(route: playwright.async_api.Route) -> None:
        await release.wait()
        await route.fulfill(json=warned)

    await page.route("**/api/review-records/files", lambda route: route.fulfill(json=listed))
    await page.route("**/api/review-records/root-status", root_status)
    records = page.locator("#files .file")
    warning = page.locator("#root-warnings")
    for width, height in ((1280, 640), (320, 640), (844, 400), (320, 400)):
        release.clear()
        async with _at_viewport(page, width, height):
            try:
                await page.goto(screen_harness.base_url + "/plans")
                await _expect(records).to_have_count(count)
                await _expect(warning).to_be_hidden()
                before = await measured_box(records.first)
            finally:
                release.set()
            await _expect(warning).to_be_in_viewport(ratio=1)
            assert await measured_box(records.first) == before
            search, notice = await measured_box(page.locator("#screen-plans .ui-sidebar-bar")), await measured_box(warning)
            assert search is not None and notice is not None
            focused = page.locator("#files .file:focus")
            await records.first.focus()
            for key in ["Tab"] * min(count - 1, 12) + ["Shift+Tab"] * min(count - 1, 12):
                await page.keyboard.press(key)
                row = await measured_box(focused)
                assert row is not None
                assert search["y"] + search["height"] <= row["y"] + 1, (key, row)
                assert row["y"] + row["height"] <= notice["y"] + 1, (key, row)
            await assert_screen_layout(page)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("operation", ["clear", "sync", "create"])
async def test_work_items_appear_before_slow_candidates(browser_harness: _BrowserHarness, operation: str) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    await _wait_connected(page)
    rows = page.locator("#entry-list .entry-row")
    if operation == "clear":
        await _open_filters(page)
        await page.locator("#search-input").fill("一致しない条件")
        await _expect(rows).to_have_count(0)
    async with _held(page, "**/api/repos?*", "**/api/branches") as started:
        if operation == "create":
            await page.get_by_role("button", name="新規追加").click()
            dialog = page.get_by_role("dialog", name="新規追加")
            await dialog.locator("#create-content").fill("候補より先に出る項目")
            await dialog.get_by_role("button", name="追加").click()
            await _expect(rows.filter(has_text="候補より先に出る項目")).to_have_count(1)
            await _expect(page.locator("#operation-notice")).to_contain_text("追加しました")
        else:
            _entry_path(browser_harness.root, "later.md").write_text(
                "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n後から\n", encoding="utf-8"
            )
            await page.locator("#refresh-button" if operation == "sync" else "#clear-filters-button").click()
            await _expect(page.locator('.entry-select[data-key="later.md"]')).to_be_visible()
        await started.wait()
        await _expect(page.locator("#entry-list")).to_have_attribute("aria-busy", "false")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_returning_to_the_records_reads_the_list_once(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await _observe_screen_requests(page)
    await page.goto(screen_harness.base_url + "/plans")
    await _expect(page.locator("#preview h1")).to_have_text("初回")
    await _wait_screen_requests_consumed(page, ("plans",))
    names = iter(("first.md", "second.md", "third.md", "fourth.md"))

    async def list_files(route: playwright.async_api.Route) -> None:
        await route.fulfill(json=[{"host": "browser-test", "path": next(names), "ctime": "", "mtime": 0}])

    await page.route("**/api/review-records/files", list_files)
    for name in ("first.md", "second.md"):
        await page.evaluate(_RETURN_TO_TAB)
        await _expect(page.locator("#files .file .name")).to_have_text([name])
    assert next(names) == "third.md"


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_returning_to_the_work_items_reads_the_list_once(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    await _wait_connected(page)
    shown: list[str] = []

    def observe(request: playwright.async_api.Request) -> None:
        url = urllib.parse.urlsplit(request.url)
        if url.path == "/api/entries" and "view=waiting" not in url.query:
            shown.append(request.url)

    page.on("request", observe)
    for name in ("first.md", "second.md"):
        _entry_path(browser_harness.root, name).write_text(
            "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n追加\n", encoding="utf-8"
        )
        async with page.expect_request_finished(lambda request: "/api/entries?view=waiting" in request.url):
            await page.evaluate(_RETURN_TO_TAB)
            await _expect(page.locator(f'.entry-select[data-key="{name}"]')).to_be_visible()
    assert len(shown) == 2, shown
