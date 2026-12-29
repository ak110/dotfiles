import asyncio
import re
import shlex
import sys
from typing import Any

import playwright.async_api
import pytest

from agent_toolkit._atk import git_sync
from agent_toolkit._atk.wi import entries as wi_entries
from agent_toolkit._testing.screen_order import counted_reads
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _open_filters,
    _wait_connected,
    assert_screen_layout,
)
from agent_toolkit._testing.serve_browser_transport import (
    SEND_ATTEMPTS,
    lose_answers,
    routed_responses,
    server_started_long_ago,
    wait_out_resends,
)
from agent_toolkit._testing.serve_browser_wi_support import (
    _DETAIL_MUTATION_CASES,
    _FREE_FORM_UWI,
    _assert_detail_notice_and_controls_reachable,
    _entry_path,
    _hold_asking,
    _open_detail_more_if_needed,
    _record_self_write_warnings,
    _restore_draft,
    _saved_mutation_commit_failure,
    _state_text,
    _wait_for_asked_answer,
    _wait_for_detail_reload_deferred,
)

pytestmark = [
    pytest.mark.browser,
]


@routed_responses
@pytest.mark.parametrize("action,label", [("adopt", "採用"), ("reject", "却下")])
@pytest.mark.asyncio(loop_scope="session")
async def test_cancel_decision_keeps_the_work_item_and_restores_focus(
    browser_harness: _BrowserHarness, action: str, label: str
) -> None:
    page = browser_harness.page
    entry = _entry_path(browser_harness.root, "cancel-decision.md")
    content = "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n# 取消対象\n"
    entry.write_text(content, encoding="utf-8")
    await page.goto(browser_harness.base_url + "/")
    await page.locator('.entry-select[data-key="cancel-decision.md"]').click()
    detail = page.locator("#detail-dialog")
    await detail.wait_for(state="visible")
    await detail.locator("#detail-more").evaluate("node => node.open = true")
    start_decision = detail.locator(f"#{action}-button")
    expect = playwright.async_api.expect
    await expect(detail.locator("#decision-panel")).to_be_hidden()
    await start_decision.click()
    await expect(detail.locator("#decision-heading")).to_have_text(label)
    await expect(detail.locator("#decision-note")).to_be_focused()
    for hidden in ("adopt", "reject", "hold", "edit", "delete", "user-comment"):
        await expect(detail.locator(f"#{hidden}-button")).to_be_hidden()
    await detail.locator("#decision-note").fill("この内容を保存しない")
    await page.route(f"**/api/entries/{action}", lambda route: route.fulfill(status=403, json={"error": f"{label}できません"}))
    await detail.locator(f"#confirm-{action}-button").click()
    await expect(detail.locator("#detail-alert")).to_contain_text(f"{label}できません")
    await detail.get_by_role("button", name="キャンセル", exact=True).press("Enter")
    await expect(detail.locator("#detail-alert")).to_be_hidden()
    await expect(detail.locator("#decision-panel")).to_be_hidden()
    await expect(start_decision).to_be_focused()
    assert entry.read_text(encoding="utf-8") == content


@routed_responses
@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "実ファイル監視による再取得の前後で、保存済み・未反映と復旧手順を保つ。実ブラウザーの観測とtra"
        "ce回収が必要（CPU最大実測0.509秒）。"
    ),
)
@pytest.mark.parametrize("timing", ["natural", "during"])
@pytest.mark.parametrize("operation", ["save", "answer", "user-comment", "adopt", "hold", "delete", "create", "batch"])
@pytest.mark.asyncio(loop_scope="session")
async def test_saved_mutation_commit_failure_with_watcher(
    browser_harness: _BrowserHarness,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    operation: str,
    timing: str,
) -> None:
    await _saved_mutation_commit_failure(browser_harness, monkeypatch, request, operation, timing)


@pytest.mark.cpu_limit(
    1.75,
    reason=(
        "400%拡大相当の高さでも保存後の通知全文と操作を重ねず、スクロールとTabで到達できる。実ブラ"
        "ウザーの観測とトレース回収が必要（CPU最大実測0.717秒）。"
    ),
)
@pytest.mark.parametrize("operation", ["save", "adopt", "hold"])
@pytest.mark.asyncio(loop_scope="session")
async def test_low_height_saved_notice_and_controls_are_reachable(
    browser_harness: _BrowserHarness,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    operation: str,
) -> None:
    await browser_harness.page.set_viewport_size({"width": 320, "height": 225})
    await _saved_mutation_commit_failure(browser_harness, monkeypatch, request, operation, "natural", low_height=True)
    page = browser_harness.page
    for width, height in [(320, 480), (320, 800), (1280, 900)]:
        await page.set_viewport_size({"width": width, "height": height})
        if height == 480:
            await _assert_detail_notice_and_controls_reachable(
                page, browser_harness.root / f"{operation}-320x480-notice-end.png"
            )
        else:
            assert await measure(page.locator("#detail-dialog"), "e => getComputedStyle(e).display") == "grid"
            assert await measure(page.locator("#detail-alert"), "e => getComputedStyle(e).position") == "sticky"
        await page.locator("#detail-dialog").evaluate("e => { e.scrollTop = 0; }")
        await page.screenshot(path=str(browser_harness.root / f"{operation}-{width}x{height}.png"))


@pytest.mark.asyncio(loop_scope="session")
async def test_pending_edit_and_closed_delete_route_results(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")

    awi_row = page.locator('#entry-list .entry-select[data-kind="awi"]').filter(has_text="awi.md")
    await awi_row.click()
    detail = page.locator("#detail-dialog")
    await detail.get_by_role("button", name="編集", exact=True).click()
    edit_input = detail.locator("#edit-content")
    await edit_input.fill((await edit_input.input_value()) + "\n追記")
    harness.operations.arm_edit_delay()
    await page.evaluate(
        "document.getElementById('save-entry-button').click(); document.getElementById('save-entry-button').click()"
    )
    await asyncio.to_thread(harness.operations.edit_started.wait)
    await playwright.async_api.expect(edit_input).to_be_disabled()
    await playwright.async_api.expect(detail.locator("#save-entry-button")).to_be_disabled()
    await playwright.async_api.expect(detail.get_by_role("button", name="閉じる")).to_be_enabled()
    assert await detail.locator("#detail-shell").get_attribute("aria-busy") == "true"
    assert harness.operations.edit_calls == 1
    await detail.get_by_role("button", name="閉じる").click()
    harness.operations.edit_release.set()
    await page.get_by_role("status").filter(has_text="保存しました").wait_for(state="visible")

    await awi_row.click()
    detail = page.locator("#detail-dialog")
    await _open_detail_more_if_needed(page, "#delete-button")
    await detail.get_by_role("button", name="削除").click()
    delete_dialog = page.get_by_role("dialog", name="削除の確認")
    harness.operations.arm_remove_delay()
    await delete_dialog.get_by_role("button", name="削除する").click()
    await asyncio.to_thread(harness.operations.remove_started.wait)
    await playwright.async_api.expect(delete_dialog.get_by_role("button", name="閉じる")).to_be_enabled()
    await delete_dialog.get_by_role("button", name="閉じる").click()
    assert await detail.is_visible()
    harness.operations.remove_release.set()
    await page.get_by_role("status").filter(has_text="削除しました").wait_for(state="visible")
    assert harness.operations.remove_calls == 1


@counted_reads
@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_edit_success_does_not_depend_on_auxiliary_detail_get(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    awi_row = page.locator('.entry-select[data-key="awi.md"]')
    await awi_row.click()
    detail = page.locator("#detail-dialog")
    await detail.get_by_role("button", name="編集", exact=True).click()
    edit_input = detail.locator("#edit-content")
    await edit_input.fill((await edit_input.input_value()) + "\n保存追記")
    request_methods: list[str] = []

    async def fail_detail_get(route: playwright.async_api.Route) -> None:
        request_methods.append(route.request.method)
        if route.request.method == "GET":
            await route.fulfill(status=500, json={"error": "詳細を再取得できませんでした。"})
            return
        await route.continue_()

    await page.route("**/api/entries/awi.md", fail_detail_get)
    await detail.get_by_role("button", name="保存", exact=True).click()
    await page.get_by_role("status").filter(has_text="保存しました").wait_for(state="visible")
    await detail.wait_for(state="hidden")
    assert request_methods == ["PUT"]
    await page.unroute("**/api/entries/awi.md", fail_detail_get)


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="3〜4種の詳細更新操作の自己書き込み警告なしを同じサーバーとブラウザーで順に検証する。")
@pytest.mark.parametrize(
    "case_names",
    [
        tuple(list(_DETAIL_MUTATION_CASES)[:4]),
        tuple(list(_DETAIL_MUTATION_CASES)[4:8]),
        tuple(list(_DETAIL_MUTATION_CASES)[8:]),
    ],
    ids=["group-1", "group-2", "group-3"],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_detail_mutation_self_write_does_not_warn(browser_harness: _BrowserHarness, case_names: tuple[str, ...]) -> None:
    harness = browser_harness
    page = harness.page
    for case_name in case_names:
        try:
            await _verify_detail_mutation_self_write(harness, page, case_name)
            await assert_screen_layout(page)
        except BaseException as error:
            error.add_note(f"操作: {case_name}")
            raise
        finally:
            await page.unroute_all(behavior="ignoreErrors")


async def _verify_detail_mutation_self_write(harness: _BrowserHarness, page: playwright.async_api.Page, case_name: str) -> None:
    case = _DETAIL_MUTATION_CASES[case_name]
    (_entry_path(harness.root, "target.md")).write_text(_state_text(case.content, case.state), encoding="utf-8")
    key = "target.md"
    await page.goto(f"{harness.base_url}/?filename=target.md")
    detail = page.locator("#detail-dialog")
    await detail.wait_for(state="visible")
    await _wait_connected(page)
    await _record_self_write_warnings(page)
    if case.mode_button is not None:
        await _open_detail_more_if_needed(page, case.mode_button)
        await page.locator(case.mode_button).click()
    if case.field is not None:
        await page.locator(case.field[0]).fill(case.field[1])
    fetched = asyncio.Event()
    release = asyncio.Event()

    async def delay_response(route: playwright.async_api.Route) -> None:
        if route.request.method != case.method:
            await route.continue_()
            return
        response = await route.fetch()
        fetched.set()
        await release.wait()
        await route.fulfill(response=response)

    await page.route(case.route, delay_response)
    await _open_detail_more_if_needed(page, case.submit)
    await page.locator(case.submit).click()
    await fetched.wait()

    try:
        harness.current_state.publish()
        await _wait_for_detail_reload_deferred(page)
    finally:
        release.set()

    answering = case_name in {"answer", "answer-auto-adopt"}
    message = "#detail-announcement" if answering else "#operation-notice-message"
    await playwright.async_api.expect(page.locator(message)).to_have_text(f"{key}{case.message}")
    await playwright.async_api.expect(detail).to_be_visible(visible=answering)
    assert await page.evaluate("window.__selfWriteWarnings") == []
    if case.final_state is None:
        assert not list(harness.root.rglob("target.md"))
    else:
        saved_path = _entry_path(harness.root, "target.md")
        assert wi_entries.entry_state_of(saved_path) == case.final_state
        saved = saved_path.read_text(encoding="utf-8")
        if case_name == "save":
            assert saved == case.content + "\n保存追記\n"
        elif answering:
            assert case.field is not None
            answer = saved.split("<!-- ユーザーはこの行以降に回答を追記する -->\n", 1)[1]
            answer = answer.split("\n## 処理結果\n", 1)[0]
            assert answer.strip() == case.field[1]
            assert "## 質問" in saved
        elif case_name == "user-comment":
            assert saved == case.content + "\n## ユーザーコメント\n\nユーザーのコメント\n"
        else:
            assert "変更操作の対象" in saved
    if case_name == "answer-auto-adopt":
        assert "その対応で問題無い" in _entry_path(harness.root, "target.md").read_text(encoding="utf-8")
        await page.keyboard.press("Escape")
        await _open_filters(page)
        await page.locator("#state-filter").select_option("all")
        await page.locator('.entry-select[data-key="target.md"]').wait_for(state="visible")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("mode_button", "field", "submit", "failure"),
    [
        (None, "#answer-input", "#save-answer-button", "へ回答できませんでした。"),
        ("#edit-button", "#edit-content", "#save-entry-button", "を保存できませんでした。"),
    ],
    ids=["answer", "save"],
)
async def test_detail_mutation_conflict_keeps_input(
    browser_harness: _BrowserHarness, mode_button: str | None, field: str, submit: str, failure: str
) -> None:
    await _detail_conflict(browser_harness, mode_button, field, submit, failure)


async def _detail_conflict(harness: _BrowserHarness, mode_button: str | None, field: str, submit: str, failure: str) -> None:
    page = harness.page
    path = _entry_path(harness.root, "target.md")
    path.write_text(_FREE_FORM_UWI, encoding="utf-8")
    await page.goto(f"{harness.base_url}/?filename=target.md")
    detail = page.locator("#detail-dialog")
    await detail.wait_for(state="visible")
    await _wait_connected(page)
    if mode_button is not None:
        await detail.locator("#detail-more summary").click()
        await page.locator(mode_button).click()
    user_input = _FREE_FORM_UWI + "\n入力の追記\n" if field == "#edit-content" else "保持する回答"
    await page.locator(field).fill(user_input)
    request_observed = asyncio.Event()
    request_release = asyncio.Event()

    async def change_before_send(route: playwright.async_api.Route) -> None:
        if route.request.method not in {"POST", "PUT"}:
            await route.continue_()
            return
        path.write_text(_FREE_FORM_UWI.replace("方針はどうするか？", "他プロセスが変えた質問"), encoding="utf-8")
        harness.current_state.publish()
        request_observed.set()
        try:
            await request_release.wait()
        finally:
            await route.continue_()

    await page.route("**/api/entries/answer", change_before_send)
    await page.route("**/api/entries/target.md", change_before_send)
    await page.locator(submit).click()
    await request_observed.wait()
    try:
        await _wait_for_detail_reload_deferred(page)
    finally:
        request_release.set()

    alert = detail.locator("#detail-alert")
    await playwright.async_api.expect(alert).to_contain_text(f"target.md{failure}")
    recovery = "コピーして退避してください。" if field == "#edit-content" else "「前回の書きかけを戻す」を押すと戻ります。"
    await playwright.async_api.expect(alert).to_contain_text(recovery)
    await playwright.async_api.expect(page.locator(submit)).to_be_disabled()
    assert await page.locator(field).input_value() == user_input
    assert path.read_text(encoding="utf-8") == _FREE_FORM_UWI.replace("方針はどうするか？", "他プロセスが変えた質問")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_edit_conflict_cancel_shows_the_latest_content_and_keeps_the_draft(browser_harness: _BrowserHarness) -> None:
    await _detail_conflict(browser_harness, "#edit-button", "#edit-content", "#save-entry-button", "を保存できませんでした。")
    page = browser_harness.page
    detail = page.locator("#detail-dialog")
    await detail.locator("#cancel-detail-edit-button").click()
    await playwright.async_api.expect(detail.locator("#edit-content")).to_be_hidden()
    await page.unroute("**/api/entries/target.md")
    await page.evaluate("async () => (await import('./static/wi.js')).reloadFromExternalChange()")
    await playwright.async_api.expect(detail.locator("#detail-content")).to_contain_text("他プロセスが変えた質問")
    await playwright.async_api.expect(detail.locator("#detail-alert")).to_be_hidden()
    await playwright.async_api.expect(detail.locator("#detail-status")).to_have_text(
        "編集中に外部で更新されたため、最新の内容を表示しました。"
    )
    await detail.locator("#edit-button").dispatch_event("click")
    await playwright.async_api.expect(detail.locator("#edit-content")).to_have_value(re.compile("他プロセスが変えた質問"))
    await playwright.async_api.expect(detail.locator("#save-entry-button")).to_be_enabled()
    await _restore_draft(detail)
    await playwright.async_api.expect(detail.locator("#edit-content")).to_have_value(re.compile("入力の追記"))
    await playwright.async_api.expect(detail.locator("#save-entry-button")).to_be_disabled()
    await playwright.async_api.expect(detail.locator("#detail-alert")).to_contain_text("外部で項目が更新されました。")


@routed_responses
@pytest.mark.parametrize("width,height", [(1280, 900), (390, 844), (320, 480)])
@pytest.mark.asyncio(loop_scope="session")
async def test_edit_conflict_recovery_preserves_saved_input_and_external_change(
    browser_harness: _BrowserHarness, width: int, height: int
) -> None:
    harness = browser_harness
    page = harness.page
    await page.set_viewport_size({"width": width, "height": height})
    await _detail_conflict(harness, "#edit-button", "#edit-content", "#save-entry-button", "を保存できませんでした。")
    detail = page.locator("#detail-dialog")
    field = detail.locator("#edit-content")

    await page.evaluate(
        """document.addEventListener('copy', event => {
          const field = document.activeElement;
          window.__recoveryCopy = field.value.slice(field.selectionStart, field.selectionEnd);
          event.preventDefault();
        }, {once: true});"""
    )
    await field.press("Control+A")
    await field.press("Control+C")
    copied = await page.evaluate("window.__recoveryCopy")
    assert copied == _FREE_FORM_UWI + "\n入力の追記\n"
    await page.unroute("**/api/entries/target.md")
    await detail.get_by_role("button", name="閉じる", exact=True).click()
    await playwright.async_api.expect(detail).to_be_hidden()
    await page.locator('.entry-select[data-key="target.md"]').click()
    await detail.locator("#detail-more summary").click()
    await detail.get_by_role("button", name="編集", exact=True).click()
    await playwright.async_api.expect(field).to_have_value(re.compile("他プロセスが変えた質問"))
    latest = await field.input_value()
    assert "入力の追記" not in latest
    delta = copied[copied.index("入力の追記") :]
    await field.fill(latest + "\n" + delta)
    await detail.get_by_role("button", name="保存", exact=True).click()
    await page.get_by_role("status").filter(has_text="保存しました").wait_for(state="visible")
    saved = _entry_path(harness.root, "target.md").read_text(encoding="utf-8")
    assert "他プロセスが変えた質問" in saved
    assert saved.endswith(delta)


@pytest.mark.asyncio(loop_scope="session")
async def test_answer_and_delete_target_the_visible_state(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    marker = "<!-- ユーザーはこの行以降に回答を追記する -->"
    uwi_content = (
        "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nquestion_type: free-form\n---\n\n"
        f"## 質問\n\n状態を指定しますか？\n\n## 回答\n\n{marker}\n"
    )
    awi_content = "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n状態付き削除\n"
    for state_name in ("inbox", "processing"):
        prefix = "processing-" if state_name == "processing" else ""
        _entry_path(harness.root, prefix + "answer-same.md").write_text(_state_text(uwi_content, state_name), encoding="utf-8")
        _entry_path(harness.root, prefix + "remove-same.md").write_text(_state_text(awi_content, state_name), encoding="utf-8")
    await page.goto(harness.base_url + "/")

    answer_row = page.locator('.entry-select[data-key="answer-same.md"]')
    await answer_row.click()
    detail = page.locator("#detail-dialog")
    answer = detail.get_by_role("textbox", name="質問への回答")
    await playwright.async_api.expect(answer).to_have_attribute("placeholder", "回答を入力")
    await answer.fill("未処理側だけへの回答")
    async with page.expect_request("**/api/entries/answer") as answer_request_info:
        await detail.get_by_role("button", name="回答を保存").click()
    answer_request = await answer_request_info.value
    answer_payload = answer_request.post_data_json
    assert isinstance(answer_payload, dict)
    assert answer_payload["state"] == "inbox"
    await page.get_by_role("status").filter(has_text="回答しました").wait_for(state="visible")
    assert _entry_path(harness.root, "answer-same.md").read_text(encoding="utf-8").endswith("未処理側だけへの回答\n")
    assert _entry_path(harness.root, "processing-answer-same.md").read_text(encoding="utf-8") == _state_text(
        uwi_content, "processing"
    )

    await page.keyboard.press("Escape")
    remove_row = page.locator('.entry-select[data-key="remove-same.md"]')
    await remove_row.click()
    await _open_detail_more_if_needed(page, "#delete-button")
    await detail.get_by_role("button", name="削除").click()
    delete_dialog = page.get_by_role("dialog", name="削除の確認")
    async with page.expect_request("**/api/entries/remove") as remove_request_info:
        await delete_dialog.get_by_role("button", name="削除する").click()
    remove_request = await remove_request_info.value
    remove_payload = remove_request.post_data_json
    assert isinstance(remove_payload, dict)
    assert remove_payload["state"] == "inbox"
    assert remove_payload["expected_content"] == awi_content
    await delete_dialog.wait_for(state="hidden")
    assert not _entry_path(harness.root, "remove-same.md").exists()
    assert _entry_path(harness.root, "processing-remove-same.md").read_text(encoding="utf-8") == _state_text(
        awi_content, "processing"
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_answer_rebase_in_progress_shows_recovery(
    browser_harness: _BrowserHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = browser_harness
    page = harness.page
    rebasing = [True]
    answer_uwi = harness.operations.answer_uwi

    def answer_unless_rebasing(*args: Any, **kwargs: Any) -> bool:
        if rebasing[0]:
            raise git_sync.RebaseInProgressError("リベース中のため新しい更新を開始できない", harness.root)
        return answer_uwi(*args, **kwargs)

    monkeypatch.setattr(harness.operations, "answer_uwi", answer_unless_rebasing)
    await page.goto(harness.base_url + "/")
    detail = page.locator("#detail-dialog")
    await page.locator('.entry-select[data-key="question.md"]').click()
    field = detail.locator("#answer-input")
    await field.fill("解消後に保存する回答")

    await detail.get_by_role("button", name="回答を保存", exact=True).click()

    alert = detail.get_by_role("alert").filter(has_text="リベース中")
    await alert.wait_for(state="visible")
    alert_text = await alert.inner_text()
    notes_path = str(harness.root)
    quoted_notes = f"'{notes_path.replace("'", "''")}'" if sys.platform == "win32" else shlex.quote(notes_path)
    assert f"`git -C {quoted_notes} -c submodule.recurse=false rebase --abort`" in alert_text
    assert "開き直して" not in alert_text
    assert await field.input_value() == "解消後に保存する回答"

    rebasing[0] = False
    await detail.get_by_role("button", name="回答を保存", exact=True).click()
    await page.get_by_role("status").filter(has_text="回答しました").wait_for(state="visible")
    assert "解消後に保存する回答" in _entry_path(harness.root, "question.md").read_text(encoding="utf-8")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_save_failure_message_stays_at_scrolled_dialog_top(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    path = _entry_path(harness.root, "long-entry.md")
    path.write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n" + "長い本文\n\n" * 120,
        encoding="utf-8",
    )
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator('.entry-select[data-key="long-entry.md"]').click()
    detail = page.locator("#detail-dialog")
    await detail.get_by_role("button", name="編集", exact=True).click()
    body = detail.locator(".dialog-body")
    await body.evaluate("element => { element.scrollTop = element.scrollHeight; }")

    async def fail_save(route: playwright.async_api.Route) -> None:
        await route.fulfill(status=500, json={"error": "保存処理に失敗しました"})

    await page.route("**/api/entries/long-entry.md", fail_save)
    await detail.get_by_role("button", name="保存", exact=True).click()
    alert = detail.locator("#detail-alert")
    await playwright.async_api.expect(alert).to_contain_text("保存処理に失敗しました")
    await playwright.async_api.expect(detail.locator("#edit-content")).to_be_focused()
    metrics = await measure(
        body,
        """element => {
          const bodyRect = element.getBoundingClientRect();
          const alertRect = document.getElementById('detail-alert').getBoundingClientRect();
          return {
            bodyTop: bodyRect.top,
            bodyBottom: bodyRect.bottom,
            alertTop: alertRect.top,
            alertBottom: alertRect.bottom,
            paddingTop: Number.parseFloat(getComputedStyle(element).paddingTop)
          };
        }""",
    )
    assert metrics["bodyTop"] <= metrics["alertTop"] <= metrics["bodyTop"] + metrics["paddingTop"] + 1
    assert metrics["alertBottom"] <= metrics["bodyBottom"]
    await playwright.async_api.expect(page.locator("#operation-notice")).to_be_hidden()
    await page.unroute("**/api/entries/long-entry.md", fail_save)


@routed_responses
@pytest.mark.cpu_limit(2.5, reason="1つの操作の3通りの応答切断回復を同じサーバーとブラウザーで順に検証する。")
@pytest.mark.parametrize("operation", ["save", "answer", "user-comment"])
@pytest.mark.parametrize(
    "recoveries",
    [("resend", "watch-during", "reload"), ("press", "press-unsent", "watch-after")],
    ids=["resend-group", "press-group"],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_detail_save_response_lost(
    browser_harness: _BrowserHarness,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    recoveries: tuple[str, ...],
) -> None:
    server_started_long_ago(monkeypatch)
    harness, page = browser_harness, browser_harness.page
    await page.clock.install()
    for recovery in recoveries:
        try:
            await _verify_detail_save_response_lost(harness, page, operation, recovery)
            await assert_screen_layout(page)
        except BaseException as error:
            error.add_note(f"操作: {operation}、回復: {recovery}")
            raise
        finally:
            await page.unroute_all(behavior="ignoreErrors")
            await page.evaluate("localStorage.clear()")
            await page.goto("about:blank")


async def _verify_detail_save_response_lost(
    harness: _BrowserHarness, page: playwright.async_api.Page, operation: str, recovery: str
) -> None:
    case = _DETAIL_MUTATION_CASES[operation]
    path = _entry_path(harness.root, "target.md")
    initial = _state_text(case.content, case.state)
    path.write_text(initial, encoding="utf-8")
    await page.goto(f"{harness.base_url}/?filename=target.md")
    detail = page.locator("#detail-dialog")
    await detail.wait_for(state="visible")
    await _wait_connected(page)
    await _record_self_write_warnings(page)
    if case.mode_button is not None:
        await _open_detail_more_if_needed(page, case.mode_button)
        await page.locator(case.mode_button).click()
    assert case.field is not None
    field, submit = page.locator(case.field[0]), page.locator(case.submit)
    marker = "応答を受け取れなかった保存内容"
    new_value = initial.replace("変更操作の対象", marker) if operation == "save" else marker
    await field.fill(new_value)

    resent = recovery in {"resend", "watch-during"}

    async def update_while_waiting() -> None:
        if recovery == "watch-during":
            harness.current_state.publish()
            await _wait_for_detail_reload_deferred(page)

    sent = await lose_answers(
        page,
        case.route,
        1 if resent else SEND_ATTEMPTS,
        handled=recovery != "press-unsent",
        before_loss=update_while_waiting,
    )
    if recovery != "watch-after":
        await _hold_asking(page)
    await submit.click()
    alert = detail.locator("#detail-alert")
    result = page.locator("#detail-announcement" if operation == "answer" else "#operation-notice-message")
    done = "回答しました" if operation == "answer" else "保存しました"
    if not resent:
        await playwright.async_api.expect(detail.locator("#detail-status")).to_have_attribute("data-tone", "warning")
    if recovery == "watch-after":
        await _wait_for_asked_answer(harness, result, done)
    elif not resent:
        await wait_out_resends(page, alert, "確かめられません")
        await playwright.async_api.expect(alert).to_contain_text("入力は残っています")
        link = alert.get_by_role("link", name="target.md", exact=True)
        await playwright.async_api.expect(link).to_have_attribute("href", "/?filename=target.md")
        assert (path.read_text(encoding="utf-8") == initial) == (recovery == "press-unsent")
        if recovery == "reload":
            await link.click()
            reference = page.locator(".wi-reference-dialog[open]")
            await playwright.async_api.expect(reference).to_contain_text(marker)
            await reference.get_by_role("button", name="閉じる", exact=True).click()
        await playwright.async_api.expect(submit).to_be_enabled()
        await playwright.async_api.expect(field).to_have_value(new_value)
    if recovery in {"press", "press-unsent"}:
        await submit.click()
    if recovery != "reload":
        await playwright.async_api.expect(result).to_contain_text(done)
        await playwright.async_api.expect(detail).to_be_visible(visible=operation == "answer")
        assert len(sent) == (2 if resent else SEND_ATTEMPTS + (recovery != "watch-after"))
    assert len(set(sent)) == 1
    assert await page.evaluate("window.__selfWriteWarnings") == []

    saved = path.read_text(encoding="utf-8")
    assert saved.count(marker) == 1

    await page.reload()
    row = page.locator('.entry-select[data-key="target.md"]')
    await playwright.async_api.expect(row).to_be_visible()
    summary = page.locator(".entry-row").filter(has=row).locator(".summary-cell")
    if operation == "save":
        await playwright.async_api.expect(summary).to_contain_text(marker)
    elif operation == "answer":
        await playwright.async_api.expect(row).to_have_attribute("data-unanswered-uwi", "false")
    else:
        await playwright.async_api.expect(summary).to_contain_text("変更操作の対象")
    if "filename=target.md" not in page.url:
        await row.click()
    await playwright.async_api.expect(detail.locator("#detail-content")).to_contain_text(marker)
    assert path.read_text(encoding="utf-8") == saved


@pytest.mark.cpu_limit(2.0, reason="7通りのUWI質問見出しと回答操作を同じサーバーとブラウザーで順に検証する。")
@pytest.mark.asyncio(loop_scope="session")
async def test_uwi_question_heading_and_answer_controls(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    path = _entry_path(harness.root, "target.md")
    title = "通知の条件を変更するか？"
    cases = (
        ("question_type: free-form\n", ()),
        ("question_type: future-type\n", ()),
        ("", ()),
        ("question_type: choice\nchoices: []\n", ()),
        ("question_type: choice\nchoices: [1, {label: 2}]\n", ()),
        ("question_type: choice\nchoices: [1, 2]\n", ("1", "2")),
        ("question_type: yes-no\n", ("はい", "いいえ")),
    )
    for index, (metadata, options) in enumerate(cases):
        initial = (
            "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\n"
            + metadata
            + "---\n\n## 質問\n\n"
            + title
            + "\n\n## 選択肢と帰結\n\n現在の扱いを選ぶ。\n\n## 回答\n\n"
            + "<!-- ユーザーはこの行以降に回答を追記する -->\n"
        )
        path.write_text(initial, encoding="utf-8")
        await page.goto(f"{harness.base_url}/?filename=target.md")
        detail = page.locator("#detail-dialog")
        await detail.wait_for(state="visible")
        await playwright.async_api.expect(detail.locator("#detail-heading")).to_have_text("target.md inbox")
        await playwright.async_api.expect(detail.locator("#detail-content")).to_contain_text(title)
        choices = detail.locator("#answer-choices")
        field = detail.locator("#answer-input")
        if options:
            await playwright.async_api.expect(choices).to_be_visible()
            await playwright.async_api.expect(choices.get_by_role("button")).to_have_text(list(options))
            answer = options[0]
            await choices.get_by_role("button", name=answer, exact=True).click()
        else:
            await playwright.async_api.expect(choices).to_be_hidden()
            answer = "保存する入力"
            await field.fill(answer)
        await playwright.async_api.expect(field).to_have_value(answer)
        assert harness.operations.answer_calls == index
        assert path.read_text(encoding="utf-8") == initial
        await detail.locator("#save-answer-button").click()
        await playwright.async_api.expect(page.locator("#detail-announcement")).to_contain_text("回答しました")
        assert harness.operations.answer_calls == index + 1
        assert path.read_text(encoding="utf-8").endswith(answer + "\n")
        await assert_screen_layout(page)
        await page.evaluate("localStorage.clear()")


@pytest.mark.asyncio(loop_scope="session")
async def test_answered_uwi_can_be_returned_to_waiting(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    path = _entry_path(harness.root, "previously-answered.md")
    initial = "---\ntype: uwi\nstate: inbox\n---\n\n## 質問\n\n確認したいこと\n\n## 回答\n\n"
    path.write_text(initial + "<!-- ユーザーはこの行以降に回答を追記する -->\n旧回答\n", encoding="utf-8")
    await page.goto(harness.base_url + "/?filename=previously-answered.md")
    detail = page.locator("#detail-dialog")
    field = detail.locator("#answer-input")
    expect = playwright.async_api.expect
    await expect(field).to_have_value("旧回答")
    await field.fill("")
    await detail.locator("#save-answer-button").click()
    await expect(page.locator("#detail-announcement")).to_contain_text("回答を削除しました")
    await expect(field).to_have_value("")
    await page.keyboard.press("Escape")
    assert "旧回答" not in path.read_text(encoding="utf-8")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    row = page.locator('.entry-select[data-key="previously-answered.md"]')
    await expect(row).to_have_attribute("data-unanswered-uwi", "true")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_failed_deletion_is_explained_in_the_confirmation(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    await page.route("**/api/entries/remove", lambda route: route.fulfill(status=500, json={"error": "削除処理に失敗しました"}))
    await page.goto(browser_harness.base_url + "/?filename=awi.md")
    detail = page.locator("#detail-dialog")
    await _open_detail_more_if_needed(page, "#delete-button")
    await detail.get_by_role("button", name="削除", exact=True).click()
    dialog = page.get_by_role("dialog", name="削除の確認")
    await dialog.get_by_role("button", name="削除する").click()
    await expect(dialog.get_by_role("alert")).to_contain_text("削除処理に失敗しました")
    await expect(dialog.locator("#delete-submit-button")).to_be_focused()
    await expect(detail.locator("#detail-alert")).to_be_hidden()
    await expect(page.locator("#operation-notice")).to_be_hidden()
    assert _entry_path(browser_harness.root, "awi.md").exists()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_unanswered_delete_is_told_in_its_dialog_and_after_closing_it(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    expect = playwright.async_api.expect
    _entry_path(harness.root, "target.md").write_text(_DETAIL_MUTATION_CASES["delete"].content, encoding="utf-8")
    await page.clock.install()
    await page.goto(f"{harness.base_url}/?filename=target.md")
    await expect(page.locator("#detail-dialog")).to_be_visible()
    await _wait_connected(page)
    await lose_answers(page, "**/api/entries/remove", SEND_ATTEMPTS, handled=False)
    await _open_detail_more_if_needed(page, "#delete-button")
    await page.locator("#delete-button").click()
    await page.locator("#delete-submit-button").click()
    status, alert = page.locator("#delete-status"), page.locator("#delete-alert")
    await expect(status).to_contain_text("自動で送り直しています")
    await expect(status).to_have_attribute("data-tone", "warning")
    await expect(page.locator("#detail-status")).to_be_hidden()
    await wait_out_resends(page, alert, "削除できたか確かめられません")
    await expect(status).to_be_hidden()
    await page.locator("#delete-close-button").click()
    await expect(page.locator("#detail-alert")).to_contain_text("削除できたか確かめられません")
    await expect(page.locator("#detail-status")).to_be_hidden()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_cancel_edit_restores_reading_position(browser_harness: _BrowserHarness) -> None:
    entry = _entry_path(browser_harness.root, "20200101-000000-008.md")
    entry.write_text(
        "---\ntype: awi\nstate: inbox\nsource: session-review\n---\n\n# 撮影日\n\n" + "撮影日の扱いを決める。\n\n" * 120,
        encoding="utf-8",
    )
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    await page.locator(f'.entry-select[data-key="{entry.name}"]').click()
    body = page.locator("#detail-dialog-body")
    history = page.locator("#request-history")
    await playwright.async_api.expect(page.locator("#detail-content")).to_contain_text("撮影日")
    for width in (1280, 390):
        await page.set_viewport_size({"width": width, "height": 800})
        for action, cancel in (("adopt", "decision"), ("reject", "decision"), ("user-comment", "detail-comment")):
            await page.locator("#detail-more").evaluate("node => node.open = true")
            await body.evaluate("b => { b.scrollTop = 1500; }")
            await page.locator(f"#{action}-button").click()
            await page.locator(f"#cancel-{cancel}-button").click()
            assert await measure(body, "b => b.scrollTop") == 1500
        for opened in (False, True):
            if opened:
                await page.locator("#request-history-toggle").click()
                await playwright.async_api.expect(history.locator("[aria-busy]")).to_have_count(0)
            await body.evaluate("b => { b.scrollTop = 1500; }")
            await page.locator("#edit-button").click()
            await playwright.async_api.expect(history).to_be_hidden()
            await page.locator("#cancel-detail-edit-button").click()
            assert await measure(body, "b => b.scrollTop") == 1500
            assert await history.is_visible() == opened
            if opened:
                await page.locator("#request-history-toggle").click()
    await page.set_viewport_size({"width": 844, "height": 390})
    await page.locator("#request-history-toggle").click()
    await playwright.async_api.expect(history.locator("[aria-busy]")).to_have_count(0)
    dialog = page.locator("#detail-dialog")
    await dialog.evaluate("d => { d.scrollTop = d.scrollHeight; }")
    top = await measure(dialog, "d => d.scrollTop")
    edit = page.locator("#edit-button")
    await edit.click()
    await page.locator("#cancel-detail-edit-button").click()
    await playwright.async_api.expect(edit).to_be_in_viewport()
    assert await measure(dialog, "d => d.scrollTop") == top
