import functools
import os
import urllib.parse

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import wi_operations
from agent_toolkit._atk.wi import entries as wi_entries
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _BrowserHarness,
    _fetch_json,
    _open_filters,
    _wait_connected,
)
from agent_toolkit._testing.serve_browser_wi_support import (
    _POST_APPROVAL_UWI,
    _entry_path,
    _open_detail_more_if_needed,
    _restore_draft,
    _set_entry_state,
)
from agent_toolkit._testing.serve_support import _disable_wi_git

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.asyncio(loop_scope="session")
async def test_effect_check_uses_generic_metadata_display(browser_harness: _BrowserHarness) -> None:
    path = _entry_path(browser_harness.root, "effect.md")
    path.write_text(
        "---\ntype: awi\nstate: adopted\neffect_check: confirmed\nconfirmation: required\n"
        "target_repo: example/repo\nsource: agent\nvalues: [one, {enabled: yes}]\n---\n\n本文\n",
        encoding="utf-8",
    )
    os.utime(path, (0, 0))
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/?filename=" + path.name)
    dialog = page.locator("#detail-dialog")
    await playwright.async_api.expect(dialog).to_be_visible()
    await playwright.async_api.expect(dialog.locator("#detail-state")).to_have_text("adopted")
    await playwright.async_api.expect(dialog.locator("#detail-metadata").get_by_text("状態", exact=True)).to_have_count(0)
    await playwright.async_api.expect(dialog.locator("#detail-metadata dt").filter(has_text="effect_check")).to_have_count(1)
    await playwright.async_api.expect(dialog.locator("#detail-metadata dd").filter(has_text="confirmed")).to_have_count(1)
    await playwright.async_api.expect(dialog.locator("#detail-metadata dt")).to_have_text(
        ["effect_check", "confirmation", "target_repo", "source", "values", "updated_at"]
    )
    assert await dialog.locator("#detail-metadata dd").all_text_contents() == [
        "confirmed",
        "required",
        "repo",
        "agent",
        '[\n  "one",\n  {\n    "enabled": "yes"\n  }\n]',
        "1970-01-01T09:00:00+09:00",
    ]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("choice", "addition", "saved_state"),
    [
        ("その対応で問題無い", "", "adopted"),
        ("問題がある", "\n是正してください。", "inbox"),
        ("その対応で問題無い", "\n追加の確認があります。", "inbox"),
    ],
)
async def test_post_approval_fixed_choices_show_saved_state(
    browser_harness: _BrowserHarness, choice: str, addition: str, saved_state: str
) -> None:
    harness = browser_harness
    await harness.page.set_viewport_size({"width": 360 if addition else 1280, "height": 820})
    await harness.page.add_init_script("""window.resizeErrors = [];
      window.addEventListener('error', event => {
        if (event.message.includes('ResizeObserver')) window.resizeErrors.push(event.message);
      });""")
    filename = "post-approval.md"
    (_entry_path(harness.root, filename)).write_text(
        "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nquestion_type: post-approval\n---\n\n"
        "## 質問\n\n実施した対応で問題ありませんか？\n\n## 回答\n\n"
        "<!-- ユーザーはこの行以降に回答を追記する -->\n",
        encoding="utf-8",
    )
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    detail = page.locator("#detail-dialog")
    await playwright.async_api.expect(detail.locator("#detail-content")).not_to_contain_text(
        "ユーザーはこの行以降に回答を追記する"
    )
    await playwright.async_api.expect(detail.get_by_role("button", name="問題がある", exact=True)).to_be_visible()
    await detail.get_by_role("button", name=choice, exact=True).click()
    await playwright.async_api.expect(detail.locator("#answer-input")).to_have_value(choice)
    if addition:
        await detail.locator("#answer-input").fill(choice + addition)
    await detail.get_by_role("button", name="回答を保存").click()
    message = "採用済みへ移しました。" if saved_state == "adopted" else "へ回答しました。"
    await playwright.async_api.expect(page.get_by_role("status").filter(has_text=message)).to_be_visible()
    assert wi_entries.entry_state_of(_entry_path(harness.root, filename)) == saved_state
    saved = (_entry_path(harness.root, filename)).read_text(encoding="utf-8")
    assert "<!-- ユーザーはこの行以降に回答を追記する -->" in saved
    assert choice + addition in saved
    await playwright.async_api.expect(detail.locator("#detail-state")).to_have_attribute("data-state", saved_state)
    await playwright.async_api.expect(detail.locator("#answer-panel")).to_be_visible(visible=saved_state == "inbox")
    await playwright.async_api.expect(detail.locator("#detail-content")).to_contain_text(choice + addition)
    await page.keyboard.press("Escape")
    await playwright.async_api.expect(detail).to_be_hidden()
    last = page.locator("#entry-list .entry-select").last
    await last.scroll_into_view_if_needed()
    await page.locator("#screen-wi .wi-screen-scroll").evaluate("e => { e.scrollTop = e.scrollHeight; }")
    await playwright.async_api.expect(last).to_be_in_viewport()
    assert await measure(
        last,
        """e => {
      const rect = e.getBoundingClientRect();
      return e.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
    }""",
    )
    await page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done())))")
    assert await page.evaluate("window.resizeErrors") == []
    if saved_state == "inbox":
        await page.locator(f'.entry-select[data-key="{filename}"]').click()
        answered = detail.locator('.metadata-item:has(dt:text-is("answered")) > dd')
        await playwright.async_api.expect(answered).to_have_text("true")
        await playwright.async_api.expect(detail.locator("#detail-content")).to_contain_text(choice + addition)
        await playwright.async_api.expect(detail.locator("#detail-content")).not_to_contain_text(
            "ユーザーはこの行以降に回答を追記する"
        )


@pytest.mark.asyncio(loop_scope="session")
async def test_one_choice_uwi_can_be_answered_then_adopted(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    filename = "one-choice.md"
    (_entry_path(harness.root, filename)).write_text(
        "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nquestion_type: choice\n"
        "choices: 問題がある（是正内容をこの欄へ書いてください）\n---\n\n"
        "## 質問\n\n問題はありますか？\n\n## 回答\n\n<!-- ユーザーはこの行以降に回答を追記する -->\n",
        encoding="utf-8",
    )
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    detail = page.locator("#detail-dialog")
    await detail.get_by_role("button", name="問題がある（是正内容をこの欄へ書いてください）").click()
    await detail.locator("#answer-input").fill("問題がある。是正内容を確認しました。")
    await detail.get_by_role("button", name="回答を保存").click()
    await page.get_by_role("status").filter(has_text="回答しました").wait_for(state="visible")
    answered = detail.locator('.metadata-item:has(dt:text-is("answered")) > dd')
    await playwright.async_api.expect(answered).to_have_text("true")
    await playwright.async_api.expect(detail.locator("#decision-panel")).to_be_hidden()
    await detail.locator("#detail-more summary").click()
    await detail.get_by_role("button", name="採用", exact=True).click()
    note = detail.get_by_label("メモ（任意）")
    await playwright.async_api.expect(note).to_be_focused()
    await playwright.async_api.expect(detail.get_by_role("button", name="保留", exact=True)).to_be_hidden()
    await note.fill("回答どおり採用する")
    await detail.get_by_role("button", name="採用を確定").click()
    await page.get_by_role("status").filter(has_text="採用しました").wait_for(state="visible")
    assert harness.operations.last_transition == ("adopt", [filename], "回答どおり採用する")
    assert wi_entries.entry_state_of(_entry_path(harness.root, filename)) == "adopted"


@pytest.mark.asyncio(loop_scope="session")
async def test_answer_change_terminal_edit_and_identifier_surfaces(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    question_path = _entry_path(harness.root, "question.md")
    question_path.write_text(question_path.read_text(encoding="utf-8") + "既存回答\n", encoding="utf-8")
    await page.goto(harness.base_url + "/")
    await _open_filters(page)

    question_row = page.locator('.entry-select[data-key="question.md"]')
    await question_row.click()
    detail = page.locator("#detail-dialog")

    await playwright.async_api.expect(detail.locator("#detail-state")).to_have_text("answered")
    await playwright.async_api.expect(detail.locator("#answer-input")).to_have_value("既存回答")
    await page.keyboard.press("Escape")

    await page.locator("#state-filter").select_option("all")
    await page.locator('.entry-select[data-key="adopted.md"]').click()
    await playwright.async_api.expect(detail.locator("#detail-state")).to_have_text("adopted")
    await detail.locator("#edit-button").click()
    editor = detail.locator("#edit-content")
    original = await editor.input_value()
    await editor.fill(original + "\n終了後の追記\n")
    await detail.locator("#save-entry-button").click()
    await playwright.async_api.expect(detail).to_be_hidden()
    await page.locator('.entry-select[data-key="adopted.md"]').click()
    await playwright.async_api.expect(detail.locator("#detail-state")).to_have_text("adopted")
    assert "終了後の追記" in _entry_path(harness.root, "adopted.md").read_text(encoding="utf-8")
    await playwright.async_api.expect(detail.locator("#answer-panel")).to_be_hidden()
    await _open_detail_more_if_needed(page, "#delete-button")
    await playwright.async_api.expect(detail.locator("#delete-button")).to_be_visible()
    await playwright.async_api.expect(detail.locator("#hold-button")).to_be_visible()
    await playwright.async_api.expect(detail.locator("#return-to-inbox-button")).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_hold_and_rejected_details_offer_recovery_operations(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    _entry_path(harness.root, "held-awi.md").write_text(
        "---\ntype: awi\nstate: hold\ntarget_repo: held/repo\nsource: session-review\n---\n\n保留中の本文\n",
        encoding="utf-8",
    )
    _entry_path(harness.root, "held-question.md").write_text(
        "---\ntype: uwi\nstate: hold\ntarget_repo: held/repo\nquestion_type: free-form\n---\n\n"
        "## 質問\n\n保留中の質問\n\n## 回答\n\n"
        "<!-- ユーザーはこの行以降に回答を追記する -->\n",
        encoding="utf-8",
    )
    working = _entry_path(harness.root, "working-awi.md")
    working.write_text(
        "---\ntype: awi\nstate: processing\ntarget_repo: held/repo\nsource: session-review\n---\n\n処理中の本文\n",
        encoding="utf-8",
    )
    await page.goto(browser_harness.base_url + "/")
    await _open_filters(page)
    await page.locator("#state-filter").select_option("all")
    detail = page.locator("#detail-dialog")

    await page.locator('.entry-select[data-key="held-awi.md"]').click()
    await _open_detail_more_if_needed(page, "#unhold-button")
    for button_name in ("編集", "採用", "却下", "保留を解除", "削除"):
        await playwright.async_api.expect(detail.get_by_role("button", name=button_name, exact=True)).to_be_visible()
    await playwright.async_api.expect(detail.locator("#user-comment-button")).to_be_visible()
    await playwright.async_api.expect(detail.locator("#return-to-inbox-button")).to_be_hidden()
    await page.keyboard.press("Escape")

    await page.locator('.entry-select[data-key="held-question.md"]').click()
    await playwright.async_api.expect(detail.locator("#answer-panel")).to_be_visible()
    await playwright.async_api.expect(detail.get_by_role("button", name="採用", exact=True)).to_be_hidden()
    await detail.locator("#detail-more summary").click()
    await playwright.async_api.expect(detail.get_by_role("button", name="採用", exact=True)).to_be_visible()
    await playwright.async_api.expect(detail.locator("#reject-button")).to_be_hidden()
    await page.keyboard.press("Escape")

    await page.locator('.entry-select[data-key="rejected.md"]').click()
    await _open_detail_more_if_needed(page, "#return-to-inbox-button")
    await playwright.async_api.expect(detail.get_by_role("button", name="inboxへ戻す", exact=True)).to_be_visible()
    await playwright.async_api.expect(detail.locator("#hold-button")).to_be_visible()
    for hidden in ("adopt", "reject", "unhold"):
        await playwright.async_api.expect(detail.locator(f"#{hidden}-button")).to_be_hidden()
    await page.keyboard.press("Escape")

    held = _entry_path(harness.root, "held-awi.md")
    for path, action, state in ((working, "adopt", "adopted"), (held, "reject", "rejected")):
        await page.locator(f'.entry-select[data-key="{path.name}"]').click()
        await _open_detail_more_if_needed(page, "#unhold-button")
        await playwright.async_api.expect(detail.locator("#unhold-button")).to_be_visible(visible=path == held)
        await detail.locator(f"#{action}-button").click()
        await detail.locator(f"#confirm-{action}-button").click()
        await playwright.async_api.expect(detail).to_be_hidden()
        assert wi_entries.entry_state_of(path) == state


@pytest.mark.asyncio(loop_scope="session")
async def test_terminal_work_items_reopen_and_hold_through_browser(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    delete_paths = {}
    for state in ("adopted", "rejected"):
        path = _entry_path(harness.root, f"delete-{state}.md")
        path.write_text(
            f"---\ntype: awi\nstate: {state}\ntarget_repo: example/repo\n---\n\n{state}の削除対象\n", encoding="utf-8"
        )
        delete_paths[state] = path
    await page.goto(harness.base_url + "/")
    await _open_filters(page)
    await page.locator("#state-filter").select_option("all")

    await page.locator('.entry-select[data-key="adopted.md"]').click()
    await _open_detail_more_if_needed(page, "#hold-button")
    await page.locator("#hold-button").click()
    await playwright.async_api.expect(page.locator("#detail-dialog")).to_be_hidden()
    await page.locator('.entry-select[data-key="adopted.md"]').wait_for(state="visible")

    await page.locator('.entry-select[data-key="rejected.md"]').click()
    await _open_detail_more_if_needed(page, "#return-to-inbox-button")
    await page.locator("#return-to-inbox-button").click()
    await playwright.async_api.expect(page.locator("#detail-dialog")).to_be_hidden()
    await page.locator('.entry-select[data-key="rejected.md"]').wait_for(state="visible")

    detail = page.locator("#detail-dialog")
    delete_dialog = page.get_by_role("dialog", name="削除の確認")
    for state, path in delete_paths.items():
        row = page.locator(f'.entry-select[data-key="{path.name}"]')
        await row.click()
        await _open_detail_more_if_needed(page, "#delete-button")
        await detail.get_by_role("button", name="削除", exact=True).click()
        await playwright.async_api.expect(delete_dialog.locator("#delete-state")).to_have_attribute("data-state", state)
        async with page.expect_request("**/api/entries/remove") as request_info:
            await delete_dialog.get_by_role("button", name="削除する").click()
        payload = (await request_info.value).post_data_json
        assert isinstance(payload, dict)
        assert payload["state"] == state
        await delete_dialog.wait_for(state="hidden")
        await playwright.async_api.expect(row).to_have_count(0)
        assert not path.exists()


@pytest.mark.cpu_limit(
    1.75,
    reason=(
        "初回と既知項目の属性変化を通知せず、新規の未回答UWIを通知する。実ブラウザーの観測とトレース"
        "回収が必要（CPU最大実測0.704秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_browser_notification_uses_filename_registration_identity(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.add_init_script(
        """
window.__notificationCalls = [];
class TestNotification {
  static permission = 'default';
  static async requestPermission() { TestNotification.permission = 'granted'; return 'granted'; }
}
Object.defineProperty(window, 'Notification', {configurable: true, value: TestNotification});
ServiceWorkerRegistration.prototype.showNotification = async (title, options) => {
  window.__notificationCalls.push({title, body: options.body});
};
"""
    )
    async with page.expect_response(lambda response: response.url.endswith("/api/uwi-notices")):
        await page.goto(harness.base_url + "/")
    assert await page.evaluate("window.__notificationCalls.length") == 0
    notification_button = page.get_by_role("button", name="通知を有効化")
    await notification_button.click()
    await playwright.async_api.expect(notification_button).to_be_hidden()

    async def publish_and_wait() -> None:
        async with page.expect_response(lambda response: response.url.endswith("/api/uwi-notices")):
            harness.current_state.publish()

    control_number = 0

    async def observe_no_extra_notification() -> None:
        nonlocal control_number
        control_number += 1

        control = _entry_path(harness.root, f"notification-control-{control_number}.md")
        control.write_text(new_unanswered, encoding="utf-8")
        await publish_and_wait()
        await page.wait_for_function("window.__notificationCalls.length === 2")
        assert await page.evaluate("window.__notificationCalls.pop().body") == control.name
        await page.wait_for_timeout(100)
        assert await page.evaluate("window.__notificationCalls.length") == 1
        control.unlink()
        await publish_and_wait()

    marker = "<!-- ユーザーはこの行以降に回答を追記する -->"
    new_path = _entry_path(harness.root, "new-question.md")
    new_unanswered = f"---\ntype: uwi\nstate: inbox\ntarget_repo: new/repo\n---\n\n## 質問\n\n新規\n\n## 回答\n\n{marker}\n"
    new_path.write_text(new_unanswered, encoding="utf-8")
    await publish_and_wait()
    await page.wait_for_function("window.__notificationCalls.length === 1")
    assert await page.evaluate("window.__notificationCalls") == [{"title": "新規未回答UWI", "body": "new-question.md"}]

    question_path = _entry_path(harness.root, "question.md")
    original_question = question_path.read_text(encoding="utf-8")
    question_path.write_text(original_question + "回答済み\n", encoding="utf-8")
    await publish_and_wait()
    question_path.write_text(original_question, encoding="utf-8")
    await publish_and_wait()
    question_path.write_text(original_question.replace("example/repo", "changed/repo"), encoding="utf-8")
    await publish_and_wait()

    _set_entry_state(question_path, "processing")
    await publish_and_wait()
    _set_entry_state(question_path, "inbox")
    await publish_and_wait()

    new_path.unlink()
    await publish_and_wait()
    new_path.write_text(new_unanswered, encoding="utf-8")
    await publish_and_wait()
    await observe_no_extra_notification()

    awi_path = _entry_path(harness.root, "new-awi.md")
    ordinary_awi = "---\ntype: awi\nstate: inbox\ntarget_repo: new/repo\n---\n\n# 観測待ち\n\n"
    observed_awi = ordinary_awi.replace("type: awi", "type: awi\nobserves: ordinary-awi.md")
    awi_path.write_text(observed_awi, encoding="utf-8")
    _entry_path(harness.root, "processing-observation.md").write_text(
        observed_awi.replace("state: inbox", "state: processing"), encoding="utf-8"
    )
    _entry_path(harness.root, "ordinary-awi.md").write_text(ordinary_awi, encoding="utf-8")
    _entry_path(harness.root, "new-answered.md").write_text(new_unanswered + "回答です。\n", encoding="utf-8")
    await publish_and_wait()
    await observe_no_extra_notification()
    _set_entry_state(awi_path, "processing")
    await publish_and_wait()
    await observe_no_extra_notification()


@pytest.mark.asyncio(loop_scope="session")
async def test_changed_detail_inputs_close_without_asking_and_come_back(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    detail = page.locator("#detail-dialog")

    await page.locator('.entry-select[data-key="awi.md"]').click()
    await detail.get_by_role("button", name="編集", exact=True).click()
    await page.keyboard.press("Escape")
    await playwright.async_api.expect(detail).to_be_hidden()

    for key, mode, field_id in (
        ("awi.md", "編集", "edit-content"),
        ("question.md", "回答", "answer-input"),
        ("awi.md", "ユーザーコメント", "user-comment-input"),
    ):
        await page.locator(f'.entry-select[data-key="{key}"]').click()
        if mode != "回答":
            await _open_detail_more_if_needed(page, "#user-comment-button")
            await detail.get_by_role("button", name=mode, exact=True).click()
        field = detail.locator(f"#{field_id}")
        await field.fill((await field.input_value()) + "変更")
        changed = await field.input_value()
        await page.keyboard.press("Escape")
        await playwright.async_api.expect(detail).to_be_hidden()
        await page.locator(f'.entry-select[data-key="{key}"]').click()
        if mode != "回答":
            await _open_detail_more_if_needed(page, "#user-comment-button")
            await detail.get_by_role("button", name=mode, exact=True).click()
        await playwright.async_api.expect(field).to_have_value(changed.removesuffix("変更"))
        await _restore_draft(detail)
        await playwright.async_api.expect(field).to_have_value(changed)
        await detail.locator("#detail-close-button").click()
        await playwright.async_api.expect(detail).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_url_and_selection_survive_state_change(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_wi_git(monkeypatch)
    harness = browser_harness
    monkeypatch.setattr(
        harness.operations, "transition", functools.partial(wi_operations.Operations.transition, harness.operations)
    )
    page = harness.page
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    row = page.locator('.entry-select[data-key="awi.md"]')
    await row.click()
    detail = page.locator("#detail-dialog")
    await playwright.async_api.expect(detail).to_be_visible()
    stable_url = page.url
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(stable_url).query) == {"filename": ["awi.md"]}
    status, _ = await _fetch_json(page, "/api/entries/hold", {"filenames": ["awi.md"]})
    assert status == 200
    assert wi_entries.entry_state_of(_entry_path(harness.root, "awi.md")) == "hold"
    harness.current_state.publish()
    await playwright.async_api.expect(detail.locator("#detail-state")).to_have_text("hold")
    assert page.url == stable_url
    await playwright.async_api.expect(row).to_have_attribute("aria-current", "true")
    await page.reload()
    await playwright.async_api.expect(detail.locator("#detail-filename")).to_have_text("awi.md")
    await playwright.async_api.expect(detail.locator("#detail-state")).to_have_text("hold")
    assert page.url == stable_url


@pytest.mark.asyncio(loop_scope="session")
async def test_uwi_detail_offers_answer_and_other_operations_at_once(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.set_viewport_size({"width": 1600, "height": 900})
    path = _entry_path(harness.root, "target.md")
    path.write_text(_POST_APPROVAL_UWI, encoding="utf-8")
    await page.goto(f"{harness.base_url}/?filename=target.md")
    detail = page.locator("#detail-dialog")
    await detail.wait_for(state="visible")
    await _wait_connected(page)

    footer = detail.locator("#detail-footer")
    for selector in ("#answer-input", "#save-answer-button"):
        await playwright.async_api.expect(footer.locator(selector)).to_be_visible()
    for selector in ("#adopt-button", "#edit-button", "#delete-button"):
        await playwright.async_api.expect(footer.locator(selector)).to_be_hidden()
    await playwright.async_api.expect(footer.get_by_role("textbox", name="質問への回答")).to_have_attribute(
        "placeholder", "回答を入力"
    )
    choices = footer.locator("#answer-choices button")
    assert await choices.count() >= 1
    input_box = await measured_box(footer.locator("#answer-input"))
    line_height = await measure(page.locator("#answer-input"), "element => parseFloat(getComputedStyle(element).lineHeight)")
    assert input_box is not None
    assert input_box["height"] < line_height * 2.5

    choice = (await choices.first.text_content() or "").strip()
    await choices.first.click()
    await footer.locator("#save-answer-button").click()
    await playwright.async_api.expect(detail.locator("#detail-announcement")).to_contain_text("採用済みへ移しました。")
    assert choice in path.read_text(encoding="utf-8")


@pytest.mark.asyncio(loop_scope="session")
async def test_wi_references_open_nested_readonly_dialogs(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    for filename, body in (
        (
            "parent.md",
            "depends_on: [child.md, 20261011-203736-1001.md]\n---\n\n"
            "`child.md`、旧式 WI.mdを確認、AGENTS.md、parent.md\n\n" + "親の本文\n\n" * 24,
        ),
        ("child.md", "---\n\n```text\n20261011-203736-1000.md\n```\n"),
        ("20261011-203736-1000.md", "---\n\n孫の本文\n"),
        ("旧式 WI.md", "---\n\n参照先\n"),
    ):
        _entry_path(harness.root, filename).write_text("---\ntype: awi\nstate: inbox\n" + body, encoding="utf-8")
    page = harness.page
    for width in [1280, 360]:
        async with _at_viewport(page, width, 900):
            await page.goto(harness.base_url + "/?filename=parent.md")
            detail = page.locator("#detail-dialog")
            await playwright.async_api.expect(detail.locator("#detail-content a")).to_have_count(2)
            links = detail.locator("#detail-metadata").get_by_role("link")
            await playwright.async_api.expect(links).to_have_count(2)
            await playwright.async_api.expect(detail.locator("#detail-metadata")).not_to_contain_text('["child.md"')
            await links.last.click()
            missing = page.locator(".wi-reference-dialog").first
            await playwright.async_api.expect(missing).to_contain_text("WIが見つかりません。")
            await page.keyboard.press("Escape")
            await links.first.click()
            child = page.locator(".wi-reference-dialog").first
            await playwright.async_api.expect(child.get_by_role("button")).to_have_count(3)
            await harness.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=harness.base_url)
            await child.get_by_role("button", name="ファイル名をコピー").click()
            await playwright.async_api.expect(child.locator("[data-copy-key]")).to_have_attribute("data-copied", "true")
            assert await page.evaluate("navigator.clipboard.readText()") == "child.md"
            await playwright.async_api.expect(child.get_by_role("heading", name="本文", exact=True)).to_have_count(0)
            preview_metadata = child.locator(".detail-metadata")
            await playwright.async_api.expect(preview_metadata).to_have_css("display", "grid")
            await playwright.async_api.expect(preview_metadata.get_by_text("状態", exact=True)).to_have_count(0)
            await playwright.async_api.expect(child.locator(".state-badge")).to_have_text("inbox")
            preview_values = await preview_metadata.text_content()
            parent_rect = await measured_box(detail)
            child_rect = await measured_box(child)
            assert parent_rect is not None and child_rect is not None
            assert child_rect["x"] + child_rect["width"] == pytest.approx(parent_rect["x"] + parent_rect["width"], abs=1)
            assert child_rect["y"] + child_rect["height"] == pytest.approx(parent_rect["y"] + parent_rect["height"], abs=1)
            if width == 360:
                assert (child_rect["x"], child_rect["y"]) == pytest.approx((parent_rect["x"], parent_rect["y"]), abs=1)
            else:
                assert child_rect["x"] > parent_rect["x"]
                assert child_rect["y"] > parent_rect["y"]
            grandchild_link = child.get_by_role("link", name="20261011-203736-1000.md")
            await grandchild_link.click()
            grandchild = page.locator('dialog[aria-labelledby="wi-reference-title-2"]')
            await playwright.async_api.expect(grandchild).to_have_accessible_name("20261011-203736-1000.md inbox")
            await playwright.async_api.expect(grandchild).to_contain_text("孫の本文")
            await page.keyboard.press("Escape")
            await playwright.async_api.expect(grandchild).to_have_count(0)
            await playwright.async_api.expect(grandchild_link).to_be_focused()
            await child.get_by_role("button", name="このWIを開く").click()
            await playwright.async_api.expect(detail.locator("#detail-filename")).to_have_text("child.md")
            assert await detail.locator("#detail-metadata").text_content() == preview_values


@pytest.mark.asyncio(loop_scope="session")
async def test_wi_detail_keeps_reading_space_and_discloses_secondary_actions(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    detail = page.locator("#detail-dialog")
    footer = detail.locator("#detail-footer")
    disclosure = footer.locator("summary", has_text="その他の操作")
    delete = footer.locator("#delete-button")
    for width in (360, 1280):
        async with _at_viewport(page, width, 900):
            await page.goto(browser_harness.base_url + "/?filename=awi.md")
            await expect(disclosure).to_be_visible()
            await expect(footer.locator("#adopt-button")).to_be_visible()
            await expect(footer.locator("#edit-button")).to_be_visible()
            for name in ("delete-button", "destination-select", "priority-select", "confirm-plan-input"):
                await expect(detail.locator(f"#{name}")).to_be_hidden()
            bounds = await measured_box(footer)
            assert bounds is not None and bounds["height"] <= 100
            await expect(detail.locator("#detail-content").get_by_text("編集対象の本文", exact=True)).to_be_in_viewport()

            await disclosure.focus()
            await disclosure.press("Enter")
            for name in ("destination-select", "priority-select", "confirm-plan-input"):
                await expect(footer.locator(f"#{name}")).to_be_visible()
            await delete.click()
            await page.get_by_role("dialog", name="削除の確認").get_by_role("button", name="キャンセル").click()
            await expect(delete).to_be_focused()
            await disclosure.press("Enter")
            await expect(delete).to_be_hidden()


@pytest.mark.parametrize(("dimension", "boundary"), [("width", "33rem"), ("height", "21rem")])
@pytest.mark.asyncio(loop_scope="session")
async def test_wi_reference_stops_offset_at_readable_boundary(
    browser_harness: _BrowserHarness, dimension: str, boundary: str
) -> None:
    harness = browser_harness
    for name, text in (
        ("parent.md", "# legacy child.md\n"),
        ("legacy child.md", "`grandchild.md`\n"),
        ("grandchild.md", "境界の確認\n"),
    ):
        _entry_path(harness.root, name).write_text("---\ntype: awi\nstate: inbox\n---\n\n" + text, encoding="utf-8")
    page = harness.page
    await page.set_viewport_size({"width": 1280, "height": 900})
    await page.goto(harness.base_url + "/?filename=parent.md")
    parent = page.locator("#detail-dialog")
    await playwright.async_api.expect(parent).to_be_visible()
    await parent.evaluate(
        """(element, {dimension, boundary}) => {
           element.style.width = "50rem";
           element.style.height = "30rem";
           element.style[dimension] = boundary;
        }""",
        {"dimension": dimension, "boundary": boundary},
    )
    opened_from = parent.get_by_role("link", name="legacy child.md")
    await opened_from.click()
    child = page.locator(".wi-reference-dialog").first
    parent_bounds, child_bounds = await measured_box(parent), await measured_box(child)
    assert parent_bounds is not None and child_bounds is not None
    assert child_bounds["x"] > parent_bounds["x"]
    assert child_bounds["y"] > parent_bounds["y"]
    next_link = child.get_by_role("link", name="grandchild.md")
    await next_link.click()
    last = page.locator(".wi-reference-dialog").last
    assert await measured_box(last) == child_bounds
    await page.keyboard.press("Escape")
    await playwright.async_api.expect(next_link).to_be_focused()
    await page.keyboard.press("Escape")
    await playwright.async_api.expect(opened_from).to_be_focused()


@pytest.mark.asyncio(loop_scope="session")
async def test_long_wi_references_stay_inside_the_viewport(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    names = ["long-parent.md", "long-child.md", "long-grandchild.md"]
    for name, target in zip(names, [*names[1:], ""], strict=True):
        body = f"参照 {target}\n\n" + "長い本文\n\n" * 80 + "本文の末尾\n"
        _entry_path(harness.root, name).write_text(f"---\ntype: awi\nstate: inbox\n---\n\n{body}", encoding="utf-8")
    page = harness.page
    expect = playwright.async_api.expect
    for width, height in [(1280, 976), (320, 640)]:
        async with _at_viewport(page, width, height):
            await page.goto(f"{harness.base_url}/?filename={names[0]}")
            parent = page.locator("#detail-dialog")
            shift = 16 if width == 1280 else 0
            for depth, name in enumerate(names[1:], start=1):
                await parent.get_by_role("link", name=name).click()
                child = page.locator(f'.wi-reference-dialog[data-depth="{depth}"]')
                await expect(child).to_contain_text("本文の末尾")
                before, after = await measured_box(parent), await measured_box(child)
                assert before is not None and after is not None
                assert (after["x"], after["y"]) == pytest.approx((before["x"] + shift, before["y"] + shift), abs=1)
                assert after["y"] + after["height"] == pytest.approx(before["y"] + before["height"], abs=1)
                await expect(child.locator(".detail-filename")).to_be_in_viewport(ratio=1)
                await expect(child.get_by_role("button", name="閉じる")).to_be_in_viewport(ratio=1)
                end = child.get_by_text("本文の末尾", exact=True)
                await expect(end).not_to_be_in_viewport()
                await child.locator(".dialog-body").press("End")
                await expect(end).to_be_in_viewport(ratio=1)
                parent = child


@pytest.mark.asyncio(loop_scope="session")
async def test_observation_awi_requires_condition_search(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    for state in ("inbox", "processing"):
        name = f"observation-{state}.md"
        _entry_path(browser_harness.root, name).write_text(
            f"---\ntype: awi\nstate: {state}\nobserves: awi.md\n---\n\n# 観測\n", encoding="utf-8"
        )
    await page.goto(browser_harness.base_url + "/")
    expect = playwright.async_api.expect
    await expect(page.locator('.entry-select[data-key="awi.md"]')).to_be_visible()
    for state in ("inbox", "processing"):
        await expect(page.locator(f'.entry-select[data-key="observation-{state}.md"]')).to_have_count(0)

    await _open_filters(page)
    await page.locator("#state-filter").select_option("processing")
    await expect(page.locator('.entry-select[data-key="observation-processing.md"]')).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_wi_history_starts_collapsed(browser_harness: _BrowserHarness) -> None:
    path = _entry_path(browser_harness.root, "past.md")
    path.write_text("---\ntype: awi\nstate: inbox\n---\n\n# 現在の本文\n", encoding="utf-8")
    folder = browser_harness.root / "attachments" / path.stem
    folder.mkdir(parents=True)
    (folder / "history.md").write_text(
        "<!-- atk:history:2026-12-12T08:00:00+00:00 -->\n## 追記: 見送り理由\n\n<script>危険</script>\n",
        encoding="utf-8",
    )
    page = browser_harness.page
    for width in [1280, 390]:
        async with _at_viewport(page, width, 844):
            await page.goto(browser_harness.base_url + "/?filename=" + path.name)
            content = page.locator("#detail-content")
            await playwright.async_api.expect(content.get_by_text("現在の本文")).to_be_visible()
            toggle = content.locator("summary", has_text="経緯: 1件")
            await playwright.async_api.expect(toggle).to_be_visible()
            record = content.get_by_role("heading", name="追記: 見送り理由", include_hidden=True)
            await playwright.async_api.expect(record).to_be_hidden()
            await toggle.click()
            await playwright.async_api.expect(record).to_be_visible()
            await playwright.async_api.expect(content.locator("details script")).to_have_count(0)
            await toggle.click()
            await playwright.async_api.expect(record).to_be_hidden()
