import asyncio

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_layout_support import measure, measured_box
from agent_toolkit._testing.serve_browser_support import (
    _at_viewport,
    _BrowserHarness,
    _observe_screen_requests,
    _wait_connected,
    _wait_screen_requests_consumed,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import (
    _AGENT_AWI,
    _entry_path,
    _Held,
    _open,
    _open_detail_more_if_needed,
    _release_save_when_waiting,
    _set_entry_state,
    _start_input,
    _wait_and_close_operation_notice,
)

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.asyncio(loop_scope="session")
async def test_comment_and_decision_fields_grow_to_fit_six_lines(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    detail = page.locator("#detail-dialog")
    expect = playwright.async_api.expect
    await page.goto(browser_harness.base_url + "/?filename=awi.md")
    for action in ("user-comment", "adopt", "reject"):
        await _open_detail_more_if_needed(page, f"#{action}-button")
        await detail.locator(f"#{action}-button").click()
        field = detail.get_by_role("textbox")
        await expect(field).to_be_focused()
        await field.fill("一\n二\n三\n四\n五\n六")
        for width, height in ((1280, 800), (320, 640)):
            async with _at_viewport(page, width, height):
                visible, content = await measure(field, "e => [e.clientHeight, e.scrollHeight]")
                assert visible == content
        if action == "user-comment":
            await field.fill("コメント\n" * 50)
            await field.press("Tab")
            await expect(detail.get_by_role("button", name="キャンセル")).to_be_focused()
            await page.keyboard.press("Tab")
            save = detail.get_by_role("button", name="コメントを保存")
            await expect(save).to_be_focused()
            await expect(save).to_be_in_viewport()
        await detail.get_by_role("button", name="キャンセル").click()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_user_comment_keeps_item_heading_and_save_by_input(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "awi.md")
    title = "コメントの配置と本文の読みやすさを確認する項目"
    path.write_text(
        f"---\ntype: awi\nstate: inbox\nsource: session-review\n---\n\n# {title}\n\n"
        + "## 本来の節\n\n"
        + "隔離した作業項目の本文。\n\n" * 30,
        encoding="utf-8",
    )
    await page.route(
        "**/api/entries/user-comment",
        lambda route: route.fulfill(status=403, json={"error": "コメントを保存できません"}),
    )
    for width in [1366, 390]:
        async with _at_viewport(page, width, 760):
            await page.goto(browser_harness.base_url + "/")
            await page.locator('.entry-select[data-key="awi.md"]').click()
            detail = page.get_by_role("dialog", name="awi.md inbox", exact=True)
            heading = detail.get_by_role("heading", name="awi.md inbox", exact=True)
            expect = playwright.async_api.expect
            await expect(heading).to_have_count(1)
            await expect(detail.get_by_role("heading", name=title, exact=True)).to_be_visible()
            await expect(detail.get_by_role("heading", name="本文", exact=True)).to_have_count(0)
            await expect(detail.get_by_role("heading", name="本来の節", exact=True)).to_be_in_viewport()
            edges = await measure(
                detail,
                """dialog => {
                  const content = dialog.querySelector("#detail-content"), style = getComputedStyle(content);
                  const body = content.getBoundingClientRect();
                  const metadata = dialog.querySelector("#detail-metadata").getBoundingClientRect();
                  return [
                    [body.left + parseFloat(style.paddingLeft), body.right - parseFloat(style.paddingRight)],
                    [metadata.left, metadata.right],
                  ];
                }""",
            )
            assert edges[0] == pytest.approx(edges[1], abs=1)
            await detail.get_by_role("button", name="ユーザーコメント", exact=True).click()
            comment = detail.get_by_role("textbox", name="ユーザーコメント")
            save = detail.get_by_role("button", name="コメントを保存")
            await expect(heading.locator("#detail-filename")).to_be_in_viewport()
            await expect(comment).to_be_focused()
            await expect(save).to_be_in_viewport()
            input_box = await measured_box(comment)
            save_box = await measured_box(save)
            assert input_box is not None and save_box is not None
            assert input_box["y"] + input_box["height"] <= save_box["y"]
            assert input_box["x"] + input_box["width"] == pytest.approx(save_box["x"] + save_box["width"], abs=1)
            await comment.fill("未保存のコメント")
            await save.click()
            await expect(detail.locator("#detail-alert")).to_contain_text("コメントを保存できません")
            await detail.get_by_role("button", name="キャンセル").click()
            await expect(comment).to_be_hidden()
            await expect(detail.locator("#detail-alert")).to_be_hidden()
            await expect(detail.get_by_role("button", name="ユーザーコメント", exact=True)).to_be_focused()
            assert "未保存のコメント" not in path.read_text(encoding="utf-8")


@routed_responses
@pytest.mark.cpu_limit(4.0, reason="保存のボタンが隠れやすい本文の長さを、2つの画面の大きさで順に開く")
@pytest.mark.parametrize(("width", "height", "lengths"), [(1280, 800, range(6, 11)), (320, 640, range(1, 6))])
@pytest.mark.asyncio(loop_scope="session")
async def test_user_comment_save_button_stays_visible(
    browser_harness: _BrowserHarness, width: int, height: int, lengths: range
) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    detail = page.locator("#detail-dialog")
    comment = detail.locator("#user-comment-input")
    save = detail.get_by_role("button", name="コメントを保存")
    await page.route(
        "**/api/entries/user-comment",
        lambda route: route.fulfill(status=500, json={"error": "コメントを保存できません"}),
    )
    async with _at_viewport(page, width, height):
        for length in lengths:
            name = f"length-{length}.md"
            _entry_path(browser_harness.root, name).write_text(
                "---\ntype: awi\nstate: inbox\nsource: session-review\n---\n\n" + "隔離した段落。\n\n" * length,
                encoding="utf-8",
            )
            await page.goto(f"{browser_harness.base_url}/?filename={name}")
            await detail.locator("#user-comment-button").click()
            await expect(save).to_be_in_viewport(ratio=0.95)
            await comment.press_sequentially("一\n二\n三\n四")
            await expect(save).to_be_in_viewport(ratio=0.95)
        await save.click()
        await expect(detail.locator("#detail-alert")).to_contain_text("コメントを保存できません")
        await expect(comment).to_be_focused()
        await expect(save).to_be_in_viewport(ratio=0.95)


@pytest.mark.asyncio(loop_scope="session")
async def test_user_comment_ui_empty_save_removes_section(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    path = _entry_path(harness.root, "awi.md")
    kept = "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\nsource: session-review\n---\n\n通常本文\n"
    path.write_text(kept + "\n## ユーザーコメント\n\n削除対象のコメント\n", encoding="utf-8")
    await page.goto(harness.base_url + "/")
    detail = page.locator("#detail-dialog")

    await page.locator('.entry-select[data-key="awi.md"]').click()
    await detail.wait_for(state="visible")
    await playwright.async_api.expect(detail).to_contain_text("削除対象のコメント")
    await detail.get_by_role("button", name="ユーザーコメント", exact=True).click()
    comment_input = detail.locator("#user-comment-input")
    await playwright.async_api.expect(comment_input).to_have_value("削除対象のコメント")
    await playwright.async_api.expect(detail.locator("#user-comment-input-hint")).to_be_visible()
    await playwright.async_api.expect(comment_input).to_have_accessible_description(
        "空にして保存すると、ユーザーコメント節を削除する。"
    )
    await comment_input.fill("")
    await detail.get_by_role("button", name="コメントを保存").click()
    await _wait_and_close_operation_notice(page, "ユーザーコメントを削除しました")
    await playwright.async_api.expect(detail).to_be_hidden()
    assert path.read_text(encoding="utf-8") == kept

    await page.locator('.entry-select[data-key="awi.md"]').click()
    await detail.wait_for(state="visible")
    await playwright.async_api.expect(detail).not_to_contain_text("削除対象のコメント")
    await detail.get_by_role("button", name="ユーザーコメント", exact=True).click()
    await playwright.async_api.expect(comment_input).to_have_value("")
    await playwright.async_api.expect(detail.locator("#user-comment-input-hint")).to_be_hidden()
    await playwright.async_api.expect(comment_input).to_have_accessible_description("")
    await detail.get_by_role("button", name="コメントを保存").click()
    await _wait_and_close_operation_notice(page, "ユーザーコメントが無いため、変更していません")
    assert path.read_text(encoding="utf-8") == kept


@pytest.mark.asyncio(loop_scope="session")
async def test_user_comment_ui_appends_replaces_and_recovers_from_external_updates(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    page = harness.page
    path = _entry_path(harness.root, "awi.md")
    original = "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\nsource: session-review\n---\n\n通常本文\n"
    path.write_text(original, encoding="utf-8")
    await page.goto(harness.base_url + "/")
    detail = page.locator("#detail-dialog")

    await page.locator('.entry-select[data-key="empty.md"]').click()
    await playwright.async_api.expect(detail).to_be_visible()
    await playwright.async_api.expect(detail.locator("#user-comment-button")).to_be_visible()
    await page.keyboard.press("Escape")
    await playwright.async_api.expect(detail).to_be_hidden()

    await page.locator('.entry-select[data-key="awi.md"]').click()
    comment_button = detail.get_by_role("button", name="ユーザーコメント", exact=True)
    await playwright.async_api.expect(comment_button).to_be_visible()
    await comment_button.click()
    comment_input = detail.locator("#user-comment-input")
    await playwright.async_api.expect(comment_input).to_be_focused()
    await playwright.async_api.expect(comment_input).to_have_value("")
    await page.set_viewport_size({"width": 390, "height": 700})
    input_box = await measured_box(comment_input)
    assert input_box is not None
    assert input_box["x"] >= 0
    assert input_box["x"] + input_box["width"] <= 390

    await comment_input.fill("最初のコメント")
    async with page.expect_request("**/api/entries/user-comment") as first_request_info:
        await detail.get_by_role("button", name="コメントを保存").click()
    first_payload = (await first_request_info.value).post_data_json
    assert first_payload == {
        "state": "inbox",
        "filename": "awi.md",
        "comment": "最初のコメント",
        "expected_content": original,
    }
    await _wait_and_close_operation_notice(page, "ユーザーコメントを保存しました")
    assert path.read_text(encoding="utf-8") == original + "\n## ユーザーコメント\n\n最初のコメント\n"
    await playwright.async_api.expect(detail).to_be_hidden()

    await page.locator('.entry-select[data-key="awi.md"]').click()
    await detail.wait_for(state="visible")
    await detail.locator("#detail-more > summary").click()
    comment_button = detail.get_by_role("button", name="ユーザーコメント", exact=True)
    await comment_button.click()
    await playwright.async_api.expect(comment_input).to_have_value("最初のコメント")
    await comment_input.fill("置換後のコメント")
    harness.operations.arm_user_comment_delay()
    await page.evaluate(
        "document.getElementById('save-user-comment-button').click(); "
        "document.getElementById('save-user-comment-button').click()"
    )
    await asyncio.to_thread(harness.operations.user_comment_started.wait)
    await playwright.async_api.expect(comment_input).to_be_disabled()
    await playwright.async_api.expect(detail.locator("#save-user-comment-button")).to_be_disabled()
    assert harness.operations.user_comment_calls == 2
    await _release_save_when_waiting(page, harness.operations.user_comment_release)
    await _wait_and_close_operation_notice(page, "ユーザーコメントを保存しました")
    await playwright.async_api.expect(detail).to_be_hidden()
    saved = path.read_text(encoding="utf-8")
    assert saved == original + "\n## ユーザーコメント\n\n置換後のコメント\n"

    await page.locator('.entry-select[data-key="awi.md"]').click()
    await detail.wait_for(state="visible")
    await detail.locator("#detail-more > summary").click()
    comment_button = detail.get_by_role("button", name="ユーザーコメント", exact=True)
    await comment_button.click()
    await comment_input.fill("SSE中も保持する入力")
    path.write_text(saved.replace("通常本文", "SSE外部更新本文"), encoding="utf-8")
    harness.current_state.publish()
    await detail.get_by_role("alert").filter(has_text="最新の内容を表示しました").wait_for(state="visible")
    await playwright.async_api.expect(comment_input).to_have_value("SSE中も保持する入力")
    await playwright.async_api.expect(comment_input).to_be_focused()
    await playwright.async_api.expect(detail.locator("#save-user-comment-button")).to_be_enabled()

    latest = path.read_text(encoding="utf-8").replace("SSE外部更新本文", "競合後の最新本文")
    await comment_input.fill("競合後も保持する入力")
    await playwright.async_api.expect(detail.locator("#save-user-comment-button")).to_be_enabled()
    path.write_text(latest, encoding="utf-8")
    await page.evaluate("document.getElementById('save-user-comment-button').click()")
    await (
        detail.get_by_role("alert")
        .filter(has_text="もう一度操作してください。書いた内容は残っています。")
        .wait_for(state="visible")
    )
    await playwright.async_api.expect(comment_input).to_have_value("競合後も保持する入力")
    await playwright.async_api.expect(comment_input).to_be_focused()
    assert path.read_text(encoding="utf-8") == latest
    harness.operations.arm_user_comment_delay()
    async with page.expect_request("**/api/entries/user-comment") as retry_request_info:
        await detail.get_by_role("button", name="コメントを保存").click()
    retry_payload = (await retry_request_info.value).post_data_json
    assert isinstance(retry_payload, dict)
    assert retry_payload["expected_content"] == latest
    await asyncio.to_thread(harness.operations.user_comment_started.wait)
    await _release_save_when_waiting(page, harness.operations.user_comment_release)
    await _wait_and_close_operation_notice(page, "ユーザーコメントを保存しました")
    await playwright.async_api.expect(detail).to_be_hidden()
    assert "競合後も保持する入力" in path.read_text(encoding="utf-8")
    assert harness.operations.user_comment_calls == 4


@pytest.mark.asyncio(loop_scope="session")
async def test_user_comment_ui_keeps_input_when_sse_moves_entry_to_processing(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    page = harness.page
    path = _entry_path(harness.root, "awi.md")
    path.write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\nsource: session-review\n---\n\n通常本文\n",
        encoding="utf-8",
    )
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = page.locator("#detail-dialog")
    await page.locator('.entry-select[data-key="awi.md"]').click()
    await detail.get_by_role("button", name="ユーザーコメント", exact=True).click()
    comment_input = detail.locator("#user-comment-input")
    await comment_input.fill("processing移動後も保持する入力")
    cancel = detail.locator("#cancel-detail-comment-button")
    position = await measured_box(cancel)
    assert position is not None

    _set_entry_state(path, "processing")
    harness.current_state.publish()

    await detail.get_by_role("alert").filter(has_text="processingへ移動したため").wait_for(state="visible")
    await playwright.async_api.expect(detail).to_be_visible()
    await playwright.async_api.expect(comment_input).to_have_value("processing移動後も保持する入力")
    assert await measured_box(cancel) == position
    await playwright.async_api.expect(comment_input).to_be_focused()
    await playwright.async_api.expect(detail.locator("#save-user-comment-button")).to_be_disabled()


@pytest.mark.asyncio(loop_scope="session")
async def test_external_comment_change_blocks_overwriting_it(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "awi.md")
    original = (
        "---\ntype: awi\nstate: inbox\nsource: session-review\n---\n\n# 設定の保存\n\n## ユーザーコメント\n\n最初のコメント\n"
    )
    for width, height in ((1280, 720), (320, 640), (390, 640)):
        async with _at_viewport(page, width, height):
            path.write_text(original, encoding="utf-8")
            await page.goto(browser_harness.base_url + "/?filename=awi.md")
            await _wait_connected(page)
            await _open_detail_more_if_needed(page, "#user-comment-button")
            await page.locator("#user-comment-button").press("Enter")
            field = page.locator("#user-comment-input")
            await field.fill("手元の入力")
            detail = page.locator("#detail-dialog")
            before = await measured_box(detail)
            assert before is not None
            latest = original.replace("最初のコメント", "別端末のコメント")
            path.write_text(latest, encoding="utf-8")
            browser_harness.current_state.publish()
            await playwright.async_api.expect(page.locator("#detail-alert")).to_contain_text("詳細を開き直して")
            await playwright.async_api.expect(field).to_have_value("手元の入力")
            assert await measured_box(detail) == before
            assert await detail.get_attribute("data-stable-height") is not None
            await playwright.async_api.expect(page.locator("#save-user-comment-button")).to_be_disabled()
            assert path.read_text(encoding="utf-8") == latest
            cancel = page.locator("#cancel-detail-comment-button")
            await playwright.async_api.expect(field).to_be_focused()
            await playwright.async_api.expect(field).to_be_in_viewport(ratio=0.95)
            await playwright.async_api.expect(cancel).to_be_in_viewport(ratio=0.95)
            await cancel.press("Enter")
            assert await detail.get_attribute("data-stable-height") is None


@routed_responses
@pytest.mark.parametrize(
    ("read_arrives", "by_folder"),
    [("without_save", True), ("during_save", True), ("after_refusal", True), ("during_save", False), ("after_refusal", False)],
    ids=["without_save", "during_save", "after_refusal", "during_save-state_line", "after_refusal-state_line"],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_comment_uses_the_state_read_with_the_detail(
    browser_harness: _BrowserHarness, read_arrives: str, by_folder: bool
) -> None:
    harness, page = browser_harness, browser_harness.page
    expect = playwright.async_api.expect
    path = harness.root / "inbox" / "target.md" if by_folder else _entry_path(harness.root, "target.md")
    moved = harness.root / "processing" / path.name if by_folder else path
    for folder in (path.parent, moved.parent):
        folder.mkdir(parents=True, exist_ok=True)
    content = _AGENT_AWI.replace("state: inbox\n", "") if by_folder else _AGENT_AWI
    path.write_text(content, encoding="utf-8")
    await _observe_screen_requests(page, "/api/entries/target.md")
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, path.name)
    field = await _start_input(page, "comment")
    await _wait_screen_requests_consumed(page, ("wi",))
    save = detail.locator("#save-user-comment-button")
    latest, refusal = _Held("GET"), _Held("POST")
    await page.route("**/api/entries/target.md", latest)
    await page.route("**/api/entries/user-comment", refusal)
    if by_folder:
        path.rename(moved)
    else:
        _set_entry_state(path, "processing")
    content_after = moved.read_text(encoding="utf-8")
    harness.current_state.publish()
    try:
        await expect(page.locator('.entry-row:has([data-key="target.md"])')).to_contain_text("processing")
        await latest.started.wait()
        await expect(detail.locator("#detail-state")).to_have_text("inbox")
        if read_arrives != "without_save":
            async with page.expect_request("**/api/entries/user-comment") as request:
                await save.click()
            payload = (await request.value).post_data_json
            assert isinstance(payload, dict)
            assert payload["state"] == "inbox"
            assert payload["expected_content"] == content
            await refusal.started.wait()
            if read_arrives == "during_save":
                latest.release.set()
                await _wait_screen_requests_consumed(page, ("wi",))
            else:
                refusal.release.set()
                refused = await (await request.value).response()
                assert refused is not None
                await refused.finished()
    finally:
        latest.release.set()
        refusal.release.set()
    await expect(detail.locator("#detail-state")).to_have_text("processing")
    await expect(field).to_have_value("書いている途中の文")
    if read_arrives != "without_save":
        await expect(detail.locator("#detail-alert")).to_have_text(
            "processingへ移動したためユーザーコメントを保存できませんでした。入力は残っています。必要なら控えてください。"
        )
    await expect(save).to_be_disabled()
    assert moved.read_text(encoding="utf-8") == content_after
