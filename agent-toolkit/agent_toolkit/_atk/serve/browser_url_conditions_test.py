import asyncio
from pathlib import Path

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import wi_routes
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measure_all
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _BrowserHarness,
    _UnansweredReads,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect
_REPO = "github.com/fixture/only-here"


async def _expect_filtered(page: playwright.async_api.Page) -> None:
    await _expect(page.locator("#entry-list .entry-select")).to_have_text(["held.md"])
    await _expect(page.locator("#wi-mode-search")).to_be_checked()
    await _expect(page.locator("#state-filter")).to_have_value("hold")
    await _expect(page.locator("#target-filter")).to_have_value(_REPO)
    await _expect(page.locator("#search-input")).to_have_value("探す語")


@pytest.mark.cpu_limit(3.0, reason="絞り込みの再読み込み・別のタブ・詳細の開閉・画面の移動を、実ブラウザーで続けて確かめる")
@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_conditions_survive_reload_new_tab_detail_and_back(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    for name, state, body in (("held.md", "hold", "探す語"), ("other.md", "hold", "別の語"), ("open.md", "inbox", "探す語")):
        _entry_path(browser_harness.root, name).write_text(
            f"---\ntype: awi\nstate: {state}\ntarget_repo: {_REPO}\n---\n\n# {body}\n", encoding="utf-8"
        )
    await page.goto(browser_harness.base_url + "/")
    await page.locator("#wi-mode-search").check()
    await page.locator("#state-filter").select_option("hold")
    await _expect(page.locator(f'#target-filter option[value="{_REPO}"]')).to_have_count(1)
    await page.locator("#target-filter").select_option(_REPO)
    await page.locator("#search-input").fill("探す語")
    await _expect_filtered(page)
    filtered = page.url

    await page.reload()
    await _expect_filtered(page)
    other = await page.context.new_page()
    await other.goto(filtered)
    await _expect_filtered(other)
    await other.close()

    await page.locator("#entry-list .entry-select").click()
    await _expect(page.locator("#detail-dialog")).to_be_visible()
    await page.reload()
    await _expect(page.locator("#detail-filename")).to_have_text("held.md")
    await page.keyboard.press("Escape")
    await _expect(page.locator("#detail-dialog")).to_be_hidden()
    await _expect(page).to_have_url(filtered)
    await _expect_filtered(page)

    navigation = page.locator("nav.app-nav")
    await navigation.get_by_role("link", name="設定").click()
    await page.go_back()
    await _expect_filtered(page)
    await page.locator("#wi-mode-normal").check()
    await _expect(page).to_have_url(browser_harness.base_url + "/")
    await _expect(page.locator('.entry-select[data-key="open.md"]')).to_be_visible()

    await page.locator("#wi-mode-waiting").check()
    await page.reload()
    await _expect(page.locator("#wi-mode-waiting")).to_be_checked()
    await _expect(page.locator('.entry-select[data-key="question.md"]')).to_be_visible()
    await _expect(page.locator('.entry-select[data-key="open.md"]')).to_have_count(0)


@pytest.mark.cpu_limit(1.5, reason="画面の移動と戻る操作を、実ブラウザーで続けて確かめる")
@pytest.mark.asyncio(loop_scope="session")
async def test_conditions_follow_the_screen_that_was_left_by_going_back(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/settings")
    link = page.locator("nav.app-nav").get_by_role("link", name="ワークアイテム")
    await link.click()
    await page.locator("#wi-mode-waiting").check()
    await page.go_back()
    await _expect(page.locator("#screen-settings")).to_be_visible()
    await link.click()
    await _expect(page).to_have_url(browser_harness.base_url + "/?view=waiting")
    await _expect(page.locator("#wi-mode-waiting")).to_be_checked()

    await page.evaluate(
        "async base => (await import(base + '/static/shell.js')).openScreenTarget(base + '/?filename=awi.md')",
        browser_harness.base_url,
    )
    await _expect(page.locator("#detail-filename")).to_have_text("awi.md")
    await _expect(page).to_have_url(browser_harness.base_url + "/?view=waiting&filename=awi.md")
    await page.keyboard.press("Escape")
    await _expect(page.locator("#wi-mode-waiting")).to_be_checked()


@pytest.mark.cpu_limit(7.0, reason="3画面の検索語を、実ブラウザーで再読み込みして確かめる")
@pytest.mark.asyncio(loop_scope="session")
async def test_other_screens_keep_their_search_after_reload(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    root: Path = screen_harness.root
    (root / "wanted.md").write_text("# 探す計画\n", encoding="utf-8")
    (root / "unwanted.md").write_text("# 別の計画\n", encoding="utf-8")

    await page.goto(screen_harness.base_url + "/wi-processing-lists")
    files = page.locator("#files .file")
    await page.locator("#plans-filter").fill("探す計画")
    await _expect(files).to_have_count(1)
    await files.click()
    await _expect(page.locator("#preview h1")).to_have_text("探す計画")
    await page.reload()
    await _expect(page.locator("#plans-filter")).to_have_value("探す計画")
    await _expect(files).to_have_count(1)
    await _expect(page.locator("#preview h1")).to_have_text("探す計画")

    await page.goto(screen_harness.base_url + "/sessions")
    sessions = page.locator("#sessions .session-item")
    await _expect(sessions).to_have_count(2)
    await page.locator("#sessions-filter").fill("Claudeの発話")
    await _expect(sessions).to_have_count(1)
    await sessions.click()
    await page.reload()
    await _expect(page.locator("#sessions-filter")).to_have_value("Claudeの発話")
    await _expect(sessions).to_have_count(1)

    await page.goto(screen_harness.base_url + "/settings")
    row = page.locator("#settings-content .settings-row")
    await _expect(row.first).to_be_attached()
    await page.locator("#settings-search").fill("該当しない語")
    await _expect(page.locator("#settings-no-matches")).to_be_visible()
    await page.reload()
    await _expect(page.locator("#settings-search")).to_have_value("該当しない語")
    await _expect(page.locator("#settings-no-matches")).to_be_visible()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_leaving_before_the_first_list_does_not_start_the_search(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    reads = _UnansweredReads(page)
    started, release = asyncio.Event(), asyncio.Event()
    searches: list[str] = []

    async def hold(route: playwright.async_api.Route) -> None:
        started.set()
        await release.wait()
        await route.continue_()

    page.on("request", lambda request: searches.append(request.url) if "/api/sessions/search" in request.url else None)
    await page.route("**/api/sessions/list", hold)
    try:
        await page.goto(screen_harness.base_url + "/sessions?q=どの項目にもない語")
        await started.wait()
        await page.locator("nav.app-nav:visible").get_by_role("link", name="設定").click()
    finally:
        release.set()
    await reads.wait_followed()
    await _expect(page.locator("#sessions-search-status")).to_have_text("検索を中断しました。")
    assert searches == []


@pytest.mark.cpu_limit(3.0, reason="100件の一覧を実ブラウザーで描き、ページ送り・詳細の開閉・画面の移動を続けて確かめる")
@pytest.mark.asyncio(loop_scope="session")
async def test_paging_shows_the_top_and_returning_keeps_the_reading_position(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wi_routes, "_ENTRY_PAGE_SIZE", 50)
    for index in range(100):
        _entry_path(browser_harness.root, f"paged-{index:03}.md").write_text(
            f"---\ntype: awi\nstate: hold\ntarget_repo: {_REPO}\n---\n\n# 項目{index}\n", encoding="utf-8"
        )
    page = browser_harness.page
    for width in [390, 1280]:
        async with _at_viewport(page, width, 800):
            await page.goto(browser_harness.base_url + "/?mode=search&status=hold")
            status = page.locator("#pagination-status")
            rows = page.locator("#entry-list .entry-select")
            scroller = page.locator(".wi-screen-scroll")
            for button, shown in (("#next-page-button", "ページ 2 /"), ("#previous-page-button", "ページ 1 /")):
                await _expect(rows.last).to_be_attached()
                await page.locator(button).scroll_into_view_if_needed()
                await _expect(rows.first).not_to_be_in_viewport()
                await page.locator(button).click()
                await _expect(status).to_contain_text(shown)
                await _expect(rows.first).to_be_in_viewport(ratio=1)

            middle = rows.nth(25)
            await middle.scroll_into_view_if_needed()
            position = await measure(scroller, "element => element.scrollTop")
            assert position > 0
            await middle.click()
            await _expect(page.locator("#detail-dialog")).to_be_visible()
            await page.keyboard.press("Escape")
            await _expect(page.locator("#detail-dialog")).to_be_hidden()
            assert await measure(scroller, "element => element.scrollTop") == position
            navigation = page.locator("nav.app-nav:visible")
            if width == 390:
                await navigation.locator("select").select_option(label="設定")
            else:
                await navigation.get_by_role("link", name="設定").click()
            await _expect(scroller).to_be_hidden()
            await page.go_back()
            await _expect(middle).to_be_in_viewport()
            assert await measure(scroller, "element => element.scrollTop") == position


@pytest.mark.cpu_limit(1.5, reason="2画面を実ブラウザーで描き、選ぶ前後の幅と太さを比べる")
@pytest.mark.asyncio(loop_scope="session")
async def test_selecting_does_not_change_the_text_width(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    labels = page.locator(".wi-display-mode label")
    widths = "labels => labels.map(label => label.getBoundingClientRect().width)"
    before = await measure_all(labels, widths)
    await page.locator("#wi-mode-waiting").check()
    assert await measure_all(labels, widths) == before

    await page.goto(browser_harness.base_url + "/settings?group=serve")
    row = page.locator('[data-settings-group="serve"] details.settings-row').first
    label = row.locator(".settings-row-label")
    await label.wait_for()
    weight = "label => getComputedStyle(label).fontWeight"
    closed = await measure(label, weight)
    await row.locator(":scope > summary").click()
    await _expect(label).to_have_css("text-decoration-line", "underline")
    assert await measure(label, weight) == closed
