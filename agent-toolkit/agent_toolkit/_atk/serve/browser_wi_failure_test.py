import typing

import playwright.async_api
import pytest

from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.serve_browser_harness_support import _browser_harness_fixture  # noqa: F401
from agent_toolkit._testing.serve_browser_support import _browser_fixture, _BrowserHarness, _wait_connected  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import SEND_ATTEMPTS, lose_answers, routed_responses, wait_out_resends
from agent_toolkit._testing.serve_browser_wi_support import (
    _AGENT_AWI,
    _LOST,
    _REPORT,
    _allow_asking,
    _Held,
    _hold_asking,
    _open,
    _open_detail_more_if_needed,
    _state_text,
    _submit,
    _wait_for_detail_reload_deferred,
    _write,
)

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect
_BODY = "#detail-dialog-body"
_THREAD = (
    "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nquestion_type: free-form\n---\n\n"
    + uwi_thread.new_question_thread(uwi_thread.QuestionInput("変更操作の対象にしますか", (), "理由", None, "説明")).render()
)


class _Operation(typing.NamedTuple):
    action: str
    content: str
    button: str
    route: str
    field: str = ""
    recovery: str = "詳細を開き直して最新の内容を読み、操作をやり直してください。"
    reads_latest: bool = True
    after_move: str = "読んでから、もう一度操作してください。"
    moved_to: str = "processing"


_OPERATIONS = {
    "save": _Operation(
        "を保存でき",
        _AGENT_AWI,
        "#save-entry-button",
        "**/api/entries/target.md",
        "#edit-content",
        "本文をコピーして退避してください。",
        reads_latest=False,
        after_move="本文をコピーして退避してください。",
    ),
    "answer": _Operation("へ回答でき", _THREAD, "#save-answer-button", "**/api/entries/answer", "#answer-input"),
    "whole-answer": _Operation(
        "へ回答でき",
        "---\ntype: uwi\nstate: inbox\nquestion_type: free-form\n---\n\n# 変更操作の対象\n\n## 回答\n",
        "#save-answer-button",
        "**/api/entries/answer",
        "#answer-input",
        reads_latest=False,
        after_move="入力は残っています。必要なら控えてください。",
        moved_to="rejected",
    ),
    "confirm": _Operation(
        "を確認済みにでき",
        _REPORT.replace("方針はどうするか？", "変更操作の対象"),
        "#confirm-report-button",
        "**/api/entries/adopt",
        after_move="processingへ移動したため、この操作はできません。",
    ),
    "user-comment": _Operation(
        "のユーザーコメントを保存でき",
        _AGENT_AWI,
        "#save-user-comment-button",
        "**/api/entries/user-comment",
        "#user-comment-input",
        after_move="processingへ移動したためユーザーコメントを保存できません。入力は保持しています。",
    ),
    "adopt": _Operation("を採用でき", _AGENT_AWI, "#confirm-adopt-button", "**/api/entries/adopt", "#decision-note"),
    "hold": _Operation("を保留でき", _AGENT_AWI, "#hold-button", "**/api/entries/hold"),
    "priority": _Operation(
        "を変更でき",
        _AGENT_AWI,
        "#settings-button",
        "**/api/entries/target.md/settings",
        after_move="processingへ移動したため、この操作はできません。",
    ),
    "delete": _Operation("を削除でき", _AGENT_AWI, "#delete-submit-button", "**/api/entries/remove"),
}
_CONFLICT = {"status": 409, "json": {"error": "合成の競合", "code": "edit_conflict"}}
_NOT_FOUND = {"status": 404, "json": {"error": "見つかりません: target.md"}}
_RESPONSES: dict[str, dict[str, typing.Any]] = {
    "conflict": _CONFLICT,
    "conflict-notified": _CONFLICT,
    "moved": _NOT_FOUND,
    "deleted": _NOT_FOUND,
    "conflict-unread": _CONFLICT,
    "lost": _LOST,
    "unsynced": {"status": 500, "json": {"error": "合成の同期未完了", "code": "sync_incomplete"}},
    "refused": {"status": 403, "json": {"error": "合成の断り"}},
    "closed": _CONFLICT,
}


@routed_responses
@pytest.mark.parametrize("result", list(_RESPONSES))
@pytest.mark.parametrize("name", list(_OPERATIONS))
@pytest.mark.asyncio(loop_scope="session")
async def test_every_operation_treats_a_failure_the_same_way(browser_harness: _BrowserHarness, name: str, result: str) -> None:
    harness, page, operation = browser_harness, browser_harness.page, _OPERATIONS[name]
    path = _write(harness, "target.md", operation.content)
    await page.clock.install()
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    held = _Held("PUT" if name == "save" else "POST", _RESPONSES[result])

    async def respond(route: playwright.async_api.Route) -> None:
        if route.request.method == held.method and held.started.is_set() and held.respond:
            await route.fulfill(**held.respond)
        elif result == "conflict-unread" and route.request.method == "GET" and held.started.is_set():
            await route.fulfill(status=500, json={"error": "合成の読み取りの失敗"})
        else:
            await held(route)

    await page.route("**/api/entries/target.md", respond)
    if operation.route != "**/api/entries/target.md":
        await page.route(operation.route, respond)
    if name == "adopt":
        await page.locator("#adopt-button").click()
        await page.locator("#decision-note").fill("判断の理由")
        await page.locator(operation.button).click()
    else:
        await _submit(page, name.removeprefix("whole-"))
    await held.started.wait()
    typed = await page.locator(operation.field).input_value() if operation.field else ""
    if result.startswith("conflict"):
        changed = path.read_text(encoding="utf-8").replace("変更操作の対象", "ほかで変えた対象")
        path.write_text(changed.replace("type: awi\n", "type: awi\npriority: low\n"), encoding="utf-8")
    if result == "conflict-notified":
        harness.current_state.publish()
        await _wait_for_detail_reload_deferred(page)
    if result == "moved":
        path.write_text(_state_text(operation.content, operation.moved_to), encoding="utf-8")
    if result == "deleted":
        path.unlink()
    if result == "closed":
        if name == "delete":
            await page.locator("#delete-close-button").click()
        await page.locator("#detail-close-button").click()
    held.release.set()

    notice = page.locator("#operation-notice")
    alert = detail.locator("#detail-alert")
    button = page.locator(
        "#delete-button" if name == "delete" and (result.startswith("conflict") or result == "moved") else operation.button
    )
    refused = f"target.md{operation.action}ませんでした。 "
    if result == "closed":
        await _expect(notice).to_contain_text(refused + "合成の競合。")
        kept = "書きかけは残っています。項目を開き直し、「前回の書きかけを戻す」を押すと" + (
            "読めます。本文を控えて最新の内容を読み込み、入れ直してください。" if name == "save" else "続けられます。"
        )
        await (_expect(notice).to_contain_text if typed else _expect(notice).not_to_contain_text)(kept)
        await _expect(detail).to_be_hidden()
        return
    if result == "unsynced":
        shown = notice if name == "delete" else alert
        await _expect(shown).to_contain_text(("target.md: " if name == "delete" else "") + "合成の同期未完了")
        await _expect(shown).not_to_contain_text("ませんでした")
        await _expect(detail).to_be_visible(visible=name != "delete")
        if name != "delete":
            await _expect(page.locator("#detail-dialog :focus")).to_have_count(1)
        return
    if result == "deleted":
        await _expect(detail).to_be_visible(visible=bool(typed))
        if typed:
            await _expect(alert).to_contain_text("項目が削除されました。入力は残っています。")
            await _expect(page.locator(operation.field)).to_have_value(typed)
            await _expect(page.locator(operation.field)).to_be_focused()
            await _expect(button).to_be_disabled()
        else:
            await _expect(notice).to_contain_text("target.mdは削除されたため表示できません。")
        return
    changed = result.startswith("conflict") or result == "moved"
    unable = result == "moved" and "できません" in operation.after_move
    stopped = result == "conflict-unread" or changed and not operation.reads_latest
    if result == "lost":
        alert = page.locator("#delete-alert") if name == "delete" else alert
        await wait_out_resends(page, alert, f"target.md{operation.action}たか確かめられません。")
        await _expect(alert).to_contain_text(
            ("入力は残っています。" if typed else "") + "もう一度押すと、結果を確かめられます。"
        )
        await _expect(alert.get_by_role("link", name="target.md", exact=True)).to_have_count(1)
    elif result == "refused":
        alert = page.locator("#delete-alert") if name == "delete" else alert
        await _expect(alert).to_contain_text(refused if name != "delete" else refused.strip())
        await _expect(alert).to_contain_text("合成の断り")
    elif stopped:
        reason = f"ほかで{operation.moved_to}へ移っています。" if result == "moved" else "合成の競合。"
        await _expect(alert).to_contain_text(
            f"{refused}{reason}{operation.after_move if result == 'moved' else operation.recovery}"
        )
    else:
        await _expect(alert).to_have_text(
            "target.mdは読んだ後に更新されたため、まだ処理していません。最新の内容を表示しました。"
            + (operation.after_move if result == "moved" else "読んでから、もう一度操作してください。")
            + ("書いた内容は残っています。" if typed and not unable else "")
        )
        if result != "moved":
            await _expect(detail.locator("#detail-content")).to_contain_text("ほかで変えた対象")
    if operation.field:
        await _expect(page.locator(operation.field)).to_have_value(typed)
        await _expect(page.locator(operation.field)).to_be_focused()
    else:
        await _expect(page.locator(_BODY) if changed else button).to_be_focused()
    if unable and name == "priority":
        await _expect(button).to_be_hidden()
        return
    if name == "priority":
        await _expect(page.locator("#priority-select")).to_have_value("high")
    await (_expect(button).to_be_disabled if stopped or unable else _expect(button).to_be_enabled)()


@pytest.mark.parametrize(("action", "label", "state"), [("adopt", "採用", "adopted"), ("reject", "却下", "rejected")])
@pytest.mark.asyncio(loop_scope="session")
async def test_note_stays_readable_when_the_entry_is_closed_elsewhere(
    browser_harness: _BrowserHarness, action: str, label: str, state: str
) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness, "target.md", _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    await _open_detail_more_if_needed(page, f"#{action}-button")
    await page.locator(f"#{action}-button").click()
    note = page.locator("#decision-note")
    await note.fill("判断の理由")
    for moved in ("inbox", "hold", state, "hold", state):
        path.write_text(_state_text(_AGENT_AWI.replace("変更操作の対象", f"{moved}の本文"), moved), encoding="utf-8")
        harness.current_state.publish()
        await _expect(detail.locator("#detail-content")).to_contain_text(f"{moved}の本文")
        await _expect(detail.locator("#detail-state")).to_have_text(moved)
        await _expect(note).to_have_value("判断の理由")
        await _expect(note).to_be_focused()
        await _expect(page.locator(f"#confirm-{action}-button")).to_be_enabled(enabled=moved != state)
    await _expect(detail.locator("#detail-alert")).to_have_text(
        f"{state}へ移動したため{label}できません。入力は保持しています。"
    )
    await _expect(note).to_have_value("判断の理由")
    await _expect(note).to_be_focused()
    await _expect(page.locator(f"#confirm-{action}-button")).to_be_disabled()
    await page.locator("#cancel-decision-button").click()
    await _expect(page.locator(_BODY)).to_be_focused()


@pytest.mark.parametrize("mode", ["adopt", "reject", "edit", "user-comment"])
@pytest.mark.asyncio(loop_scope="session")
async def test_cancel_after_an_update_returns_focus_to_the_button(browser_harness: _BrowserHarness, mode: str) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness, "target.md", _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    await _open_detail_more_if_needed(page, f"#{mode}-button")
    await page.locator(f"#{mode}-button").click()
    path.write_text(_state_text(_AGENT_AWI, "hold"), encoding="utf-8")
    harness.current_state.publish()
    await _expect(detail.locator("#detail-state")).to_have_text("hold")
    await detail.get_by_role("button", name="キャンセル", exact=True).press("Enter")
    await _expect(page.locator(f"#{mode}-button")).to_be_focused()
    await _expect(page.locator(f"#{mode}-button")).to_be_enabled()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_text_added_after_a_lost_answer_survives_its_late_unsynced_result(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    _write(harness, "target.md", _THREAD)
    await page.clock.install()
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    await lose_answers(page, "**/api/entries/answer", SEND_ATTEMPTS)
    await _hold_asking(page)
    await _submit(page, "answer")
    alert = detail.locator("#detail-alert")
    await wait_out_resends(page, alert, "確かめられません")
    await page.locator("#answer-input").fill("送った後に書き足した文")
    unsynced = {**_RESPONSES["unsynced"], "headers": {"X-Atk-Write-Answer": "kept"}}
    await page.route("**/api/write-answers/*", lambda route: route.fulfill(**unsynced))
    await _allow_asking(page)
    harness.current_state.publish()
    await _expect(alert).to_contain_text("合成の同期未完了")
    await _expect(page.locator("#answer-input")).to_have_value("送った後に書き足した文")
