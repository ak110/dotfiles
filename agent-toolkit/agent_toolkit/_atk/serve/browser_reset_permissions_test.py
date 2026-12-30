import pytest
from playwright.async_api import expect

from agent_toolkit._testing.serve_browser_harness_support import _ScreenHarness
from agent_toolkit._testing.serve_browser_support import press_usage_refresh

pytestmark = [pytest.mark.browser]


@pytest.mark.asyncio(loop_scope="session")
async def test_usage_does_not_offer_claude_reset_controls(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/usage")
    usage = page.locator("#screen-usage")
    refresh = usage.get_by_role("button", name="再取得")
    await expect(refresh).to_be_enabled()
    async with page.expect_response(lambda response: response.url.endswith("/api/usage/refresh")) as pending:
        await press_usage_refresh(page)
    assert (await pending.value).ok
    await expect(usage.get_by_role("checkbox", name="手動リセットを推奨する")).to_have_count(0)
    await expect(usage.get_by_role("button", name="リセット権を登録")).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_settings_does_not_offer_any_reset_controls(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    await expect(page.get_by_role("navigation", name="設定の分類")).to_be_visible()
    settings = page.locator("#settings-content")
    await expect(settings.get_by_label("手動リセットを推奨する")).to_have_count(0)
