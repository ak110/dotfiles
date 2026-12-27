import asyncio

import playwright.async_api
import pytest

from agent_toolkit._testing.screen_order import stale_screen
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _CountedRoute,
    _wait_connected,
    _wait_read_retry,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import (
    _entry_path,
    _open_detail_more_if_needed,
    _set_entry_state,
    _wait_for_detail_reload_deferred,
)

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.asyncio(loop_scope="session")
async def test_sse_refreshes_open_detail_preserves_input_and_closes_missing_entry(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    page = harness.page
    awi_path = _entry_path(harness.root, "awi.md")
    await page.goto(harness.base_url + "/")
    awi_row = page.locator('#entry-list .entry-select[data-kind="awi"]').filter(has_text="awi.md")
    await awi_row.click()
    detail = page.locator("#detail-dialog")
    await detail.wait_for(state="visible")

    links = "[一つ目](https://example.test/1)\n\n[二つ目](https://example.test/2)\n"
    second_link = detail.get_by_role("link", name="二つ目")
    for body in ("リンクのある本文", "外部更新後の本文"):
        awi_path.write_text(
            f"---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\nsource: browser\n---\n\n{body}\n\n{links}",
            encoding="utf-8",
        )
        harness.current_state.publish()
        await playwright.async_api.expect(detail.locator("#detail-content")).to_contain_text(body)
        if body == "リンクのある本文":
            await second_link.focus()
    await playwright.async_api.expect(second_link).to_be_focused()

    await detail.get_by_role("button", name="編集", exact=True).click()
    edit_input = detail.locator("#edit-content")
    await edit_input.fill("ユーザーの未保存本文")
    awi_path.write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\nsource: browser\n---\n\n編集中の外部更新\n",
        encoding="utf-8",
    )
    harness.current_state.publish()
    await detail.get_by_role("alert").filter(has_text="外部で項目が更新されました").wait_for(state="visible")
    assert await edit_input.input_value() == "ユーザーの未保存本文"
    await playwright.async_api.expect(detail.get_by_role("button", name="保存", exact=True)).to_be_disabled()

    awi_path.unlink()
    harness.current_state.publish()
    await detail.wait_for(state="hidden")
    await playwright.async_api.expect(page.locator("#entry-list .entry-select").first).to_be_focused()


@pytest.mark.asyncio(loop_scope="session")
async def test_sse_reconciliation_preserves_identity_and_owned_dialogs(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    page = harness.page
    inbox_same = _entry_path(harness.root, "same.md")
    processing_same = _entry_path(harness.root, "processing-same.md")
    moving = _entry_path(harness.root, "moving.md")
    inbox_same.write_text("---\ntype: awi\nstate: inbox\n---\n\n未処理の同名本文\n", encoding="utf-8")
    processing_same.write_text("---\ntype: awi\nstate: processing\n---\n\n処理中の同名本文\n", encoding="utf-8")
    moving.write_text("---\ntype: awi\nstate: inbox\n---\n\n移動対象\n", encoding="utf-8")
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    await playwright.async_api.expect(page.locator("#connection-status")).to_be_hidden()

    processing_row = page.locator('.entry-select[data-key="processing-same.md"]')
    await processing_row.click()
    detail = page.locator("#detail-dialog")
    await playwright.async_api.expect(detail.locator("#detail-state")).to_have_text("processing")
    await playwright.async_api.expect(detail.locator("#detail-content")).to_contain_text("処理中の同名本文")
    harness.current_state.publish()
    await playwright.async_api.expect(detail.locator("#detail-state")).to_have_text("processing")
    await playwright.async_api.expect(detail.locator("#detail-content")).to_contain_text("処理中の同名本文")

    await detail.get_by_role("button", name="編集", exact=True).click()
    edit_input = detail.locator("#edit-content")
    await edit_input.fill((await edit_input.input_value()) + "\n処理中だけを保存")
    async with page.expect_request(
        lambda request: request.method == "PUT" and request.url.endswith("/api/entries/processing-same.md")
    ):
        await detail.get_by_role("button", name="保存", exact=True).click()
    await page.get_by_role("status").filter(has_text="保存しました").wait_for(state="visible")
    await detail.wait_for(state="hidden")

    await processing_row.click()
    await detail.wait_for(state="visible")
    _set_entry_state(processing_same, "adopted")
    harness.current_state.publish()
    await playwright.async_api.expect(detail.locator("#detail-state")).to_have_text("adopted")
    await playwright.async_api.expect(detail.locator("#detail-filename")).to_have_text("processing-same.md")
    await page.keyboard.press("Escape")

    moving_row = page.locator('.entry-select[data-key="moving.md"]')
    await moving_row.click()
    await _open_detail_more_if_needed(page, "#delete-button")
    await detail.get_by_role("button", name="削除").click()
    delete_dialog = page.get_by_role("dialog", name="削除の確認")
    _set_entry_state(moving, "processing")
    harness.current_state.publish()
    await delete_dialog.wait_for(state="hidden")
    await playwright.async_api.expect(detail.locator("#detail-state")).to_have_text("processing")
    await playwright.async_api.expect(detail.locator("#detail-dialog-body")).to_be_focused()
    # 状態は一覧の応答で先に変わる。本文が届く前に開いた削除の確認は、届いた時にもう一度閉じる。
    # pyfltr: allow-comment(判断の理由)
    await playwright.async_api.expect(detail.locator("#detail-alert")).to_contain_text("削除操作をやり直してください")

    await _open_detail_more_if_needed(page, "#delete-button")
    await detail.get_by_role("button", name="削除").click()
    await playwright.async_api.expect(delete_dialog.locator("#delete-state")).to_have_text("processing")
    await playwright.async_api.expect(delete_dialog.locator("#force-delete-row")).to_be_visible()
    moving.unlink()
    harness.current_state.publish()
    await delete_dialog.wait_for(state="hidden")
    await detail.wait_for(state="hidden")
    await playwright.async_api.expect(page.locator("#entry-list .entry-select:focus")).to_have_count(1)


async def _following_row(page: playwright.async_api.Page, key: str) -> str:
    await page.locator(f'.entry-select[data-key="{key}"]').wait_for(state="visible")
    keys = await page.locator("#entry-list .entry-select").evaluate_all("rows => rows.map(row => row.dataset.key)")
    return f'#entry-list .entry-select[data-key="{keys[keys.index(key) + 1]}"]'


@pytest.mark.asyncio(loop_scope="session")
async def test_delete_and_sse_completion_orders_close_owned_dialogs_once(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    page = harness.page
    for filename in ("sse-first.md", "response-first.md"):
        (_entry_path(harness.root, filename)).write_text(
            "---\ntype: awi\nstate: inbox\n---\n\n削除順序の検証\n",
            encoding="utf-8",
        )
    await page.goto(harness.base_url + "/")

    detail = page.locator("#detail-dialog")
    delete_dialog = page.get_by_role("dialog", name="削除の確認")
    sse_first = page.locator('.entry-select[data-key="sse-first.md"]')
    await sse_first.click()
    await _open_detail_more_if_needed(page, "#delete-button")
    await detail.get_by_role("button", name="削除").click()
    harness.operations.arm_remove_delay()
    await delete_dialog.get_by_role("button", name="削除する").click()
    await asyncio.to_thread(harness.operations.remove_started.wait)
    try:
        harness.current_state.publish()
        await _wait_for_detail_reload_deferred(page)
        await playwright.async_api.expect(sse_first).to_have_count(0)
    finally:
        harness.operations.remove_release.set()
    await delete_dialog.wait_for(state="hidden")
    await detail.wait_for(state="hidden")
    await page.get_by_role("status").filter(has_text="削除しました").wait_for(state="visible")
    await playwright.async_api.expect(page.locator("#entry-list .entry-select").first).to_be_focused()

    response_first = page.locator('.entry-select[data-key="response-first.md"]')
    following = await _following_row(page, "response-first.md")
    await response_first.click()
    await _open_detail_more_if_needed(page, "#delete-button")
    await detail.get_by_role("button", name="削除").click()
    await delete_dialog.get_by_role("button", name="削除する").click()
    await delete_dialog.wait_for(state="hidden")
    await detail.wait_for(state="hidden")
    harness.current_state.publish()
    await playwright.async_api.expect(page.locator(following)).to_be_focused()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_external_update_recovery_survives_save_and_answer_failures(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    detail = page.locator("#detail-dialog")

    async def exercise(
        filename: str,
        mutation_pattern: str,
        submit_name: str,
        input_selector: str,
        updated_content: str,
    ) -> None:
        await page.locator(f'.entry-select[data-key="{filename}"]').click()
        if input_selector != "#answer-input":
            await detail.get_by_role("button", name="編集", exact=True).click()
        field = detail.locator(input_selector)
        user_input = "保持する回答" if input_selector == "#answer-input" else "保持する編集本文"
        await field.fill(user_input)
        started = asyncio.Event()
        release = asyncio.Event()

        async def fail_mutation(route: playwright.async_api.Route) -> None:
            if route.request.method not in {"POST", "PUT"}:
                await route.continue_()
                return
            started.set()
            await release.wait()
            await route.fulfill(
                status=500,
                content_type="application/json",
                body='{"error":"Git同期に失敗しました"}',
            )

        await page.route(mutation_pattern, fail_mutation)
        await detail.get_by_role("button", name=submit_name, exact=True).click()
        await started.wait()
        (_entry_path(harness.root, filename)).write_text(updated_content, encoding="utf-8")

        try:
            harness.current_state.publish()
            await _wait_for_detail_reload_deferred(page)
        finally:
            release.set()
        await detail.get_by_role("alert").filter(has_text="Git同期に失敗しました").wait_for(state="visible")
        recovery = "コピーして退避" if input_selector == "#edit-content" else "「前回の書きかけを戻す」を押すと戻ります"
        assert recovery in await detail.locator("#detail-alert").inner_text()
        await playwright.async_api.expect(page.locator("#operation-notice")).to_be_hidden()
        assert await field.input_value() == user_input
        await playwright.async_api.expect(detail.get_by_role("button", name=submit_name, exact=True)).to_be_disabled()
        await page.unroute(mutation_pattern, fail_mutation)
        await page.keyboard.press("Escape")
        await playwright.async_api.expect(detail).to_be_hidden()

    await exercise(
        "awi.md",
        "**/api/entries/awi.md",
        "保存",
        "#edit-content",
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n保存中の外部更新\n",
    )
    await exercise(
        "question.md",
        "**/api/entries/answer",
        "回答を保存",
        "#answer-input",
        "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nquestion_type: free-form\n---\n\n"
        "## 質問\n\n回答中の外部更新ですか？\n\n## 回答\n\n"
        "<!-- ユーザーはこの行以降に回答を追記する -->\n",
    )


@stale_screen
@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_delete_confirmation_closes_on_detail_failure_and_content_conflict(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    page = harness.page
    failure_paths = [_entry_path(harness.root, name) for name in ("dialog-failure.md", "dialog-unreadable.md")]
    conflict_path = _entry_path(harness.root, "delete-conflict.md")
    original = "---\ntype: awi\nstate: inbox\ntarget_repo: example/old\n---\n\n変更前の要約\n"
    for path in failure_paths:
        path.write_text(original, encoding="utf-8")
    conflict_path.write_text(original, encoding="utf-8")
    await page.goto(harness.base_url + "/")
    detail = page.locator("#detail-dialog")
    delete_dialog = page.get_by_role("dialog", name="削除の確認")

    changed = original.replace("example/old", "example/new").replace("変更前", "変更後").encode()
    for failure_path, updated in zip(failure_paths, (changed, b"\xff"), strict=True):
        await page.locator(f'.entry-select[data-key="{failure_path.name}"]').click()
        await _open_detail_more_if_needed(page, "#delete-button")
        await detail.get_by_role("button", name="削除").click()

        failing = _CountedRoute(lambda route: route.fulfill(status=500, json={"error": "詳細取得に失敗しました"}))
        await page.route(f"**/api/entries/{failure_path.name}", failing)
        failure_path.write_bytes(updated)
        harness.current_state.publish()
        await delete_dialog.wait_for(state="hidden")
        await _wait_read_retry(lambda failing=failing: failing.count)
        await playwright.async_api.expect(detail.locator("#update-status")).to_contain_text("WIの詳細を取得できません。")
        assert "削除操作をやり直してください" in await detail.locator("#detail-alert").inner_text()
        await playwright.async_api.expect(detail.locator("#detail-dialog-body")).to_be_focused()
        await page.unroute(f"**/api/entries/{failure_path.name}", failing)
        await page.keyboard.press("Escape")

    await page.locator('.entry-select[data-key="delete-conflict.md"]').click()
    await _open_detail_more_if_needed(page, "#delete-button")
    await detail.get_by_role("button", name="削除").click()
    conflict_path.write_text(original.replace("変更前", "確認後の外部更新"), encoding="utf-8")
    await delete_dialog.get_by_role("button", name="削除する").click()
    await delete_dialog.wait_for(state="hidden")
    await detail.get_by_role("alert").filter(has_text="削除できませんでした").wait_for(state="visible")
    assert "詳細を閉じて開き直してから削除してください" in await detail.locator("#detail-alert").inner_text()
    await playwright.async_api.expect(detail.locator("#detail-dialog-body")).to_be_focused()
    await playwright.async_api.expect(detail.get_by_role("button", name="削除")).to_be_disabled()
    await playwright.async_api.expect(detail.get_by_role("button", name="編集")).to_be_disabled()
    assert conflict_path.exists()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("external_change", [pytest.param("delete", marks=stale_screen), "move"])
async def test_selecting_deleted_entry_refreshes_list_without_error(
    browser_harness: _BrowserHarness,
    external_change: str,
) -> None:
    harness = browser_harness
    page = harness.page
    path = _entry_path(harness.root, "stale.md")
    path.write_text("---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n外部で変わる本文\n", encoding="utf-8")
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    stale_row = page.locator('.entry-select[data-key="stale.md"]')
    await stale_row.wait_for(state="visible")

    if external_change == "delete":
        path.unlink()
    else:
        _set_entry_state(path, "processing")
    await stale_row.click()

    notice = page.locator("#operation-notice")
    detail = page.locator("#detail-dialog")
    if external_change == "delete":
        await playwright.async_api.expect(page.locator("#operation-notice-message")).to_have_text(
            "stale.mdは削除されたため表示できません。"
        )
        await playwright.async_api.expect(notice).to_have_attribute("data-error", "false")
        await playwright.async_api.expect(detail).to_be_hidden()
        await playwright.async_api.expect(page.locator('.entry-select[data-key="stale.md"]')).to_have_count(0)
    else:
        await playwright.async_api.expect(detail).to_be_visible()
        await playwright.async_api.expect(detail.locator("#detail-state")).to_have_attribute("data-state", "processing")
        await playwright.async_api.expect(notice).to_be_hidden()
        await playwright.async_api.expect(
            page.locator('.entry-row:has(.entry-select[data-key="stale.md"]) .state-badge')
        ).to_have_text("processing")


@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_focus_recovers_change_without_sse_event(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator('.entry-select[data-key="awi.md"]').wait_for(state="visible")
    (_entry_path(harness.root, "missed.md")).write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n切断中の変更\n", encoding="utf-8"
    )
    await page.evaluate("window.dispatchEvent(new Event('focus'))")
    await page.locator('.entry-select[data-key="missed.md"]').wait_for(state="visible")
    await playwright.async_api.expect(page.locator("#connection-status")).to_be_hidden()
