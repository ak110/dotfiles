import asyncio
import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk.wi import entries as wi_entries
from agent_toolkit._testing.screen_order import stale_screen
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _observe_screen_requests,
    _wait_connected,
    _wait_screen_requests_consumed,
    assert_screen_layout,
)
from agent_toolkit._testing.serve_browser_transport import SEND_ATTEMPTS, lose_answers, routed_responses, wait_out_resends
from agent_toolkit._testing.serve_browser_wi_support import (
    _AGENT_AWI,
    _DETAIL_MUTATION_CASES,
    _FREE_FORM_UWI,
    _REPORT,
    _allow_asking,
    _Held,
    _hold_asking,
    _open,
    _open_detail_more_if_needed,
    _start_input,
    _state_text,
    _submit,
    _wait_for_asked_answer,
    _write,
)

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect


@routed_responses
@pytest.mark.cpu_limit(3.5, reason="7通りの応答喪失後の入力維持を同じサーバーとブラウザーで順に検証する")
@pytest.mark.asyncio(loop_scope="session")
async def test_input_started_after_a_lost_response_stays_open_when_an_update_arrives(
    browser_harness: _BrowserHarness,
) -> None:
    harness, page = browser_harness, browser_harness.page
    await page.clock.install()
    cases = (
        ("hold", "edit", "hold"),
        ("hold", "comment", "hold"),
        ("hold", "note", "hold"),
        ("priority", "edit", "inbox"),
        ("adopt", "edit", "adopted"),
        ("adopt", "note", "adopted"),
        ("confirm", "edit", "adopted"),
    )
    for operation, typed, state in cases:
        try:
            await _verify_input_started_after_lost_response(harness, page, operation, typed, state)
            await assert_screen_layout(page)
        except BaseException as error:
            error.add_note(f"操作: {operation}、入力: {typed}、状態: {state}")
            raise
        finally:
            await page.unroute_all(behavior="ignoreErrors")
            await page.evaluate("localStorage.clear()")


async def _verify_input_started_after_lost_response(
    harness: _BrowserHarness, page: playwright.async_api.Page, operation: str, typed: str, state: str
) -> None:
    _write(harness, "target.md", _REPORT if operation == "confirm" else _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    path = {"priority": "target.md/settings", "confirm": "adopt"}.get(operation, operation)
    await lose_answers(page, f"**/api/entries/{path}", SEND_ATTEMPTS)
    await _hold_asking(page)
    await _submit(page, operation)
    alert = detail.locator("#detail-alert")
    await wait_out_resends(page, alert, "確かめられません")
    if operation == "adopt" and typed != "note":
        await page.locator("#cancel-decision-button").click()
    field = await _start_input(page, typed)
    await _allow_asking(page)
    harness.current_state.publish()
    row = page.locator('.entry-row:has([data-key="target.md"])')
    if state == "adopted":
        await _expect(row).to_have_count(0)
    else:
        await _expect(row).to_contain_text(state)
    done = {"priority": "にしました", "confirm": "確認済みにしました", "adopt": "採用しました"}.get(operation, "保留しました")
    await _expect(detail.locator(".ui-toast")).to_contain_text(done)
    await _expect(alert).not_to_contain_text("もう一度")
    await _expect(field).to_be_visible()
    await _expect(field).to_have_value("書いている途中の文")
    await _expect(field).to_be_focused()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_operation_stays_busy_while_reading_the_latest_entry(browser_harness: _BrowserHarness) -> None:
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
    confirm = page.locator("#confirm-adopt-button")
    await _expect(confirm).to_have_attribute("aria-busy", "true")
    await _expect(page.locator("#decision-note")).to_be_disabled()
    latest.release.set()
    await _expect(detail.locator("#detail-alert")).to_contain_text("読んでから、もう一度操作してください。")
    await _expect(detail.locator("#detail-content")).to_contain_text("追記")
    await _expect(confirm).to_be_enabled()
    assert wi_entries.entry_state_of(path) == "inbox"


_UNANSWERED = ["confirm", "priority", "save", "answer", "user-comment", "adopt", "reject", "hold", "unhold", "return-to-inbox"]


async def _submit_unanswered(
    harness: _BrowserHarness, operation: str, *, handled: bool, install_clock: bool = True
) -> tuple[pathlib.Path, list[str]]:
    page = harness.page
    case = _DETAIL_MUTATION_CASES.get(operation)
    content = case.content if case else _REPORT if operation == "confirm" else _AGENT_AWI
    path = _write(harness, "target.md", content, case.state if case else "inbox")
    if install_clock:
        await page.clock.install()
    await page.goto(harness.base_url + "/?filename=target.md")
    await _expect(page.locator("#detail-dialog")).to_be_visible()
    await _wait_connected(page)
    route = {"priority": "**/api/entries/target.md/settings", "confirm": "**/api/entries/adopt"}
    sent = await lose_answers(page, case.route if case else route[operation], SEND_ATTEMPTS, handled=handled)
    await _submit(page, operation)
    return path, sent


@routed_responses
@pytest.mark.cpu_limit(2.5, reason="5通りの未応答操作の更新反映を同じサーバーとブラウザーで順に検証する")
@pytest.mark.parametrize(
    "operations",
    [tuple(_UNANSWERED[:5]), tuple(_UNANSWERED[5:])],
    ids=["first-half", "second-half"],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_unanswered_operation_shows_its_result_when_an_update_arrives(
    browser_harness: _BrowserHarness, operations: tuple[str, ...]
) -> None:
    harness, page = browser_harness, browser_harness.page
    await page.clock.install()
    for operation in operations:
        try:
            _path, sent = await _submit_unanswered(harness, operation, handled=True, install_clock=False)
            case = _DETAIL_MUTATION_CASES.get(operation)
            done = case.message if case else {"confirm": "確認済みにしました", "priority": "highにしました"}[operation]
            answered = operation == "answer"
            shown = page.locator("#detail-announcement" if answered else "#operation-notice-message")
            await _wait_for_asked_answer(harness, shown, done)
            await _expect(page.locator("#detail-dialog")).to_be_visible(visible=answered)
            await _expect(page.locator("#detail-alert")).to_be_hidden()
            assert len(sent) == SEND_ATTEMPTS and len(set(sent)) == 1
            await assert_screen_layout(page)
        except BaseException as error:
            error.add_note(f"操作: {operation}")
            raise
        finally:
            await page.unroute_all(behavior="ignoreErrors")
            await page.evaluate("localStorage.clear()")
            await page.goto("about:blank")


@routed_responses
@pytest.mark.parametrize("browser_harness", ["/atk"], indirect=True)
@pytest.mark.asyncio(loop_scope="session")
async def test_unanswered_operation_shows_its_result_under_a_published_prefix(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    _path, sent = await _submit_unanswered(harness, "hold", handled=True)
    await _wait_for_asked_answer(harness, page.locator("#operation-notice-message"), "保留しました")
    assert len(sent) == SEND_ATTEMPTS


@routed_responses
@pytest.mark.parametrize("closes", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_unanswered_delete_shows_its_result_when_its_own_change_arrives(
    browser_harness: _BrowserHarness, closes: bool, request: pytest.FixtureRequest
) -> None:
    harness, page = browser_harness, browser_harness.page
    await harness.current_state.start_async(asyncio.get_running_loop())
    request.addfinalizer(harness.current_state.stop)
    path = _write(harness, "target.md", _AGENT_AWI)
    await page.clock.install()
    await page.goto(harness.base_url + "/?filename=target.md")
    await _expect(page.locator("#detail-dialog")).to_be_visible()
    await _wait_connected(page)
    sent = await lose_answers(page, "**/api/entries/remove", SEND_ATTEMPTS)
    await _open_detail_more_if_needed(page, "#delete-button")
    await page.locator("#delete-button").click()
    await page.locator("#delete-submit-button").click()
    await _expect(page.locator("#delete-status")).to_contain_text("自動で送り直しています")
    if closes:
        await page.locator("#delete-close-button").click()
        await page.locator("#detail-close-button").click()
    notice = page.locator("#operation-notice-message")
    async with asyncio.timeout(20):
        while "削除しました" not in (await notice.text_content() or ""):
            await page.clock.run_for(1_000)
            await asyncio.sleep(0.2)
    await _expect(notice).not_to_contain_text("確かめられません")
    await _expect(notice).not_to_contain_text("表示できません")
    await _expect(page.locator("#detail-dialog")).to_be_hidden()
    assert len(sent) == SEND_ATTEMPTS and not path.exists()


@routed_responses
@pytest.mark.parametrize(("action", "state"), [("adopt", "adopted"), ("reject", "rejected")])
@pytest.mark.asyncio(loop_scope="session")
async def test_press_after_a_lost_record_tells_the_reached_state(
    browser_harness: _BrowserHarness, action: str, state: str
) -> None:
    harness, page = browser_harness, browser_harness.page
    path, sent = await _submit_unanswered(harness, action, handled=False)
    path.write_text(_state_text(_AGENT_AWI, state), encoding="utf-8")
    alert, status = page.locator("#detail-alert"), page.locator("#detail-status")
    await _wait_for_asked_answer(harness, status, f"もう{state}へ移っています")
    await _expect(alert).to_be_hidden()
    await page.locator(f"#confirm-{action}-button").click()
    await _expect(status).to_contain_text(f"もう{state}へ移っています")
    await _expect(alert).to_be_hidden()
    assert len(sent) == SEND_ATTEMPTS


@routed_responses
@pytest.mark.parametrize(("action", "state"), [("adopt", "adopted"), ("reject", "rejected")])
@pytest.mark.asyncio(loop_scope="session")
async def test_saved_decision_shows_its_state_after_the_server_restarts(
    browser_harness: _BrowserHarness, action: str, state: str
) -> None:
    harness, page = browser_harness, browser_harness.page
    path, sent = await _submit_unanswered(harness, action, handled=True)
    status, alert, shown = (page.locator(name) for name in ("#detail-status", "#detail-alert", "#detail-state"))
    await _expect(status).to_contain_text("自動で送り直しています")
    await harness.restart()
    path.write_text(path.read_text(encoding="utf-8") + "\n再起動の後の追記\n", encoding="utf-8")
    await _wait_for_asked_answer(harness, status, f"もう{state}へ移っています")
    await _expect(alert).to_be_hidden()
    await _expect(shown).to_have_text(state)
    await _expect(shown).to_have_attribute("data-state", state)
    await page.locator(f"#confirm-{action}-button").click()
    await _expect(status).to_contain_text(f"もう{state}へ移っています")
    await _expect(shown).to_have_text(state)
    await page.locator("#cancel-decision-button").click()
    await _expect(shown).to_have_text(state)
    await _expect(page.locator("#detail-content")).to_contain_text("再起動の後の追記")
    await _expect(page.locator("#return-to-inbox-button")).to_have_js_property("hidden", False)
    await _expect(page.locator(f"#{action}-button")).to_be_hidden()
    assert len(sent) == SEND_ATTEMPTS and wi_entries.entry_state_of(path) == state


@pytest.mark.parametrize("typed", ["edit", "comment", "note", "answer"])
@pytest.mark.asyncio(loop_scope="session")
async def test_input_keeps_its_place_while_the_shown_state_follows_an_update(
    browser_harness: _BrowserHarness, typed: str
) -> None:
    harness, page = browser_harness, browser_harness.page
    lines = "\n\n".join(f"段落{number}" for number in range(60))
    content = _FREE_FORM_UWI if typed == "answer" else _AGENT_AWI
    heading = "方針はどうするか？" if typed == "answer" else "# 変更操作の対象"
    path = _write(harness, "target.md", content.replace(heading, f"{heading}\n\n{lines}"))
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    if typed == "answer":
        field = page.locator("#answer-input")
        await field.fill("書いている途中の文")
    else:
        field = await _start_input(page, typed)
    place = """field => {
      const body = document.querySelector('#detail-dialog-body');
      return [field.value, field.selectionStart, field.selectionEnd, document.activeElement === field,
        Math.round(field.getBoundingClientRect().top), body.scrollTop > 0];
    }"""
    await field.evaluate("field => { field.focus(); field.setSelectionRange(3, 5); }")
    before = await measure(field, place)
    path.write_text(_state_text(path.read_text(encoding="utf-8"), "hold"), encoding="utf-8")
    harness.current_state.publish()
    await _expect(detail.locator("#detail-state")).to_have_text("hold")
    await _expect(detail.locator("#detail-state")).to_have_attribute("data-state", "hold")
    await _expect(detail.locator("#detail-alert")).to_contain_text("外部で項目が更新されました")
    assert await measure(field, place) == before


@routed_responses
@pytest.mark.parametrize("operation", ["hold", "adopt", "save"])
@pytest.mark.asyncio(loop_scope="session")
async def test_operation_without_a_record_is_not_run_when_an_update_arrives(
    browser_harness: _BrowserHarness, operation: str
) -> None:
    harness, page = browser_harness, browser_harness.page
    path, sent = await _submit_unanswered(harness, operation, handled=False)
    before = path.read_text(encoding="utf-8")
    alert = page.locator("#detail-alert")
    await _wait_for_asked_answer(harness, alert, "今の内容を確かめ、反映されていなければもう一度操作してください。")
    await _expect(alert).not_to_contain_text("もう一度押すと")
    assert len(sent) == SEND_ATTEMPTS
    assert path.read_text(encoding="utf-8") == before


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_press_on_an_entry_moved_elsewhere_is_explained(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness, "target.md", _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    await _open_detail_more_if_needed(page, "#hold-button")
    latest = _Held("GET")
    await page.route("**/api/entries/target.md", latest)
    path.write_text(_state_text(_AGENT_AWI, "hold"), encoding="utf-8")
    harness.current_state.publish()
    await latest.started.wait()
    await page.locator("#hold-button").click()
    latest.release.set()
    await _expect(detail.locator("#detail-status")).to_contain_text("target.mdは、もうholdへ移っています。")
    await _expect(page.locator("#unhold-button")).to_be_visible()


@stale_screen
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
        f"target.mdは、もう{moved_to}へ移っています。書いた内容は保存していません。必要なら、欄から控えてください。"
    )
    await _expect(page.locator("#decision-note")).to_have_value("判断の理由")
    await _expect(page.locator(f"#confirm-{action}-button")).to_be_disabled()
    await _expect(detail.locator("#detail-state")).to_have_attribute("data-state", moved_to)
    await _expect(page.locator(f"#{action}-button")).to_be_hidden()


@stale_screen
@routed_responses
@pytest.mark.parametrize(
    ("action", "moved_to", "observed", "note"),
    [
        ("adopt", "adopted", "", "1行目の理由\n\n3行目の理由"),
        ("reject", "rejected", "", "1行目の理由\n\n3行目の理由"),
        ("adopt", "adopted", "observed_by: other.md\n", "1行だけの理由"),
        ("adopt", "adopted", "observed_by: other.md\n", "1行目の理由\n\n3行目の理由"),
    ],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_note_already_saved_elsewhere_is_not_reported_as_lost(
    browser_harness: _BrowserHarness, action: str, moved_to: str, observed: str, note: str
) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness, "target.md", _AGENT_AWI.replace("---\n", f"---\n{observed}", 1))
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    await _open_detail_more_if_needed(page, f"#{action}-button")
    await page.locator(f"#{action}-button").click()
    await page.locator("#decision-note").fill(note)
    reply = await page.request.post(f"{harness.base_url}/api/entries/{action}", data={"filenames": ["target.md"], "note": note})
    assert reply.ok
    await page.locator(f"#confirm-{action}-button").click()
    assert all(line in path.read_text(encoding="utf-8") for line in note.split("\n"))
    moved = f"target.mdは、もう{moved_to}へ移っています。"
    await _expect(detail).to_contain_text(moved)
    await _expect(detail).not_to_contain_text("書いた内容は保存していません。")
    await _expect(page.locator("#detail-dialog-body")).to_be_focused()


@routed_responses
@pytest.mark.parametrize("opened", [False, True], ids=["list", "detail"])
@pytest.mark.asyncio(loop_scope="session")
async def test_failure_after_closing_the_creation_dialog_is_reported(browser_harness: _BrowserHarness, opened: bool) -> None:
    harness, page = browser_harness, browser_harness.page
    _write(harness, "next.md", _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    notice, detail = page.locator("#operation-notice"), page.locator("#detail-dialog")
    for code, reason in (("refused", "合成の理由"), ("sync_incomplete", "合成の理由。")):
        payload = {"error": reason, "next_action": "合成の復旧案内", "code": code}
        held = _Held("POST", {"status": 403, "json": payload})
        await page.route("**/api/entries", held)
        await page.locator("#create-button").click()
        await page.locator("#create-content").fill("---\ntarget_repo: example/repo\n---\n\n合成の本文")
        await page.locator("#create-submit-button").click()
        await held.started.wait()
        await _expect(page.locator("#create-content")).to_be_disabled()
        await page.locator("#create-close-button").click()
        if opened:
            await _open(page, "next.md")
        held.release.set()
        shown = detail.locator("#detail-alert") if opened else notice
        await _expect(shown).to_contain_text("合成の理由。次の操作: 合成の復旧案内")
        failed = "項目を追加できませんでした。"
        await (_expect(shown).to_contain_text if code == "refused" else _expect(shown).not_to_contain_text)(failed)
        if opened:
            await detail.locator("#detail-close-button").click()
        await page.get_by_role("button", name="操作通知を閉じる").click()
        await _expect(notice).to_be_hidden()
        await page.unroute("**/api/entries", held)
