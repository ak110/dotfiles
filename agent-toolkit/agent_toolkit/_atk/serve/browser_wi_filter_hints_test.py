import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _open_filters,
    _wait_connected,
)

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("touch", [False, True])
async def test_filter_hints_keep_selection_and_list_clicks(
    browser_harness: _BrowserHarness, browser: playwright.async_api.Browser, touch: bool
) -> None:
    viewport: playwright.async_api.ViewportSize = {"width": 320, "height": 640} if touch else {"width": 1280, "height": 800}
    async with await browser.new_context(viewport=viewport, has_touch=touch, is_mobile=touch) as context:
        page = await context.new_page()
        await page.goto(browser_harness.base_url + "/")
        await _wait_connected(page)
        await _open_filters(page)
        expect = playwright.async_api.expect
        await page.locator("#answer-filter").focus()
        for key, choice, meaning in (
            ("source", "human", "人からの依頼"),
            ("merge-pending", "yes", "取り込み待ち"),
            ("cooldown", "yes", "再処理待ち"),
        ):
            field = page.locator(f"#{key}-filter")
            hint = page.locator(f"#{key}-hint")
            if touch:
                await page.locator(f'label[for="{key}-filter"]').tap()
            else:
                await page.keyboard.press("Tab")
            await expect(field).to_be_focused()
            await expect(field).to_have_attribute("aria-describedby", f"{key}-hint")
            await expect(hint).to_be_in_viewport(ratio=1)
            await expect(hint).to_contain_text(meaning)
            assert not await field.evaluate("el => el.matches(':open')")
            if not touch:
                await field.press("Alt+ArrowDown")
                await expect(page.locator("select:open")).to_have_count(1)
                await page.keyboard.press("Escape")
                await expect(page.locator("select:open")).to_have_count(0)
                await expect(hint).to_be_visible()
                await expect(field).to_have_value("all")
            await field.press("ArrowDown")
            await field.press("Escape")
            await expect(hint).to_be_hidden()
            await expect(field).to_be_focused()
            await expect(field).to_have_value(choice)
            await field.press("Home")
        await page.locator('label[for="source-filter"]').click()
        await expect(page.locator("#source-hint")).to_be_visible()
        row = page.locator("#entry-list .entry-select").first
        name = await row.get_attribute("data-key")
        assert name
        if touch:
            await row.tap()
        else:
            await row.click()
        await expect(page.locator("#detail-filename")).to_have_text(name)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("touch", [False, True])
async def test_only_the_current_filter_hint_is_in_view(
    browser_harness: _BrowserHarness, browser: playwright.async_api.Browser, touch: bool
) -> None:
    async with await browser.new_context(
        viewport={"width": 320, "height": 640 if touch else 200}, has_touch=touch, is_mobile=touch
    ) as context:
        page = await context.new_page()
        await page.goto(browser_harness.base_url + "/")
        await _wait_connected(page)
        await _open_filters(page)
        expect = playwright.async_api.expect
        visible = page.locator(".filter-grid .field-hint:visible")
        await page.locator("#answer-filter").focus()
        for key in ("source", "merge-pending", "cooldown"):
            field = page.locator(f"#{key}-filter")
            if touch:
                await page.locator(f'label[for="{key}-filter"]').tap()
            else:
                await page.keyboard.press("Tab")
            await expect(field).to_be_focused()
            await expect(field).to_be_in_viewport(ratio=1)
            await expect(visible).to_have_count(1)
            await expect(visible).to_have_id(f"{key}-hint")
            await expect(visible).to_be_in_viewport(ratio=1)
        await page.keyboard.press("Escape")
        await expect(visible).to_have_count(0)
        if touch:
            for key in ("priority-filter", "search-input", "clear-filters-button"):
                await page.locator('label[for="source-filter"]').tap()
                await expect(visible).to_have_count(1)
                await page.locator(f"#{key}").tap()
                await expect(visible).to_have_count(0)
            for key in ("source", "merge-pending", "cooldown"):
                await page.locator(f"#{key}-filter").tap()
                await expect(visible).to_have_count(1)
                await expect(visible).to_have_id(f"{key}-hint")
