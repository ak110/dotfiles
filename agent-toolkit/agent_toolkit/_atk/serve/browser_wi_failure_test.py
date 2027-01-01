import re
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.serve_browser_support import _BrowserHarness, _pause_clock, _wait_connected, looped_case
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
    + uwi_thread.new_question_thread(uwi_thread.QuestionInput("変更操作の対象にしますか", (), "説明")).render()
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
        after_move="書いた内容は保存していません。必要なら、欄から控えてください。",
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
        after_move="processingへ移動したためユーザーコメントを保存できませんでした。入力は残っています。必要なら控えてください。",
    ),
    "adopt": _Operation("を採用でき", _AGENT_AWI, "#confirm-adopt-button", "**/api/entries/adopt", "#decision-note"),
    "hold": _Operation("を保留でき", _AGENT_AWI, "#hold-button", "**/api/entries/hold"),
    "priority": _Operation(
        "を変更でき",
        _AGENT_AWI,
        "#settings-button",
        "**/api/entries/target.md/settings",
        after_move="processingへ移動したため、この操作はできません。選んだ設定（priorityをhigh）は反映していません。",
    ),
    "rate": _Operation("の評価を保存でき", _AGENT_AWI, "#rate-bad-button", "**/api/entries/rate"),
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
@pytest.mark.cpu_limit(3.5, reason="1つの操作の9通りの失敗を同じサーバーとブラウザーで順に検証する")
@pytest.mark.parametrize("name", list(_OPERATIONS))
@pytest.mark.asyncio(loop_scope="session")
async def test_every_operation_treats_a_failure_the_same_way(browser_harness: _BrowserHarness, name: str) -> None:
    harness, page, operation = browser_harness, browser_harness.page, _OPERATIONS[name]
    await _pause_clock(page)
    for result in _RESPONSES:
        async with looped_case(page, f"操作: {name}、失敗種別: {result}"):
            await _verify_operation_failure(harness, page, name, operation, result)


async def _verify_operation_failure(
    harness: _BrowserHarness, page: playwright.async_api.Page, name: str, operation: _Operation, result: str
) -> None:
    path = _write(harness, "target.md", operation.content)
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
        if name == "delete":
            await _expect(page.locator("#delete-status")).to_contain_text("自動で送り直しています")
            await _expect(page.locator("#delete-status")).to_have_attribute("data-tone", "warning")
            await _expect(detail.locator("#detail-status")).to_be_hidden()
        await wait_out_resends(page, alert, f"target.md{operation.action}たか確かめられません。")
        await _expect(alert).to_contain_text(
            ("入力は残っています。" if typed else "") + "もう一度押すと、結果を確かめられます。"
        )
        await _expect(alert.get_by_role("link", name="target.md", exact=True)).to_have_count(1)
    elif result == "refused":
        alert = page.locator("#delete-alert") if name == "delete" else alert
        await _expect(alert).to_contain_text(refused if name != "delete" else refused.strip())
        await _expect(alert).to_contain_text("合成の断り")
        if name == "delete":
            await _expect(detail.locator("#detail-alert")).to_be_hidden()
            await _expect(notice).to_be_hidden()
            assert path.exists()
    elif stopped and operation.moved_to == "rejected" and result == "moved":
        await _expect(alert).to_have_text(f"target.mdは、もうrejectedへ移っています。{operation.after_move}")
    elif stopped:
        if result == "conflict-unread":
            await wait_out_resends(page, alert, "合成の競合。")
        reason = f"ほかで{operation.moved_to}へ移っています。" if result == "moved" else "合成の競合。"
        await _expect(alert).to_contain_text(
            f"{refused}{reason}{operation.after_move if result == 'moved' else operation.recovery}"
        )
    elif name == "answer":
        await _expect(alert).to_have_text("target.mdは未送信です。更新を読み、再送してください。")
        if result != "moved":
            await _expect(detail.locator("#detail-content")).to_contain_text("ほかで変えた対象")
    else:
        await _expect(alert).to_have_text(
            (
                ""
                if typed and unable
                else "target.mdは読んだ後に更新されたため、まだ処理していません。最新の内容を表示しました。"
            )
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
    if name == "delete" and result == "lost":
        await _expect(page.locator("#delete-status")).to_be_hidden()
        await page.locator("#delete-close-button").click()
        await _expect(detail.locator("#detail-alert")).to_contain_text("削除できたか確かめられません")
        await _expect(detail.locator("#detail-status")).to_be_hidden()


_REOPEN = (
    "詳細を開き直して最新の内容を読み、操作をやり直してください。書きかけの入力は、「前回の書きかけを戻す」を押すと戻ります。"
)
_UPDATED = "外部で項目が更新されました。"
_SHOWN = _UPDATED + "最新の内容を表示しました。書いた内容は残っています。"
_WAIT = "target.mdは読んだ後に更新されたため、まだ処理していません。"
_RETRY = _WAIT + "最新の内容を表示しました。読んでから、もう一度操作してください。"
_KEEP = "入力は残っています。必要なら控えてください。"
_UNSAVED = "書いた内容は保存していません。必要なら、欄から控えてください。"
_UNAPPLIED = "選んだ設定（priorityをhigh）は反映していません。"
_EVACUATE = "本文をコピーして退避してください。最新の本文を読み込んでも添付の変更は残ります。"


class _Standing(typing.NamedTuple):
    moved_to: str
    notified: tuple[str, str, str]
    refused: tuple[str, str, str]
    stops_on_change: bool = False


# 列は、本文が変わった時、送れない状態へ移った時、最初の内容へ戻った時。 pyfltr: allow-comment(判断の理由)
_STANDINGS = {
    "adopt": _Standing(
        "adopted",
        (_SHOWN, f"adoptedへ移動したため採用できません。{_KEEP}", _SHOWN),
        (
            _RETRY + "書いた内容は残っています。",
            f"target.mdは、もうadoptedへ移っています。{_UNSAVED}",
            _RETRY + "書いた内容は残っています。",
        ),
    ),
    "user-comment": _Standing(
        "processing",
        (_SHOWN, f"processingへ移動したためユーザーコメントを保存できません。{_KEEP}", _SHOWN),
        (
            _RETRY + "書いた内容は残っています。",
            f"{_WAIT}最新の内容を表示しました。processingへ移動したためユーザーコメントを保存できません。{_KEEP}",
            _RETRY + "書いた内容は残っています。",
        ),
    ),
    "save": _Standing(
        "adopted",
        (_UPDATED + _EVACUATE, _UPDATED + _EVACUATE, ""),
        (
            f"target.mdを保存できませんでした。 合成の競合。{_EVACUATE}",
            f"target.mdを保存できませんでした。 合成の競合。{_EVACUATE}",
            _WAIT + "もう一度操作してください。書いた内容は残っています。",
        ),
        stops_on_change=True,
    ),
    "whole-answer": _Standing(
        "rejected",
        (_UPDATED + _REOPEN, f"rejectedへ移動したため回答できません。{_KEEP}", ""),
        (
            f"target.mdへ回答できませんでした。 合成の競合。{_REOPEN}",
            f"target.mdは、もうrejectedへ移っています。{_UNSAVED}",
            _WAIT + "もう一度操作してください。書いた内容は残っています。",
        ),
        stops_on_change=True,
    ),
    "priority": _Standing(
        "processing",
        ("", f"processingへ移動したため、{_UNAPPLIED}", ""),
        (
            _RETRY,
            f"{_WAIT}最新の内容を表示しました。processingへ移動したため、この操作はできません。{_UNAPPLIED}",
            _RETRY,
        ),
    ),
}


# 知らせが前の段と同じ文でも次の段へ先に進まないように、画面がこの段の内容で案内を決め終えるのを待つ。 pyfltr: allow-comment(判断の理由)
async def _wait_for_latest(page: playwright.async_api.Page, content: str | None) -> None:
    await page.wait_for_function(
        """content => {
          const {currentEntry, detailLatest: {latest, missing}} = window.__wiState;
          return content === null ? !currentEntry || missing : !missing && latest?.content === content;
        }""",
        arg=content,
    )


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="1つの操作の3通りの結果を同じサーバーとブラウザーで順に検証する")
@pytest.mark.parametrize("name", list(_STANDINGS))
@pytest.mark.asyncio(loop_scope="session")
async def test_notice_and_stop_follow_the_latest_entry(browser_harness: _BrowserHarness, name: str) -> None:
    harness, page = browser_harness, browser_harness.page
    await page.clock.install()
    for outcome in ("notified", "refused", "lost"):
        async with looped_case(page, f"操作: {name}、結果: {outcome}"):
            await _verify_notice_and_stop(harness, page, name, outcome)


async def _verify_notice_and_stop(harness: _BrowserHarness, page: playwright.async_api.Page, name: str, outcome: str) -> None:
    operation, standing = _OPERATIONS[name], _STANDINGS[name]
    path = _write(harness, "target.md", operation.content)
    original = path.read_text(encoding="utf-8")
    changed = original.replace("変更操作の対象", "ほかで変えた対象")
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    alert, button = detail.locator("#detail-alert"), page.locator(operation.button)
    await page.evaluate("async () => { window.__wiState = (await import('/static/wi_state.js')).wiState; }")
    if name == "adopt":
        await page.locator("#adopt-button").click()
        await page.locator("#decision-note").fill("判断の理由")
    held = None
    if outcome == "lost":
        await lose_answers(page, operation.route, SEND_ATTEMPTS, handled=False)
    elif outcome == "refused":
        held = _Held("PUT" if name == "save" else "POST", _CONFLICT)
        await page.route(operation.route, held)
    if name != "adopt":
        await _submit(page, name.removeprefix("whole-"), press=outcome != "notified")
    elif outcome != "notified":
        await button.click()
    if outcome == "lost":
        await wait_out_resends(page, alert, "確かめられません")
    if held:
        await held.started.wait()
    typed = await page.locator(operation.field).input_value() if operation.field else ""
    expected = standing.refused if outcome == "refused" else standing.notified
    steps = [
        (changed, expected[0], standing.stops_on_change),
        (_state_text(original, standing.moved_to), expected[1], name != "priority"),
        (original, expected[2], False),
        (None, "項目が削除されました。入力は残っています。必要なら控えてから、閉じるかほかの項目へ移ってください。", True),
        (original, expected[2], False),
    ]
    for content, text, stopped in steps:
        if content is None:
            path.unlink()
        else:
            path.write_text(content, encoding="utf-8")
        if held and content == changed:
            held.release.set()
        harness.current_state.publish()
        await _wait_for_latest(page, content)
        if content is None and not typed:
            await _expect(detail).to_be_hidden()
            await _expect(page.locator("#operation-notice")).to_contain_text("target.mdは削除されたため表示できません。")
            await _expect(page.locator("#operation-notice")).to_contain_text(
                _UNAPPLIED if outcome != "lost" else "選んだ設定（priorityをhigh）が反映されたかは確かめられていません。"
            )
            return
        if outcome == "lost":
            moved = standing.moved_to in (content or "") and name != "save"
            if moved and name == "adopt":
                await _expect(alert).to_have_text(
                    "target.mdは、もうadoptedへ移っています。書いた内容が保存されたかは確かめられていません。必要なら、欄から控えてください。"
                )
            else:
                await _expect(alert).to_contain_text("確かめられません")
            await (_expect(alert).to_contain_text if content is None else _expect(alert).not_to_contain_text)(
                "項目が削除されました"
            )
            await (_expect(alert).not_to_contain_text if moved or content is None else _expect(alert).to_contain_text)(
                "もう一度"
            )
            stopped = content is None
        elif text:
            await _expect(alert).to_have_text(text)
        else:
            await _expect(alert).to_be_hidden()
        if operation.field:
            await _expect(page.locator(operation.field)).to_have_value(typed)
        if name == "priority" and standing.moved_to in (content or ""):
            await _expect(button).to_be_hidden()
            await _expect(page.locator("#detail-dialog :focus")).to_have_count(1)
        elif name == "priority":
            await _expect(page.locator("#priority-select")).to_have_value("high")
            await _expect(button).to_be_enabled()
        elif not (outcome == "lost" and name == "user-comment" and standing.moved_to in (content or "")):
            await (_expect(button).to_be_disabled if stopped else _expect(button).to_be_enabled)()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_only_the_last_operation_is_judged_in_the_open_detail(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness, "target.md", _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    alert, notices = detail.locator("#detail-alert"), detail.locator("#detail-alert .ui-notice-text")
    for operation in ("hold", "user-comment"):
        route = _OPERATIONS[operation].route
        await page.route(route, lambda route: route.fulfill(**_CONFLICT), times=1)
        await _submit(page, operation)
        await _expect(alert).to_contain_text("まだ処理していません")
        await _expect(notices).to_have_count(1)
    path.write_text(_state_text(_AGENT_AWI, "processing"), encoding="utf-8")
    harness.current_state.publish()
    await _expect(alert).to_contain_text("ユーザーコメントを保存できません")
    await _expect(alert).not_to_contain_text("もう一度")
    await _expect(notices).to_have_count(1)
    await page.locator("#cancel-detail-comment-button").click()
    await _expect(alert).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_setting_changed_elsewhere_is_not_taken_for_a_choice(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness, "target.md", _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "target.md")
    changed = _state_text(_AGENT_AWI.replace("変更操作の対象", "ほかで変えた対象"), "inbox")
    changed = re.sub(r"(?m)^target_repo: .*$", "target_repo: github.com/example/moved", changed)
    path.write_text(changed, encoding="utf-8")
    harness.current_state.publish()
    await _expect(detail.locator("#detail-content")).to_contain_text("ほかで変えた対象")
    await _expect(page.locator("#destination-select")).to_have_value("github.com/example/moved")
    await _expect(page.locator("#settings-button")).to_be_disabled()
    path.write_text(_state_text(changed, "processing"), encoding="utf-8")
    harness.current_state.publish()
    await _expect(page.locator("#settings-button")).to_be_hidden()
    await _expect(detail.locator("#detail-alert")).to_be_hidden()


# 最後の操作・開いている入力・届いた内容・届いた知らせの全部の組で`decideDetail`を呼び、
# (組, 止めたか, 警告, 知らせ, 続けられるか, 確かか, [×で閉じた後の警告, 次の変更は出るか])を返す。
# pyfltr: allow-comment(判断の理由)
_DECIDE_ALL = """async () => {
  const {decideDetail, inputOf} = await import('/static/wi_detail_standing.js');
  const read = {filename: 'target.md', kind: 'awi', state: 'inbox', content: '前', priority: 'normal', user_comment_editable: true};
  const settable = ({state}) => state === 'inbox';
  const same = latest => latest.priority === 'high';
  const text = '合成の失敗。もう一度押してください。';
  const failed = {fact: '合成の失敗。', text, before: read};
  const results = {
    none: null, dropped: null, conflict: {...failed, kind: 'conflict', fact: '合成の競合。'},
    'conflict-gone': {...failed, kind: 'conflict', fact: '合成の競合。', gone: true},
    'conflict-again': {...failed, kind: 'conflict', fact: '合成の競合。', uncertain: true},
    refused: failed, gone: {...failed, gone: true}, interrupted: {...failed, uncertain: true},
    lost: {...failed, kind: 'lost', uncertain: true}, checked: {...failed, kind: 'lost', uncertain: true, checked: true},
    same: {...failed, kind: 'conflict', fact: '合成の競合。', moved: same, settled: '同じ設定に変わっています'}
  };
  const inputs = {none: [], edit: ['edit', 'processing'], comment: ['user-comment', 'processing'],
    note: ['decide-adopt', 'adopted'], settings: []};
  const rows = [];
  for (const [operation, result] of Object.entries(results)) {
    for (const [name, [mode, movedTo = 'processing']] of Object.entries(inputs)) {
      const input = mode ? inputOf(mode, read) : null;
      const available = input?.sendable ?? settable;
      const priority = operation === 'same' ? 'high' : 'normal';
      const unchanged = {...read, priority}, changed = {...unchanged, content: '後'};
      const moved = {...changed, state: movedTo, user_comment_editable: false};
      for (const [arrived, latest] of Object.entries({unchanged, changed, moved, deleted: unchanged, unread: unchanged})) {
        const entry = input?.rewrites ? read : latest;
        const asking = ['dropped', 'lost', 'checked'].includes(operation);
        const material = {
          entry, latest, missing: arrived === 'deleted', unread: arrived === 'unread', input, typed: Boolean(input), asking,
          chosen: name === 'settings' ? {priority: 'high'} : {}, chosenSent: false
        };
        const {told: dismissed} = decideDetail(material);
        const next = {...material, missing: false, unread: false, latest: {...latest, content: '次', state: latest.state === 'adopted' ? 'rejected' : 'adopted'}};
        const closed = [decideDetail({...material, dismissed}).alert,
          decideDetail({...next, dismissed}).alert === decideDetail(next).alert];
        for (const news of ['', 'updated', 'deleteClosed']) {
          const decided = decideDetail({
            ...material, news: {[news]: true}, result: result && {...result, available, typed: Boolean(input), inputMode: mode}
          });
          rows.push([[operation, name, arrived, news], decided.stopped, decided.alert, decided.info,
            arrived !== 'deleted' && available(latest), !asking && !result?.uncertain, closed]);
        }
      }
    }
  }
  return rows;
}"""


@pytest.mark.asyncio(loop_scope="session")
async def test_every_combination_gets_one_consistent_guide(browser_harness: _BrowserHarness) -> None:
    await browser_harness.page.goto(browser_harness.base_url + "/")
    rows = await browser_harness.page.evaluate(_DECIDE_ALL)
    assert len(rows) == 11 * 5 * 5 * 3
    problems = []
    for case, stopped, alert, info, possible, certain, (after_closing, next_shown) in rows:
        operation, name, arrived, news = case
        deleting = "詳細を確認し、削除操作をやり直してください。"
        shown = alert + info
        sentences = [item for item in shown.split("。") if item]
        chosen = name == "settings" and operation != "same"
        rules = {
            "できないのに押し直す案内": possible
            or not any(word in shown.replace(deleting, "") for word in ("もう一度", "やり直して")),
            "更新を隠す": news != "updated"
            or name not in ("comment", "note")
            or operation == "same"
            or stopped
            or not possible
            or "最新の内容を表示しました" in alert,
            "結果が分からないのに外部の更新と言い切る": certain or news != "updated" or stopped or "外部で項目が" not in shown,
            "操作の結果と削除のやり直しが並ぶ": operation in ("none", "dropped") or deleting not in shown,
            "閉じた知らせが出直す": not after_closing,
            "閉じた後の変更を隠す": next_shown,
            "止めたのに押し直す案内": not stopped or "もう一度" not in shown,
            "止めた理由がない": not stopped or any(word in alert for word in ("削除されました", "へ移", "更新", "競合")),
            "書いた内容の控え方がない": not stopped
            or name in ("none", "settings")
            or any(word in alert for word in ("控え", "コピー", "書きかけ")),
            "選んだ設定に触れない": not chosen or possible and not stopped or "設定" in alert,
            "不確かなのに言い切る": certain
            or not any(word in shown for word in ("まだ処理していません", "保存していません", "反映していません")),
            "同じ設定なのに反映していないと示す": operation != "same" or "反映していません" not in shown,
            "移って断られたことを2回示すか、別の理由を隠す": operation not in ("refused", "gone", "conflict-gone")
            or arrived != "moved"
            or possible
            or name not in ("edit", "comment", "note")
            or any(word in shown for word in ("合成の失敗", "読んだ後に更新")) == (operation == "refused"),
            "一致しないか重なる知らせ": len(sentences) == len(set(sentences))
            and not ("できません" in shown and "もう一度" in shown)
            and not ("もう" in info and "まだ" in alert),
        }
        problems += [(case, rule, alert, info) for rule, kept in rules.items() if not kept]
    assert {rule for _case, rule, *_shown in problems} == set(), problems[:5]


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
        f"{state}へ移動したため{label}できません。入力は残っています。必要なら控えてください。"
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
