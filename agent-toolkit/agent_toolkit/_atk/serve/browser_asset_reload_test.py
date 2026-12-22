"""画面の資産が変わった後の読み直しと、書きかけの入力の保持を実ブラウザーで確かめる。  pyfltr: allow-comment"""

import playwright.async_api
import pytest

from agent_toolkit._atk.serve.browser_settings_test import _open_setting, isolate_observation_refresh  # noqa: F401
from agent_toolkit._atk.serve.browser_wi_answer_input_test import _open, _write
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture, _BrowserHarness  # noqa: F401
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [pytest.mark.browser]

# 版が違う応答を受けるたびに、画面は読み直してよいかを決める。 pyfltr: allow-comment
_FETCH = "fetch('/api/branches').then(response => response.headers.get('X-Atk-Assets'))"


async def _serve_newer_assets(page: playwright.async_api.Page) -> None:
    """読み直すまでの応答だけを、新しい資産を配るサーバーのものにする。  pyfltr: allow-comment"""
    await page.evaluate("window.beforeReload = true")
    loaded: list[bool] = []
    page.on("domcontentloaded", lambda _page: loaded.append(True))

    async def newer(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        headers = response.headers if loaded else {**response.headers, "x-atk-assets": "newer"}
        await route.fulfill(response=response, headers=headers)

    await page.route("**/api/branches", newer)


async def _assert_kept(page: playwright.async_api.Page) -> None:
    for _ in range(2):
        assert await page.evaluate(_FETCH) == "newer"
    assert await page.evaluate("window.beforeReload === true")


async def _assert_reloaded(page: playwright.async_api.Page) -> None:
    await page.evaluate(f"void {_FETCH}")
    await page.wait_for_function("window.beforeReload === undefined")


@pytest.mark.cpu_limit(1.0, reason="介入欄の開閉と画面の切り替えの前後で、読み直しの有無を実ブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_closed_request_draft_survives_new_assets(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/process-loop")
    await page.locator("#process-loop-intervene > summary").click()
    request = page.locator("#process-loop-intervene-text")
    await request.click()
    await page.keyboard.type("書きかけの依頼")
    await page.locator("#process-loop-log-button").click()
    await playwright.async_api.expect(request).to_be_hidden()
    await _serve_newer_assets(page)
    await _assert_kept(page)
    await page.get_by_role("link", name="利用枠").click()
    await _assert_kept(page)
    await page.get_by_role("link", name="process-loop").click()
    await page.locator("#process-loop-intervene > summary").click()
    await playwright.async_api.expect(request).to_have_value("書きかけの依頼")
    await request.fill("")
    await _assert_reloaded(page)


@pytest.mark.asyncio(loop_scope="session")
async def test_search_and_discarded_dialog_do_not_block_new_assets(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    await page.locator("#wi-mode-search").check()
    await page.locator("#search-input").click()
    await page.keyboard.type("検索語")
    await page.locator("#state-filter").select_option("inbox")
    await page.get_by_role("button", name="新規追加").click()
    dialog = page.get_by_role("dialog", name="新規追加")
    await dialog.locator("#create-content").click()
    await page.keyboard.type("書きかけの本文")
    await _serve_newer_assets(page)
    await _assert_kept(page)
    page.once("dialog", lambda prompt: prompt.accept())
    await dialog.get_by_role("button", name="キャンセル").click()
    await playwright.async_api.expect(dialog).to_be_hidden()
    await page.get_by_role("link", name="利用枠").click()
    await _assert_reloaded(page)


@pytest.mark.parametrize("operation", ["hidden", "choice"])
@pytest.mark.asyncio(loop_scope="session")
async def test_unsent_answer_survives_new_assets_until_the_dialog_closes(
    browser_harness: _BrowserHarness, operation: str
) -> None:
    """編集へ切り替えて隠れた回答と、選択肢で入れた回答は、詳細を閉じるまで読み直しで失わない。  pyfltr: allow-comment"""
    page = browser_harness.page
    _entry_path(browser_harness.root, "target.md").write_text(
        "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nquestion_type: yes-no\n---\n\n## 質問\n\n続けますか？\n\n"
        "## 回答\n\n<!-- ユーザーはこの行以降に回答を追記する -->\n",
        encoding="utf-8",
    )
    await page.goto(f"{browser_harness.base_url}/?filename=target.md")
    detail = page.locator("#detail-dialog")
    answer = detail.locator("#answer-input")
    if operation == "choice":
        typed = "はい"
        await detail.locator("#answer-choices").get_by_role("button", name=typed, exact=True).click()
    else:
        typed = "書きかけの回答"
        await answer.click()
        await page.keyboard.type(typed)
        await detail.locator("#detail-more > summary").click()
        await detail.locator("#edit-button").click()
        await playwright.async_api.expect(answer).to_be_hidden()
    await _serve_newer_assets(page)
    await _assert_kept(page)
    if operation == "hidden":
        await detail.locator("#cancel-detail-edit-button").click()
    await playwright.async_api.expect(answer).to_have_value(typed)
    await _assert_kept(page)
    page.once("dialog", lambda prompt: prompt.accept())
    await detail.locator("#detail-close-button").click()
    await playwright.async_api.expect(detail).to_be_hidden()
    await _assert_reloaded(page)


@pytest.mark.asyncio(loop_scope="session")
async def test_attachment_left_without_text_waits_until_the_edit_is_cancelled(browser_harness: _BrowserHarness) -> None:
    """投稿の書き換えは本文だけでなく添付も書きかけとして守り、やめた後は読み直す。  pyfltr: allow-comment"""
    page = browser_harness.page
    _write(browser_harness.root, "Aで。")
    detail = await _open(browser_harness)
    await detail.locator("#edit-answer-button").click()
    answer = detail.locator("#answer-input")
    await playwright.async_api.expect(answer).to_have_value("Aで。")
    await detail.locator("#answer-attachment-input").set_input_files(
        {"name": "note.txt", "mimeType": "text/plain", "buffer": b"note"}
    )
    await answer.fill("Aで。")
    await _serve_newer_assets(page)
    await _assert_kept(page)
    page.once("dialog", lambda prompt: prompt.accept())
    await detail.locator("#cancel-answer-edit-button").click()
    await playwright.async_api.expect(answer).to_have_value("")
    await _assert_reloaded(page)


@pytest.mark.cpu_limit(1.5, reason="設定の入力・開閉・保存の前後で、読み直しの有無を実ブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_closed_unsaved_setting_waits_without_a_leave_prompt(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    prompts: list[str] = []

    async def dismiss(prompt: playwright.async_api.Dialog) -> None:
        prompts.append(prompt.type)
        await prompt.dismiss()

    page.on("dialog", dismiss)
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    item = page.locator('[data-setting="serve_port"]')
    await _open_setting(item)
    field = item.locator("input").first
    await field.fill("54003")
    await item.locator(":scope > summary").click()
    await _serve_newer_assets(page)
    await _assert_kept(page)
    assert not prompts
    await item.locator(":scope > summary").click()
    await playwright.async_api.expect(field).to_have_value("54003")
    await item.get_by_role("button", name="保存", exact=True).click()
    await playwright.async_api.expect(item.locator(".settings-item-result")).to_have_text("保存しました。")
    await _assert_reloaded(page)
    assert not prompts
