import pathlib

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import _ScreenHarness, _write_session_records
from agent_toolkit._testing.serve_browser_support import _browser_app, _serve
from agent_toolkit._testing.serve_browser_wi_support import _restore_draft

pytestmark = [pytest.mark.browser]

_MARK_DOCUMENT = "() => { window.__sameDocument = true; }"


async def _is_same_document(page: playwright.async_api.Page) -> bool:
    return bool(await page.evaluate("window.__sameDocument === true"))


@pytest.mark.cpu_limit(1.5, reason="新規追加の戻る・キャンセル・開き直しを実ブラウザーで続けて操作する")
@pytest.mark.asyncio(loop_scope="session")
async def test_back_and_cancel_treat_the_create_dialog_like_escape(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/settings")
    navigation = page.locator("nav.app-nav")
    await navigation.get_by_role("link", name="ワークアイテム").click()
    dialog = page.locator("#create-dialog")
    opener = page.get_by_role("button", name="新規追加")
    await opener.click()
    await expect(dialog).to_be_visible()

    await page.go_back()
    await expect(page.locator("#screen-settings")).to_be_visible()
    await expect(dialog).to_be_hidden()
    await navigation.get_by_role("link", name="ワークアイテム").click()
    await expect(page.locator("#screen-wi")).to_be_visible()

    await opener.click()
    content = dialog.locator("#create-content")
    await content.fill("書きかけ")
    await page.go_back()
    await expect(page.locator("#screen-settings")).to_be_visible()
    await expect(dialog).to_be_hidden()
    await navigation.get_by_role("link", name="ワークアイテム").click()
    await opener.click()
    await expect(content).to_have_value("")
    await _restore_draft(dialog)
    await expect(content).to_have_value("書きかけ")
    await dialog.get_by_role("button", name="キャンセル").click()
    await expect(dialog).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_selected_tab_and_group_survive_reload(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/settings")
    group = page.locator("#settings-group-links").get_by_role("button", name="リポジトリ")
    await group.click()
    await expect(page).to_have_url(screen_harness.base_url + "/settings?group=repos")
    await page.reload()
    await expect(group).to_have_attribute("aria-current", "page")
    await expect(page.locator("#settings-group-repos")).to_be_visible()

    await page.goto(screen_harness.base_url + "/process-loop")
    log = page.locator("#process-loop-log-button")
    await log.click()
    await expect(page).to_have_url(screen_harness.base_url + "/process-loop?tab=log")
    await page.reload()
    await expect(log).to_have_attribute("aria-selected", "true")


@pytest.mark.asyncio(loop_scope="session")
async def test_agent_name_opens_the_session_without_reloading(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path
) -> None:
    session_id = "11111111-2222-3333-4444-555555555555"
    _write_session_records(tmp_path)
    plans = tmp_path / "plans"
    plans.mkdir()
    listing = [{"id": session_id, "status": "稼働中", "engine": "claude", "children": []}]
    async with _serve(_browser_app(tmp_path, plans, agent_listing=lambda: listing), browser) as (_, page, port):
        expect = playwright.async_api.expect
        await page.goto(f"http://127.0.0.1:{port}/agents")
        await page.evaluate(_MARK_DOCUMENT)
        await page.locator("#agents-hosts").get_by_role("link", name="claude", exact=True).click()
        await expect(page.locator("#screen-sessions").get_by_text("Claudeの発話", exact=True).first).to_be_visible()
        assert await _is_same_document(page)
        item = page.locator('#sessions .session-item[aria-current="true"]')
        async with page.context.expect_page() as opened:
            await item.click(modifiers=["ControlOrMeta"])
        other = await opened.value
        await expect(other.locator("#screen-sessions").get_by_text("Claudeの発話", exact=True).first).to_be_visible()
