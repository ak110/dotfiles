import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import _browser_harness_fixture  # noqa: F401
from agent_toolkit._testing.serve_browser_support import _at_viewport, _browser_fixture, _BrowserHarness  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]


@routed_responses
@pytest.mark.parametrize(
    ("opener", "field", "save"),
    [
        ("#user-comment-button", "#user-comment-input", "#save-user-comment-button"),
        ("#edit-button", "#edit-content", "#save-entry-button"),
    ],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_save_failure_is_noticed_on_a_low_screen(
    browser_harness: _BrowserHarness, opener: str, field: str, save: str
) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    detail = page.locator("#detail-dialog")

    async def refuse(route: playwright.async_api.Route) -> None:
        if route.request.method == "GET":
            await route.continue_()
        else:
            await route.fulfill(status=500, json={"error": "保存先に書けません"})

    await page.route("**/api/entries/**", refuse)
    async with _at_viewport(page, 800, 360):
        await page.goto(browser_harness.base_url + "/?filename=awi.md")
        await detail.locator(opener).click()
        await detail.locator(field).fill("書いた文")
        await detail.locator(save).click()
        failure = detail.get_by_text("保存できませんでした").filter(visible=True)
        await expect(failure.last).to_be_in_viewport(ratio=0.95)
        await expect(detail.locator(field)).to_be_focused()
        if save == "#save-user-comment-button":
            await expect(detail.locator(save)).to_be_in_viewport(ratio=0.95)
