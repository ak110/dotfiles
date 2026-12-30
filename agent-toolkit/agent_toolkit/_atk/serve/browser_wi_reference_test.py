from urllib.parse import parse_qs, urlsplit

import playwright.async_api
import pytest

from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _BrowserHarness,
    retry_pressed,
    watch_retry_presses,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]
_SOURCE = "reference-source.md"
_TARGET = "awi.md"
_UNREGISTERED = "20260102-030405-123.md"
_RENAMED = "20260102-030405-099.md"


async def _assert_middle_click(page: playwright.async_api.Page, link: playwright.async_api.Locator, filename: str) -> None:
    async with page.context.expect_page() as opened:
        await link.click(button="middle")
    popup = await opened.value
    try:
        await popup.locator("#detail-dialog").wait_for()
        await playwright.async_api.expect(popup.locator("#detail-filename")).to_have_text(filename)
        assert parse_qs(urlsplit(popup.url).query)["filename"] == [filename]
    finally:
        await popup.close()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("which", ["reference", "row"])
async def test_work_item_summary_keeps_both_destinations(browser_harness: _BrowserHarness, which: str) -> None:
    wi_entry_files.entry_path(browser_harness.root, _SOURCE).write_text(
        f"---\ntype: awi\nstate: inbox\n---\n\n# <b>要約</b> {_SOURCE} / {_TARGET}\n", encoding="utf-8"
    )
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    expect = playwright.async_api.expect
    own = page.locator(f'.entry-select[data-key="{_SOURCE}"]')
    row = own.locator("..").locator("..")
    summary = row.locator(".summary-cell")
    reference = summary.get_by_role("link", name=_TARGET, exact=True)
    await expect(reference).to_be_visible()
    await expect(summary).to_contain_text("<b>要約</b>")
    await expect(summary.locator("b")).to_have_count(0)
    await expect(summary.get_by_role("link", name=_SOURCE)).to_have_count(0)
    assert await reference.evaluate("link => !link.parentElement.closest('a, button')")
    if which == "reference":
        await reference.click(button="right")
        await _assert_middle_click(page, reference, _TARGET)
        assert len(page.context.pages) == 1
        await reference.click()
        await expect(page.locator(".wi-reference-dialog[open]")).to_contain_text("編集対象の本文")
        await expect(page.locator("#detail-dialog")).to_be_hidden()
    else:
        await _assert_middle_click(page, own, _SOURCE)
        await own.click()
        await expect(page.locator("#detail-filename")).to_have_text(_SOURCE)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_reference_retry_above_footer(browser_harness: _BrowserHarness) -> None:
    wi_entry_files.entry_path(browser_harness.root, _SOURCE).write_text(
        f"---\ntype: awi\nstate: inbox\n---\n\n参照先 {_TARGET}\n", encoding="utf-8"
    )
    page = browser_harness.page
    await page.goto(f"{browser_harness.base_url}/?filename={_SOURCE}")
    await watch_retry_presses(page)

    async def fail_until_retry(route: playwright.async_api.Route) -> None:
        if await retry_pressed(page):
            await route.continue_()
        else:
            await route.fulfill(status=503, json={"error": "一時失敗"})

    await page.route(f"**/api/entries/{_TARGET}*", fail_until_retry)
    async with _at_viewport(page, 320, 256):
        await page.locator("#detail-content").get_by_role("link", name=_TARGET).press("Enter")
        dialog = page.locator(".wi-reference-dialog[open]")
        retry = dialog.get_by_role("button", name="再取得")
        await playwright.async_api.expect(retry).to_be_in_viewport(ratio=1)
        assert await measure(
            retry,
            """button => {
              const box = button.getBoundingClientRect();
              return button.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
            }""",
        )
        await retry.click()
        await playwright.async_api.expect(dialog).to_contain_text("編集対象の本文")
        await page.keyboard.press("Escape")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("batch", [False, True])
async def test_work_item_creation_notice_links_only_registered_names(browser_harness: _BrowserHarness, batch: bool) -> None:
    page = browser_harness.page
    await page.clock.install()
    await page.goto(browser_harness.base_url + "/")
    expect = playwright.async_api.expect
    await page.get_by_role("button", name="新規追加").click()
    dialog = page.get_by_role("dialog", name="新規追加")
    if batch:
        wi_entry_files.entry_path(browser_harness.root, _RENAMED).write_text(
            "---\ntype: awi\nstate: adopted\n---\n\n採用済みの改名先\n", encoding="utf-8"
        )
        await dialog.locator("#create-kind").select_option("batch")

        async def registered(route: playwright.async_api.Route) -> None:
            await route.fulfill(
                status=201,
                json={
                    "filenames": [_RENAMED],
                    "skipped": [_TARGET],
                    "mapping": {_UNREGISTERED: _RENAMED},
                    "warnings": ["<b>登録結果</b>"],
                },
            )

        await page.route("**/api/entries/batch", registered)
        await dialog.locator("#create-content").fill("一括登録する本文")
    else:
        await dialog.locator("#create-content").fill("---\ntarget_repo: github.com/frontmatter/repo\n---\n\n単体登録の参照先")
    await dialog.get_by_role("button", name="追加").click()
    notice = page.locator("#operation-notice-message")
    if batch:
        await expect(notice).to_have_text(
            f"一括登録: 取り込み1件。1件スキップ（同名の既存項目と保存内容が一致）: {_TARGET}。"
            f"改名: {_UNREGISTERED} -> {_RENAMED} 警告: <b>登録結果</b> "
            f"［WI / browser-test / {browser_harness.root} / 項目登録］"
        )
        await expect(notice.get_by_role("link", name=_UNREGISTERED)).to_have_count(0)
        await expect(notice.get_by_role("link", name=_TARGET, exact=True)).to_be_visible()
        await expect(notice).to_contain_text("<b>登録結果</b>")
        await expect(notice.locator("b")).to_have_count(0)
        filename = _RENAMED
        ref = notice.get_by_role("link", name=filename, exact=True).first
        body = "採用済みの改名先"
    else:
        ref = notice.get_by_role("link")
        await expect(ref).to_be_visible()
        filename = await ref.inner_text()
        body = "単体登録の参照先"
    await _assert_middle_click(page, ref, filename)
    await ref.focus()
    await page.clock.fast_forward(6_100)
    await expect(ref).to_be_focused()
    await page.keyboard.press("Enter")
    await expect(page.locator(".wi-reference-dialog[open]")).to_contain_text(body)
