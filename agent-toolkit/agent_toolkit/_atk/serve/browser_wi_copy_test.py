import asyncio
import contextlib
import typing
import urllib.parse
from collections.abc import AsyncGenerator

import playwright.async_api
import pytest

from agent_toolkit._atk.serve.browser_settings_test import _screenshot
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _BrowserHarness,
    _observe_screen_requests,
    _open_filters,
    _pause_clock,
    _shift_click_default_prevented,
    _wait_connected,
    _wait_screen_requests_consumed,
    _wait_wi_initial_load,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _entry_path
from agent_toolkit._testing.serve_layout_guard import ACTION_GAPS_SCRIPT

pytestmark = [
    pytest.mark.browser,
]


async def _row_boxes(row: playwright.async_api.Locator) -> list[typing.Any]:
    return [await measured_box(row.locator(selector)) for selector in (".entry-select", ".summary-cell")]


async def _assert_row_readable(row: playwright.async_api.Locator, original: list[typing.Any]) -> None:
    metrics = await measure(
        row,
        """row => {
      const box = selector => {
        const rect = row.querySelector(selector).getBoundingClientRect();
        return {x: rect.x, y: rect.y, width: rect.width, height: rect.height};
      };
      const copy = row.querySelector('.entry-copy');
      const summary = row.querySelector('.summary-cell');
      const summaryRect = summary.getBoundingClientRect();
      const statusRect = row.querySelector('.status-cell').getBoundingClientRect();
      const canvas = document.createElement('canvas');
      const context = canvas.getContext('2d');
      context.font = getComputedStyle(summary).font;
      return {
        boxes: [box('.entry-select'), box('.summary-cell')],
        copyFits: copy.scrollWidth <= copy.clientWidth,
        docFits: document.documentElement.scrollWidth <= window.innerWidth,
        width: summaryRect.width,
        prefixWidth: context.measureText(summary.textContent.slice(0, 6) + '…').width,
        summaryLeft: summaryRect.left,
        summaryTop: summaryRect.top,
        statusRight: statusRect.right,
        statusBottom: statusRect.bottom
      };
    }""",
    )
    assert metrics["boxes"] == original
    assert metrics["copyFits"], metrics
    assert metrics["width"] >= metrics["prefixWidth"], metrics
    assert metrics["docFits"], metrics
    assert metrics["summaryLeft"] >= metrics["statusRight"] or metrics["summaryTop"] >= metrics["statusBottom"], metrics


@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "狭幅・一覧自身の切替境界・広幅で、コピーの前後も題名を読めて横幅を超えない。実ブラウザーの観測と"
        "トレース回収が必要（CPU最大実測0.513秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_entry_copy_button_copies_filename_without_selecting(
    screen_harness: _ScreenHarness,
) -> None:
    page = screen_harness.page
    sizes: list[tuple[int, int | None]] = [
        (320, None),
        (500, None),
        (501, None),
        (700, None),
        (1024, None),
        (1600, None),
        (1279, None),
        (1280, None),
        (1281, None),
        (1320, None),
        (1920, 1168),
        (1920, 1169),
        (1920, None),
    ]
    row = page.locator('.entry-row:has(.entry-select[data-key="awi.md"])')
    copy = row.locator(".entry-copy")

    @contextlib.asynccontextmanager
    async def sized(width: int, list_width: int | None) -> AsyncGenerator[None]:
        async with _at_viewport(page, width, 800):
            await page.locator(".entry-pane").evaluate(
                """(element, width) => {
                  element.style.boxSizing = width === null ? "" : "content-box";
                  element.style.width = width === null ? "" : `${width}px`;
                }""",
                list_width,
            )
            await copy.wait_for(state="visible")
            await copy.scroll_into_view_if_needed()
            yield

    await page.goto(screen_harness.base_url + "/")
    await _wait_connected(page)
    originals = []
    for size in sizes:
        async with sized(*size):
            assert await row.locator(".summary-cell").inner_text()
            originals.append(await _row_boxes(row))
            await _assert_row_readable(row, originals[-1])
            await copy.click(trial=True)

    # 時計を止めると、コピー済みの表示が全部の幅を調べるまで残る。 pyfltr: allow-comment(判断の理由)
    await _pause_clock(page)
    await copy.click()
    assert await page.evaluate("() => navigator.clipboard.readText()") == await row.locator(".entry-select").inner_text()
    await playwright.async_api.expect(page.locator("#result-status")).to_contain_text("コピーしました")
    for size, original in zip(sizes, originals, strict=True):
        async with sized(*size):
            await playwright.async_api.expect(copy).to_have_attribute("data-copied", "true")
            await _assert_row_readable(row, original)
    assert await page.locator("#detail-dialog").evaluate("element => element.open") is False


@pytest.mark.asyncio(loop_scope="session")
async def test_duplicate_titles_are_not_displayed_or_copied(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    samples = {
        "unique-title-none.md": ("", ""),
        "unique-title-same.md": ("# unique-title-same.md", ""),
        "unique-title-other.md": ("# 参照先 awi.md", "参照先 awi.md"),
    }
    for filename, (summary, _) in samples.items():
        _entry_path(browser_harness.root, filename).write_text(
            "---\ntype: awi\nstate: inbox\ntarget_repo: example/item-repo\nimportant: true\n"
            "target_branch: demo\nplan_file: /unused/plan.md\n---\n\n" + summary + "\n",
            encoding="utf-8",
        )
    for width in [320, 1280]:
        async with _at_viewport(page, width, 800):
            await page.goto(browser_harness.base_url + "/")
            await page.locator("#search-input").fill("unique-title-")
            expect = playwright.async_api.expect
            await expect(page.locator("#entry-list .entry-row")).to_have_count(3)
            for filename, (_, displayed) in samples.items():
                link = page.locator(f'.entry-select[data-key="{filename}"]')
                row = page.locator(".entry-row").filter(has=link)
                await expect(link).to_have_text(filename)
                await expect(row.locator(".summary-cell")).to_have_text(displayed)
                await expect(row.locator(".target-repo-cell")).to_have_text("item-repo")
                await expect(row.locator(".entry-kind")).to_have_text("awi")
                await expect(row.locator(".state-badge")).to_have_text("inbox")
                await expect(row.locator(".branch-badge")).to_have_text("demo")
                await expect(row.locator(".plan-badge")).to_have_text("plan")
                await expect(row.locator("time")).to_have_count(0)
                assert (await link.get_attribute("aria-label") or "").count(filename) == 1
                if displayed:
                    await expect(row.locator(".summary-cell")).to_have_attribute("title", displayed)
                    await expect(row.locator(".summary-cell").get_by_role("link", name="awi.md")).to_have_count(1)
                await row.get_by_role("button", name=f"{filename}のファイル名をコピー").click()
                assert await page.evaluate("() => navigator.clipboard.readText()") == filename
            await page.locator('.entry-select[data-key="unique-title-same.md"]').click()
            await expect(page.locator("#detail-filename")).to_have_text("unique-title-same.md")
            await page.locator("#detail-copy").click()
            await expect(page.locator("#detail-announcement")).to_contain_text("コピーしました")
            assert await page.evaluate("navigator.clipboard.readText()") == "unique-title-same.md"
            await page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: null})")
            await page.locator("#detail-copy").click()
            await expect(page.locator("#detail-alert")).to_contain_text("クリップボード権限")
            await expect(page.locator("#detail-announcement")).to_have_text("")
            await expect(page.locator("#detail-copy")).to_have_attribute("data-copied", "false")


@pytest.mark.asyncio(loop_scope="session")
async def test_detail_header_actions_are_one_evenly_spaced_group(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width, height in [(1280, 800), (320, 640)]:
        async with _at_viewport(page, width, height):
            await page.goto(screen_harness.base_url + "/?filename=awi.md")
            header = page.locator("#detail-dialog .dialog-header")
            await playwright.async_api.expect(header.get_by_role("button", name="末尾へ")).to_be_visible()
            groups = await measure(header, ACTION_GAPS_SCRIPT)
            assert [group["labels"] for group in groups] == [["元の依頼", "ファイル名をコピー", "先頭へ", "末尾へ"]]
            gaps = groups[0]["gaps"]
            assert gaps == [0, 0, 0], groups
            assert len(set(groups[0]["tops"])) == 1, groups
            close = await measured_box(header.get_by_role("button", name="閉じる"))
            last = await measured_box(header.get_by_role("button", name="末尾へ"))
            assert close is not None and last is not None
            if width >= 1280:
                assert close["x"] - (last["x"] + last["width"]) > gaps[0]
            assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            await _screenshot(page, f"wi-detail-actions-{width}")


@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_filename_link_supports_get_and_shift_click(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    link = page.locator('.entry-select[data-key="awi.md"]')
    await link.wait_for(state="visible")
    href = await link.get_attribute("href")
    assert href == "/?filename=awi.md"

    await link.click()
    await page.locator("#detail-dialog").wait_for(state="visible")
    assert urllib.parse.urlsplit(page.url).query == "filename=awi.md"

    await page.go_back()
    await playwright.async_api.expect(page.locator("#detail-dialog")).to_be_hidden()
    await page.go_forward()
    await page.locator("#detail-dialog").wait_for(state="visible")
    assert await page.locator("#detail-filename").inner_text() == "awi.md"
    await page.keyboard.press("Escape")

    assert not await _shift_click_default_prevented(link)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_copy_failure_survives_screen_switch(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    page = harness.page
    await page.add_init_script(
        "Object.defineProperty(navigator, 'clipboard', {value: {writeText: async () => {throw new Error('書込拒否')}}})"
    )
    await page.goto(harness.base_url + "/")
    button = page.locator("#entry-list .entry-copy").first
    await button.wait_for(state="visible")
    target = await page.locator("#entry-list .entry-select").first.get_attribute("data-key")
    assert target is not None
    await button.click()
    notice = page.locator("#operation-notice")
    await playwright.async_api.expect(notice).to_contain_text(target)
    await page.locator('#screen-wi nav a[href="/wi-processing-lists"]').click()
    await page.locator('#screen-plans nav a[href="/"]').click()
    await playwright.async_api.expect(notice).to_be_visible()
    await playwright.async_api.expect(notice).to_contain_text("クリップボード権限")
    await page.evaluate("() => { navigator.clipboard.writeText = async () => {}; }")
    await button.click()
    await playwright.async_api.expect(button).to_have_attribute("data-copied", "true")
    await playwright.async_api.expect(notice).to_be_hidden()
    await page.route("**/api/sync", lambda route: route.fulfill(status=500, json={"error": "同期の失敗"}))
    await page.locator("#refresh-button").click()
    await playwright.async_api.expect(notice).to_contain_text("同期の失敗")
    await button.click()
    await playwright.async_api.expect(page.locator("#result-status")).to_contain_text("コピーしました")
    await playwright.async_api.expect(notice).to_contain_text("同期の失敗")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_page_buttons_keep_keyboard_focus_while_and_after_loading(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    expect = playwright.async_api.expect
    for index in range(601):
        path = _entry_path(harness.root, f"focus-{index:03}.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ntype: awi\nstate: inbox\ntarget_repo: focus/repo\n---\n\n項目 {index}\n", encoding="utf-8")
    await harness.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=harness.base_url)
    await page.goto(harness.base_url + "/")
    status = page.locator("#pagination-status")
    await expect(status).to_contain_text("ページ 1 / 3")
    await _wait_connected(page)
    release = asyncio.Event()
    requests: list[str] = []

    async def held(route: playwright.async_api.Route) -> None:
        requests.append(route.request.url)
        await release.wait()
        await route.continue_()

    await page.route("**/api/entries?*", held)
    try:
        harness.current_state.publish()
        while not requests:
            await asyncio.sleep(0.02)
        for button, expected, available in (
            ("#next-page-button", "ページ 2 / 3", True),
            ("#previous-page-button", "ページ 1 / 3", False),
        ):
            release.clear()
            pressed = page.locator(button)
            await pressed.focus()
            await pressed.press("Enter")
            await expect(pressed).to_be_disabled()
            await expect(pressed).to_be_focused()
            await pressed.press("Enter")
            release.set()
            await expect(status).to_contain_text(expected)
            await expect(pressed).to_be_enabled(enabled=available)
            await expect(pressed).to_be_focused()
        assert not [url for url in requests if "page=3" in url]
    finally:
        release.set()
        await page.unroute("**/api/entries?*", held)
