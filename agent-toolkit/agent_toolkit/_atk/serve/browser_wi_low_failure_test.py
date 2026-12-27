import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import _browser_harness_fixture  # noqa: F401
from agent_toolkit._testing.serve_browser_layout_support import measured_box
from agent_toolkit._testing.serve_browser_support import _at_viewport, _browser_fixture, _BrowserHarness  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _open_detail_more_if_needed

pytestmark = [pytest.mark.browser]


async def _press(page: playwright.async_api.Page, operation: str) -> None:
    detail = page.locator("#detail-dialog")
    if operation == "create":
        await page.locator("#create-button").click()
        await page.locator("#create-content").fill("追加する本文")
        await page.locator("#create-submit-button").click()
        return
    if operation == "answer":
        await detail.locator("#answer-input").fill("回答する文")
        await detail.locator("#save-answer-button").click()
        return
    await _open_detail_more_if_needed(page, f"#{operation}-button")
    if operation == "settings":
        await playwright.async_api.expect(detail.locator("#detail-content")).to_contain_text("編集対象の本文")
        await detail.locator("#priority-select").select_option("low")
    await detail.locator(f"#{operation}-button").click()
    if operation == "user-comment":
        await detail.locator("#user-comment-input").fill("書いた文")
        await detail.locator("#save-user-comment-button").click()
    elif operation == "edit":
        await detail.locator("#edit-content").fill("書いた文")
        await detail.locator("#save-entry-button").click()
    elif operation in {"adopt", "reject"}:
        await detail.locator(f"#confirm-{operation}-button").click()


@routed_responses
@pytest.mark.cpu_limit(4.0, reason="失敗の知らせを出す操作を、低い画面で順に確かめる")
@pytest.mark.parametrize(("width", "height"), [(800, 360), (320, 400)])
@pytest.mark.asyncio(loop_scope="session")
async def test_failure_is_noticed_on_a_low_screen(browser_harness: _BrowserHarness, width: int, height: int) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect

    async def refuse(route: playwright.async_api.Route) -> None:
        if route.request.method == "GET":
            await route.continue_()
        else:
            await route.fulfill(status=500, json={"error": "保存先に書けません"})

    await page.route("**/api/entries**", refuse)
    await page.route("**/api/entries/**", refuse)
    async with _at_viewport(page, width, height):
        for operation in ("user-comment", "edit", "adopt", "reject", "hold", "settings", "answer", "create"):
            opened = "" if operation == "create" else "?filename=question.md" if operation == "answer" else "?filename=awi.md"
            await page.goto(f"{browser_harness.base_url}/{opened}")
            await _press(page, operation)
            alert = page.locator("#create-alert" if operation == "create" else "#detail-alert")
            await expect(alert).to_contain_text("保存先に書けません")
            await expect(alert, operation).to_be_in_viewport(ratio=0.9)
            if operation == "user-comment":
                await expect(page.locator("#user-comment-input")).to_be_focused()
                await expect(page.locator("#save-user-comment-button")).to_be_in_viewport(ratio=0.95)
            if operation == "edit":
                await page.keyboard.press("Control+Home")
                await page.keyboard.type("x")
                notice, field = await measured_box(alert), await measured_box(page.locator("#edit-content"))
                assert notice is not None and field is not None
                assert notice["y"] + notice["height"] <= field["y"]
