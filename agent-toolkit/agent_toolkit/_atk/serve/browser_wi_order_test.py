"""応答を待たずに次へ進んだ時と、別の更新が重なった時に、入力と失敗の知らせが残るかを確かめる。  pyfltr: allow-comment"""

import asyncio
import pathlib
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk.wi import entries as wi_entries
from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture, _BrowserHarness, _wait_connected  # noqa: F401
from agent_toolkit._testing.serve_browser_wi_support import (
    _AGENT_AWI,
    _DETAIL_MUTATION_CASES,
    _FREE_FORM_UWI,
    _entry_path,
    _open_detail_more_if_needed,
    _state_text,
)

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect


class _Held:
    """指定したメソッドの最初の要求を止める。`respond`を省くと、サーバーの応答を得てから止める。  pyfltr: allow-comment"""

    def __init__(self, method: str, respond: dict[str, typing.Any] | None = None) -> None:
        self.method = method
        self.respond = respond
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, route: playwright.async_api.Route) -> None:
        if route.request.method != self.method or self.started.is_set():
            await route.fallback()
            return
        response = None if self.respond is not None else await route.fetch()
        self.started.set()
        await self.release.wait()
        if response is not None:
            await route.fulfill(response=response)
        elif self.respond:
            await route.fulfill(**self.respond)
        else:
            await route.abort("connectionreset")


_LOST: dict[str, typing.Any] = {}
_REJECTED = {"status": 409, "json": {"error": "編集中に他プロセスが対象を変更しました", "code": "edit_conflict"}}
_UNSYNCED = {"status": 500, "json": {"error": "保存しましたが、同期を終えていません", "code": "sync_incomplete"}}


async def _lose_response(page: playwright.async_api.Page, url: str) -> None:
    """次の1件は、サーバーが処理した後に応答だけを失わせる。  pyfltr: allow-comment"""

    async def lose(route: playwright.async_api.Route) -> None:
        await route.fetch()
        await route.abort("connectionreset")

    await page.route(url, lose, times=1)


def _write_thread(harness: _BrowserHarness, filename: str, thread: uwi_thread.Thread, *lines: str) -> pathlib.Path:
    path = _entry_path(harness.root, filename)
    head = ["type: uwi", "state: inbox", "target_repo: example/repo", "source: agent", *lines]
    path.write_text("\n".join(["---", *head, "---", "", thread.render()]), encoding="utf-8")
    return path


def _question(text: str) -> uwi_thread.QuestionInput:
    choices = (uwi_thread.Choice("A案"), uwi_thread.Choice("B案"))
    return uwi_thread.QuestionInput(text, choices, "理由", None, "説明")


def _add_agent_post(path: pathlib.Path, body: str, *, question: bool = False) -> None:
    post = (
        uwi_thread.agent_post("", kind=uwi_thread.KIND_QUESTION, question=_question(body))
        if question
        else uwi_thread.agent_post(body, kind=uwi_thread.KIND_REPLY)
    )
    path.write_text(uwi_thread.add_agent_post(path.read_text(encoding="utf-8"), post)[0], encoding="utf-8")


def _write(harness: _BrowserHarness, filename: str, content: str, state: str = "inbox") -> pathlib.Path:
    path = _entry_path(harness.root, filename)
    path.write_text(_state_text(content, state), encoding="utf-8")
    return path


async def _open(page: playwright.async_api.Page, filename: str) -> playwright.async_api.Locator:
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    detail = page.locator("#detail-dialog")
    await _expect(detail.locator("#detail-filename")).to_have_text(filename)
    return detail


async def _submit(page: playwright.async_api.Page, operation: str) -> str:
    """詳細を開いた項目へ操作を送り、入力した文を返す。  pyfltr: allow-comment"""
    if operation == "priority":
        await _open_detail_more_if_needed(page, "#priority-select")
        await page.locator("#priority-select").select_option("high")
        await page.locator("#priority-button").click()
        return ""
    if operation == "confirm":
        await page.locator("#confirm-report-button").click()
        return ""
    case = _DETAIL_MUTATION_CASES[operation]
    if case.mode_button is not None:
        await _open_detail_more_if_needed(page, case.mode_button)
        await page.locator(case.mode_button).click()
    if case.field is not None:
        await page.locator(case.field[0]).fill(case.field[1])
    await _open_detail_more_if_needed(page, case.submit)
    await page.locator(case.submit).click()
    return case.field[1] if case.field is not None else ""


_REPORT = _FREE_FORM_UWI.replace("question_type: free-form", "question_type: report")


@pytest.mark.parametrize(
    ("operation", "response", "reason", "kept"),
    [
        ("answer", _REJECTED, "他プロセス", True),
        ("answer", _LOST, "未確認", True),
        ("answer", _UNSYNCED, "同期を終えていません", False),
        ("save", _REJECTED, "他プロセス", True),
        ("user-comment", _LOST, "未確認", True),
        ("confirm", _REJECTED, "他プロセス", False),
        ("priority", _LOST, "確かめられません", False),
        ("adopt", _REJECTED, "他プロセス", False),
        ("delete", _LOST, "確かめられません", False),
    ],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_failure_after_closing_the_detail_is_reported(
    browser_harness: _BrowserHarness, operation: str, response: dict[str, typing.Any], reason: str, kept: bool
) -> None:
    harness, page = browser_harness, browser_harness.page
    case = _DETAIL_MUTATION_CASES.get(operation)
    _write(harness, "target.md", case.content if case else _REPORT if operation == "confirm" else _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    detail = await _open(page, "target.md")
    route = {"confirm": "**/api/entries/adopt", "priority": "**/api/entries/target.md/priority"}.get(operation)
    held = _Held(case.method if case else "POST", response)
    await page.route(route or (case.route if case else ""), held)
    typed = await _submit(page, operation)
    await held.started.wait()
    if operation == "delete":
        await page.locator("#delete-close-button").click()
    await detail.locator("#detail-close-button").click()
    held.release.set()

    notice = page.locator("#operation-notice")
    await _expect(notice).to_have_attribute("data-error", "true")
    await _expect(notice).to_contain_text("target.md")
    await _expect(notice).to_contain_text(reason)
    draft = _expect(notice).to_contain_text if kept else _expect(notice).not_to_contain_text
    await draft("書きかけは残っています")
    if kept:
        assert case is not None and case.field is not None
        await _open(page, "target.md")
        if case.mode_button is not None:
            await _open_detail_more_if_needed(page, case.mode_button)
            await page.locator(case.mode_button).click()
        await _expect(page.locator(case.field[0])).to_have_value(typed)


@pytest.mark.asyncio(loop_scope="session")
async def test_failure_is_shown_in_the_next_detail_and_remains_after_closing_it(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    _write(harness, "target.md", _FREE_FORM_UWI)
    _write(harness, "next.md", _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    detail = await _open(page, "target.md")
    held = _Held("POST", _REJECTED)
    await page.route("**/api/entries/answer", held)
    await _submit(page, "answer")
    await held.started.wait()
    await detail.locator("#detail-close-button").click()
    await _open(page, "next.md")
    held.release.set()
    await _expect(detail.locator("#detail-alert")).to_contain_text("target.mdへ回答できませんでした。")
    await _expect(detail.locator("#detail-filename")).to_have_text("next.md")
    await detail.locator("#detail-close-button").click()
    await _expect(page.locator("#operation-notice")).to_contain_text("target.mdへ回答できませんでした。")


async def _answer_then_hold_next(
    harness: _BrowserHarness,
    first_response: dict[str, typing.Any] | None = None,
    second_response: dict[str, typing.Any] | None = None,
) -> tuple[playwright.async_api.Locator, _Held, _Held]:
    """1件目へ回答して応答を待たずに閉じ、2件目を保留して、2つの応答を止めたまま返す。  pyfltr: allow-comment"""
    page = harness.page
    _write(harness, "first.md", _FREE_FORM_UWI)
    _write(harness, "second.md", _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    detail = await _open(page, "first.md")
    first, second = _Held("POST", first_response), _Held("POST", second_response)
    await page.route("**/api/entries/answer", first)
    await page.route("**/api/entries/hold", second)
    await _submit(page, "answer")
    await first.started.wait()
    await detail.locator("#detail-close-button").click()
    await _open(page, "second.md")
    await _submit(page, "hold")
    await second.started.wait()
    return detail, first, second


@pytest.mark.parametrize("second_fails", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_failure_remains_until_closed_when_another_operation_ends_later(
    browser_harness: _BrowserHarness, second_fails: bool
) -> None:
    page = browser_harness.page
    await page.clock.install()
    detail, first, second = await _answer_then_hold_next(browser_harness, _REJECTED, _REJECTED if second_fails else None)
    if second_fails:
        await detail.locator("#detail-close-button").click()
    failed = "first.mdへ回答できませんでした。"
    first.release.set()
    await _expect(page.locator("#operation-notice" if second_fails else "#detail-alert")).to_contain_text(failed)
    second.release.set()
    await _expect(detail).to_be_hidden()

    notice = page.locator("#operation-notice")
    later = "second.mdを保留できませんでした。" if second_fails else "second.mdを保留しました。"
    await _expect(notice).to_contain_text(later)
    await _expect(notice).to_contain_text(failed)
    # 成功の知らせだけが、失敗のない時と同じ6秒で消える。  pyfltr: allow-comment
    await page.clock.fast_forward(6000)
    await (_expect(notice).to_contain_text if second_fails else _expect(notice).not_to_contain_text)(later)
    await _expect(notice).to_be_visible()
    await _expect(notice).to_contain_text(failed)
    await page.locator("#operation-notice-close-button").click()
    await _expect(notice).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_failure_arriving_during_the_next_operation_in_the_same_detail_is_reported(
    browser_harness: _BrowserHarness,
) -> None:
    harness, page = browser_harness, browser_harness.page
    _write(harness, "target.md", _FREE_FORM_UWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    answer = _Held("POST", {"status": 500, "json": {"error": "保存先の失敗"}})
    await page.route("**/api/entries/answer", answer)
    await _submit(page, "answer")
    await answer.started.wait()
    async with page.expect_response("**/api/uwi-notices*") as notices:
        harness.current_state.publish()
    await (await notices.value).finished()
    reload, hold = _Held("GET"), _Held("POST")
    await page.route("**/api/entries/target.md", reload)
    await page.route("**/api/entries/hold", hold)
    answer.release.set()
    await reload.started.wait()
    await _submit(page, "hold")
    await hold.started.wait()
    reload.release.set()
    await _expect(detail.locator("#detail-alert")).to_contain_text("保存先の失敗")
    hold.release.set()
    await _expect(detail).to_be_hidden()
    notice = page.locator("#operation-notice")
    await _expect(notice).to_contain_text("target.mdを保留しました。")
    await _expect(notice).to_contain_text("target.mdへ回答できませんでした。 保存先の失敗。書きかけは残っています")


@pytest.mark.asyncio(loop_scope="session")
async def test_failure_in_the_detail_survives_an_unrelated_update(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    _write(harness, "target.md", _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    held = _Held("POST", {"status": 500, "json": {"error": "保存先の失敗"}})
    await page.route("**/api/entries/hold", held)
    held.release.set()
    await _submit(page, "hold")
    alert = detail.locator("#detail-alert")
    await _expect(alert).to_contain_text("保存先の失敗")
    path = _entry_path(harness.root, "target.md")
    path.write_text(path.read_text(encoding="utf-8").replace("\n\n##", "\n\n届いた追記\n\n##", 1), encoding="utf-8")
    harness.current_state.publish()
    await _expect(detail.locator("#detail-content")).to_contain_text("届いた追記")
    await _expect(alert).to_be_visible()
    await _expect(alert).to_contain_text("保存先の失敗")
    await _submit(page, "hold")
    await _expect(detail).to_be_hidden()
    # 同じ操作がやり直しで済めば、前の失敗は残さない。  pyfltr: allow-comment
    await _expect(page.locator("#operation-notice")).to_have_text("target.mdを保留しました。")


@pytest.mark.asyncio(loop_scope="session")
async def test_inputs_are_usable_after_overlapping_operations_on_two_entries(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    detail, first, second = await _answer_then_hold_next(browser_harness)
    first.release.set()
    await _expect(page.locator("#operation-notice")).to_contain_text("first.mdへ回答しました。")
    second.release.set()
    await _expect(detail).to_be_hidden()
    await _open(page, "second.md")
    await _open_detail_more_if_needed(page, "#edit-button")
    await page.locator("#edit-button").click()
    await _expect(detail.locator("#edit-content")).to_be_editable()
    await _expect(detail.locator("#priority-select")).to_be_enabled()


@pytest.mark.asyncio(loop_scope="session")
async def test_only_the_entry_being_sent_is_locked(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    detail, first, second = await _answer_then_hold_next(browser_harness)
    await _expect(detail.locator("#priority-select")).to_be_disabled()
    first.release.set()
    await _expect(page.locator("#operation-notice")).to_contain_text("first.mdへ回答しました。")
    # 1件目が終わっても、送信中の2件目は止めたままにし、ほかの項目は使える。  pyfltr: allow-comment
    await _expect(detail.locator("#priority-select")).to_be_disabled()
    await _expect(detail.locator("#hold-button")).to_have_attribute("aria-busy", "true")
    await detail.locator("#detail-close-button").click()
    await _open(page, "awi.md")
    await _expect(detail.locator("#priority-select")).to_be_enabled()
    await _expect(detail.locator("#hold-button")).not_to_have_attribute("aria-busy", "true")
    second.release.set()
    await _expect(page.locator("#operation-notice")).to_contain_text("second.mdを保留しました。")
    await _expect(detail.locator("#detail-filename")).to_have_text("awi.md")


@pytest.mark.asyncio(loop_scope="session")
async def test_reopened_entry_waits_for_its_answer_and_shows_the_result(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness, "first.md", _FREE_FORM_UWI)
    before = path.read_text(encoding="utf-8")
    await page.goto(harness.base_url + "/")
    detail = await _open(page, "first.md")
    held = _Held("POST")
    await page.route("**/api/entries/answer", held)
    await _submit(page, "answer")
    await held.started.wait()
    saved = path.read_text(encoding="utf-8")
    assert saved != before
    await detail.locator("#detail-close-button").click()
    # 応答より先に開き直した画面は、保存の前の内容を受け取ることがある。  pyfltr: allow-comment
    path.write_text(before, encoding="utf-8")
    await _open(page, "first.md")
    path.write_text(saved, encoding="utf-8")
    await _expect(detail.locator("#answer-input")).to_be_disabled()
    await _expect(detail.locator("#save-answer-button")).to_have_attribute("aria-busy", "true")
    held.release.set()
    await _expect(detail.locator("#detail-content")).to_contain_text("自由記述の回答")
    await _expect(detail.locator("#answer-input")).to_be_editable()
    assert harness.operations.answer_calls == 1


@pytest.mark.parametrize("action", ["confirm", "adopt", "reject"])
@pytest.mark.asyncio(loop_scope="session")
async def test_unread_update_is_shown_before_closing_the_entry(browser_harness: _BrowserHarness, action: str) -> None:
    harness, page = browser_harness, browser_harness.page
    confirm = action == "confirm"
    path = _write(harness, "target.md", _REPORT if confirm else _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    marker = "読んでいない追記"
    path.write_text(path.read_text(encoding="utf-8").replace("\n\n##", f"\n\n{marker}\n\n##", 1), encoding="utf-8")
    if not confirm:
        await _open_detail_more_if_needed(page, f"#{action}-button")
        await page.locator(f"#{action}-button").click()
        await page.locator("#decision-note").fill("判断の理由")
        await page.locator(f"#confirm-{action}-button").click()
    else:
        await page.locator("#confirm-report-button").click()
    await _expect(detail.locator("#detail-alert")).to_contain_text("最新の内容を表示しました")
    await _expect(detail.locator("#detail-content")).to_contain_text(marker)
    assert wi_entries.entry_state_of(path) == "inbox"

    if confirm:
        await page.locator("#confirm-report-button").click()
    else:
        await _open_detail_more_if_needed(page, f"#{action}-button")
        await page.locator(f"#{action}-button").click()
        await _expect(page.locator("#decision-note")).to_have_value("判断の理由")
        await page.locator(f"#confirm-{action}-button").click()
    await _expect(detail).to_be_hidden()
    assert wi_entries.entry_state_of(path) == ("rejected" if action == "reject" else "adopted")


@pytest.mark.parametrize("replied", [False, True])
@pytest.mark.parametrize("waiting", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_confirmation_refused_by_a_new_question_asks_for_the_answer(
    browser_harness: _BrowserHarness, replied: bool, waiting: bool
) -> None:
    harness, page = browser_harness, browser_harness.page
    if replied:
        asked = uwi_thread.new_question_thread(_question("元の問い"))
        path = _write_thread(
            harness, "target.md", asked.with_posts([*asked.posts, uwi_thread.user_post("元の答え")]), "question_type: choice"
        )
        _add_agent_post(path, "済ませました")
    else:
        path = _write_thread(
            harness, "target.md", uwi_thread.new_report_thread("# 報告\n\n済ませた。"), "question_type: report"
        )
    await page.goto(harness.base_url + "/")
    if waiting:
        await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    _add_agent_post(path, "後から増えた問い", question=True)
    await _submit(page, "confirm")
    alert = detail.locator("#detail-alert")
    await _expect(alert).to_have_text(
        "target.mdは読んだ後に更新されたため、まだ処理していません。最新の内容を表示しました。増えた問いを読んで、回答してください。"
    )
    await _expect(detail.locator("#detail-content")).to_contain_text("後から増えた問い")
    await _expect(detail.locator("#answer-input")).to_be_editable()
    assert wi_entries.entry_state_of(path) == "inbox"


@pytest.mark.parametrize("editing", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_unsent_answer_names_its_entry_in_the_next_detail(browser_harness: _BrowserHarness, editing: bool) -> None:
    harness, page = browser_harness, browser_harness.page
    thread = uwi_thread.new_question_thread(_question("どうしますか"))
    path = _write_thread(harness, "first.md", thread, "question_type: choice")
    _write_thread(harness, "second.md", thread, "question_type: choice")
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await _wait_connected(page)
    detail = await _open(page, "first.md")
    if editing:
        await detail.locator("#answer-input").fill("前の答え")
        await detail.locator("#save-answer-button").click()
        await detail.locator("#edit-answer-button").click()
    await detail.locator("#answer-input").fill("書いた答え")
    _add_agent_post(path, "届いた補足")
    await detail.locator("#save-answer-button").click()
    alert = detail.locator("#detail-alert")
    reason = "編集していた自分の投稿は、外部で更新されたため" if editing else "新しい投稿が届いたため、まだ送っていません。"
    await _expect(alert).to_contain_text(reason)
    await _expect(alert).not_to_contain_text("first.md")
    await detail.locator("#waiting-next-button").click()
    await _expect(detail.locator("#detail-filename")).not_to_have_text("first.md")
    await _expect(alert).to_contain_text(f"first.md: {reason}")
    # 元の項目へ戻れば、その項目の中の文に戻る。  pyfltr: allow-comment
    await detail.locator("#waiting-previous-button").click()
    await _expect(detail.locator("#detail-filename")).to_have_text("first.md")
    await _expect(alert).to_contain_text(reason)
    await _expect(alert).not_to_contain_text("first.md")
    await _expect(detail.locator("#answer-input")).to_have_value("書いた答え")
    await detail.locator("#waiting-next-button").click()
    await _expect(detail.locator("#detail-filename")).not_to_have_text("first.md")
    await detail.locator("#detail-close-button").click()
    await _expect(page.locator("#operation-notice")).to_contain_text(f"first.md: {reason}")


_INPUTS = {
    "edit": ("#edit-button", "#edit-content"),
    "comment": ("#user-comment-button", "#user-comment-input"),
    "note": ("#adopt-button", "#decision-note"),
}


async def _start_input(page: playwright.async_api.Page, name: str) -> playwright.async_api.Locator:
    button, field = _INPUTS[name]
    if not await page.locator(field).is_visible():
        await _open_detail_more_if_needed(page, button)
        await page.locator(button).click()
    await page.locator(field).fill("書いている途中の文")
    return page.locator(field)


@pytest.mark.parametrize(
    ("operation", "typed", "result"),
    [
        ("hold", "edit", "target.mdは、もうholdへ移っています。"),
        ("hold", "comment", "target.mdは、もうholdへ移っています。"),
        ("hold", "note", "target.mdは、もうholdへ移っています。"),
        ("priority", "edit", "target.mdのpriorityは、もうhighです。"),
        ("adopt", "edit", "target.mdは、もうadoptedへ移っています。"),
        ("adopt", "note", "target.mdは、もうadoptedへ移っています。"),
        ("confirm", "edit", "target.mdは、もうadoptedへ移っています。"),
    ],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_input_started_after_a_lost_response_stays_open_when_the_save_is_found(
    browser_harness: _BrowserHarness, operation: str, typed: str, result: str
) -> None:
    harness, page = browser_harness, browser_harness.page
    _write(harness, "target.md", _REPORT if operation == "confirm" else _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    await _lose_response(
        page, "**/api/entries/" + {"priority": "target.md/priority", "confirm": "adopt"}.get(operation, operation)
    )
    await _submit(page, operation)
    alert = detail.locator("#detail-alert")
    await _expect(alert).to_contain_text("確かめられません" if operation != "priority" else "未確認")
    if operation == "adopt" and typed != "note":
        await page.locator("#cancel-decision-button").click()
    field = await _start_input(page, typed)
    harness.current_state.publish()
    await _expect(alert).to_contain_text(result)
    # 保存を止めた理由と操作の結果は、重なって隠れないよう1つの通知に出す。  pyfltr: allow-comment
    await _expect(detail.locator("#detail-status")).to_be_hidden()
    await _expect(alert).not_to_contain_text("確かめられません")
    await _expect(alert).not_to_contain_text("未確認")
    await _expect(field).to_be_visible()
    await _expect(field).to_have_value("書いている途中の文")
    await _expect(field).to_be_focused()


@pytest.mark.asyncio(loop_scope="session")
async def test_input_started_while_reading_a_refused_entry_stays_open(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness, "target.md", _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    path.write_text(path.read_text(encoding="utf-8").replace("\n\n##", "\n\n追記\n\n##", 1), encoding="utf-8")
    latest = _Held("GET")
    await page.route("**/api/entries/target.md", latest)
    await _submit(page, "adopt")
    await latest.started.wait()
    await page.locator("#cancel-decision-button").click()
    field = await _start_input(page, "edit")
    latest.release.set()
    await _expect(detail.locator("#detail-alert")).to_contain_text("target.mdを採用できませんでした。")
    await _expect(field).to_be_visible()
    await _expect(field).to_have_value("書いている途中の文")
    await _expect(field).to_be_focused()
    assert wi_entries.entry_state_of(path) == "inbox"


@pytest.mark.parametrize("notified", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_retrying_a_confirmation_that_was_saved_shows_that_it_is_done(
    browser_harness: _BrowserHarness, notified: bool
) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness, "target.md", _REPORT)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    await _lose_response(page, "**/api/entries/adopt")
    await _submit(page, "confirm")
    alert = detail.locator("#detail-alert")
    await _expect(alert).to_contain_text("確かめられません")
    assert wi_entries.entry_state_of(path) == "adopted"
    if notified:
        harness.current_state.publish()
        await _expect(detail.locator("#detail-state")).to_have_attribute("data-state", "adopted")
    else:
        await page.locator("#confirm-report-button").click()
    await _expect(detail.locator("#detail-status")).to_contain_text("target.mdは、もうadoptedへ移っています。")
    await _expect(alert).to_be_hidden()
    await _expect(page.locator("#confirm-report-button")).to_be_hidden()


@pytest.mark.parametrize(("action", "moved_to"), [("adopt", "adopted"), ("adopt", "rejected"), ("reject", "adopted")])
@pytest.mark.asyncio(loop_scope="session")
async def test_decision_on_an_entry_closed_elsewhere_shows_its_state(
    browser_harness: _BrowserHarness, action: str, moved_to: str
) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness, "target.md", _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    await _open_detail_more_if_needed(page, f"#{action}-button")
    await page.locator(f"#{action}-button").click()
    await page.locator("#decision-note").fill("判断の理由")
    path.write_text(path.read_text(encoding="utf-8").replace("state: inbox", f"state: {moved_to}"), encoding="utf-8")
    await page.locator(f"#confirm-{action}-button").click()
    await _expect(detail.locator("#detail-alert")).to_have_text(
        f"target.mdは、もう{moved_to}へ移っています。書いたメモは保存していません。"
    )
    await _expect(detail.locator("#detail-state")).to_have_attribute("data-state", moved_to)
    await _expect(page.locator(f"#{action}-button")).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_list_reload_after_a_change_does_not_reuse_an_earlier_read(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    _write(harness, "target.md", _FREE_FORM_UWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    await _open(page, "target.md")
    held = _Held("GET")
    await page.route("**/api/entries?*", held)
    # 回答の保存が一覧を読み始めた後に、別の担当が項目を足す。  pyfltr: allow-comment
    await _submit(page, "answer")
    await held.started.wait()
    _write(harness, "added.md", _FREE_FORM_UWI)
    async with page.expect_response("**/api/repos?*") as repositories:
        harness.current_state.publish()
    await (await repositories.value).finished()
    held.release.set()
    await _expect(page.locator('.entry-select[data-key="added.md"]')).to_have_count(1)


@pytest.mark.asyncio(loop_scope="session")
async def test_notice_reload_after_a_change_does_not_reuse_an_earlier_read(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    held = _Held("GET")
    await page.route("**/api/uwi-notices", held)
    _write(harness, "first.md", _FREE_FORM_UWI)
    harness.current_state.publish()
    await held.started.wait()
    await _expect(page.locator('.entry-select[data-key="first.md"]')).to_have_count(1)
    _write(harness, "added.md", _FREE_FORM_UWI)
    harness.current_state.publish()
    await _expect(page.locator('.entry-select[data-key="added.md"]')).to_have_count(1)
    held.release.set()
    await page.evaluate("async () => { window.__wiState = (await import('/static/wi_state.js')).wiState; }")
    await page.wait_for_function("window.__wiState.knownEntryFilenames.has('added.md')", timeout=5000)


@pytest.mark.asyncio(loop_scope="session")
async def test_change_during_opening_is_shown_in_the_detail(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness, "target.md", _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    held = _Held("GET")
    await page.route("**/api/entries/target.md", held)
    await page.locator('.entry-select[data-key="target.md"]').click()
    await held.started.wait()
    path.write_text(path.read_text(encoding="utf-8").replace("変更操作の対象", "書き換えた題名"), encoding="utf-8")
    harness.current_state.publish()
    await _expect(page.locator(".entry-row").filter(has_text="書き換えた題名")).to_have_count(1)
    held.release.set()
    await _expect(page.locator("#detail-content")).to_contain_text("書き換えた題名")
