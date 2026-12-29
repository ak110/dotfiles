import asyncio
import functools
import json
import pathlib
import re

import playwright.async_api
import pytest

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.wi import entries as wi_entries
from agent_toolkit._atk.wi import frontmatter, uwi_thread
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.screen_order import counted_reads
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _hold_route,
    _observe_screen_requests,
    _open_filters,
    _pause_clock,
    _step_read_retry,
    _wait_connected,
    _wait_read_retry,
    _wait_wi_initial_load,
    retry_pressed,
    watch_retry_presses,
)
from agent_toolkit._testing.serve_browser_transport import (
    SEND_ATTEMPTS,
    lose_answers,
    routed_responses,
    server_started_long_ago,
    wait_out_resends,
)
from agent_toolkit._testing.serve_browser_wi_support import (
    _allow_asking,
    _hold_asking,
    _restore_draft,
    _wait_for_asked_answer,
)

pytestmark = [pytest.mark.browser]


def _question(root: pathlib.Path, filename: str, *, repo: str = "a") -> pathlib.Path:
    path = wi_entry_files.entry_path(root, filename)
    path.write_text(
        f"---\ntype: uwi\nstate: hold\ntarget_repo: github.com/example/{repo}\n"
        "question_type: yes-no\n---\n\n"
        "## 質問\n\nこの方針で進めてよいか？\n\n## 回答\n\n"
        "<!-- ユーザーはこの行以降に回答を追記する -->\n",
        encoding="utf-8",
    )
    return path


def _report(root: pathlib.Path, filename: str, *, state: str = "inbox") -> pathlib.Path:
    path = wi_entry_files.entry_path(root, filename)
    path.write_text(
        f"---\ntype: uwi\nstate: {state}\ntarget_repo: github.com/example/a\nquestion_type: report\n---\n\n"
        "# 報告: 表示名を短くしました\n\n一覧の表示名を短くした。\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.asyncio(loop_scope="session")
async def test_report_is_confirmed_from_waiting_and_normal_views(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    wi_entry_files.entry_path(harness.root, "question.md").unlink()
    waiting_report = _report(harness.root, "20200101-000000-001.md", state="hold")
    question = _question(harness.root, "20200101-000000-002.md")
    normal_report = _report(harness.root, "20200101-000000-003.md")
    page = harness.page
    expect = playwright.async_api.expect
    detail = page.locator("#detail-dialog")
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await expect(page.locator(".entry-select")).to_have_count(3)
    await page.locator(f'.entry-select[data-key="{waiting_report.name}"]').click()
    await expect(detail.locator("#detail-filename")).to_have_text(waiting_report.name)
    await expect(detail.locator("#answer-panel")).to_have_attribute("aria-label", "報告の確認")
    await expect(detail.locator("#adopt-button")).to_be_hidden()
    await expect(detail.locator("#answer-input")).to_be_hidden()
    await detail.get_by_role("button", name="確認した", exact=True).click()
    await expect(detail.locator("#detail-state")).to_have_attribute("data-state", "adopted")
    await expect(detail.locator("#detail-filename")).to_have_text(waiting_report.name)
    await expect(detail.locator("#confirm-report-button")).to_be_hidden()
    await expect(detail.locator("#waiting-next-button")).to_be_focused()
    await expect(detail.locator("#waiting-progress")).to_have_text("判断待ち 2件")
    await detail.locator("#waiting-next-button").click()
    await expect(detail.locator("#detail-filename")).to_have_text(question.name)
    await expect(detail.locator("#answer-input")).to_be_visible()
    assert harness.operations.last_transition == ("adopt", [waiting_report.name], None)
    assert wi_entries.entry_state_of(waiting_report) == "adopted"
    assert harness.operations.answer_calls == 0
    await page.keyboard.press("Escape")
    await expect(page.locator(".entry-select")).to_have_count(2)

    await page.get_by_role("radio", name="通常表示", exact=True).check()
    await page.locator(f'.entry-select[data-key="{normal_report.name}"]').click()
    await expect(detail.locator("#answer-input")).to_be_hidden()
    await expect(detail.get_by_role("button", name="採用", exact=True)).to_be_hidden()
    await detail.get_by_role("button", name="確認した", exact=True).click()
    await expect(detail).to_be_hidden()
    await page.get_by_role("status").filter(has_text="確認済みにしました").wait_for(state="visible")
    assert wi_entries.entry_state_of(normal_report) == "adopted"
    await expect(page.locator(f'.entry-select[data-key="{normal_report.name}"]')).to_have_count(0)


@routed_responses
@pytest.mark.parametrize("outcome", ["after-move", "before-move", "refused-after-move", "refused-before-move"])
@pytest.mark.asyncio(loop_scope="session")
async def test_moving_does_not_wait_for_the_confirmation(browser_harness: _BrowserHarness, outcome: str) -> None:
    harness, page = browser_harness, browser_harness.page
    wi_entry_files.entry_path(harness.root, "question.md").unlink()
    report = _report(harness.root, "20200101-000000-001.md")
    following = _report(harness.root, "20200101-000000-002.md")
    expect = playwright.async_api.expect
    detail = page.locator("#detail-dialog")
    adopting, adopt, moving, move = (asyncio.Event() for _ in range(4))

    async def hold_adopt(route: playwright.async_api.Route) -> None:
        adopting.set()
        await adopt.wait()
        if outcome.startswith("refused"):
            await route.fulfill(status=409, json={"error": "ほかの処理が保存中です", "code": "lock_conflict"})
        else:
            await route.continue_()

    async def hold_move(route: playwright.async_api.Route) -> None:
        moving.set()
        await move.wait()
        await route.continue_()

    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{report.name}"]').click()
    await page.route("**/api/entries/adopt", hold_adopt)
    await page.route(f"**/api/entries/{following.name}", hold_move)
    await detail.locator("#confirm-report-button").click()
    await adopting.wait()
    await expect(detail.locator("#confirm-report-button")).to_have_attribute("aria-busy", "true")
    await detail.locator("#waiting-next-button").click()
    await moving.wait()
    if outcome.endswith("before-move"):
        async with page.expect_response("**/api/entries/adopt"):
            adopt.set()
        await expect(detail.locator("#confirm-report-button")).not_to_have_attribute("aria-busy", "true")
        move.set()
    else:
        move.set()
        await expect(detail.locator("#detail-filename")).to_have_text(following.name)
        await expect(detail.locator("#confirm-report-button")).to_be_enabled()
        adopt.set()
    await expect(detail.locator("#detail-filename")).to_have_text(following.name)
    if outcome.startswith("refused"):
        await expect(detail.locator("#detail-alert")).to_contain_text(f"{report.name}を確認済みにできませんでした。")
    else:
        harness.current_state.publish()
        await expect(detail.locator("#waiting-progress")).to_have_text("判断待ち 1 / 1件")
        assert wi_entries.entry_state_of(report) == "adopted"
    await expect(detail.locator("#detail-filename")).to_have_text(following.name)
    await expect(detail.locator("#confirm-report-button")).to_be_enabled()
    await expect(detail.locator("#confirm-report-button")).not_to_have_attribute("aria-busy", "true")
    assert wi_entries.entry_state_of(following) == "inbox"


@pytest.mark.asyncio(loop_scope="session")
async def test_closed_without_reply_shows_result_until_confirmed(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    question, _extra, _type = uwi_thread.question_input_from_json(
        '{"question": "どちらにしますか？", "choices": ["A", "B"], "body": "説明"}'
    )
    thread = uwi_thread.new_question_thread(question)
    body = thread.with_posts([*thread.posts, uwi_thread.user_post("何が変わりますか？")]).render()
    previous = _question(harness.root, "20200101-000000-000.md")
    closed = wi_entry_files.entry_path(harness.root, "20200101-000000-001.md")
    data = {"state": "rejected", "type": "uwi", "target_repo": "github.com/example/a", "unconfirmed_reply": True}
    closed.write_text(
        frontmatter.serialize_frontmatter(data, body + "\n## 処理結果\n\n- 見送りの理由のメモ\n"), encoding="utf-8"
    )
    page = harness.page
    expect = playwright.async_api.expect
    detail = page.locator("#detail-dialog")
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    row = page.locator(f'.entry-select[data-key="{closed.name}"]')
    entry = page.locator(".entry-row").filter(has=row)
    await expect(row).to_have_accessible_name(re.compile("、rejected、未確認の返事、"))
    await expect(row).to_have_attribute("data-unconfirmed-reply", "true")
    await expect(entry).to_have_attribute("data-terminal", "false")

    async def check_background(link: playwright.async_api.Locator, token: str) -> None:
        background, shadow, expected = await measure(
            link,
            """(link, token) => {
                const style = getComputedStyle(link.closest(".entry-row"));
                const canvas = document.createElement("canvas").getContext("2d");
                canvas.fillStyle = style.backgroundColor;
                return [canvas.fillStyle, style.boxShadow.split(style.backgroundColor).length - 1,
                        style.getPropertyValue("--color-" + token).trim()];
            }""",
            token,
        )
        assert background == expected
        assert shadow == 2

    first = page.locator(f'.entry-select[data-key="{previous.name}"]')
    for link in (first, row):
        await check_background(link, "warning-quiet")
        await link.hover()
        await check_background(link, "normal-hover")
    await first.press("Enter")
    await expect(detail).to_be_visible()
    await check_background(first, "primary-quiet")
    await detail.locator("#waiting-next-button").click()
    await expect(row).to_have_attribute("aria-current", "true")
    await check_background(row, "primary-quiet")
    await expect(detail.locator("#detail-filename")).to_have_text(closed.name)
    await expect(detail.get_by_role("heading", name="処理結果")).to_be_visible()
    await expect(detail.get_by_text("見送りの理由のメモ")).to_be_visible()
    await detail.get_by_role("button", name="確認した", exact=True).click()
    await expect(detail.locator("#confirm-report-button")).to_be_hidden()
    await expect(detail.locator("#waiting-next-button")).to_be_focused()
    assert "unconfirmed_reply" not in closed.read_text(encoding="utf-8")
    assert wi_entries.entry_state_of(closed) == "rejected"
    await page.keyboard.press("Escape")
    await _open_filters(page)
    await expect(row).to_have_attribute("data-unconfirmed-reply", "false")
    await expect(row).not_to_have_accessible_name(re.compile("未確認の返事"))
    await expect(entry).to_have_attribute("data-terminal", "true")


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_view_has_no_repository_select_and_shows_short_names(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
    page = browser_harness.page
    filename = "20200101-010000-001.md"
    tail = "unique-long-repo"
    repo = f"github.com/example/{tail}"
    _question(browser_harness.root, filename, repo=tail)
    wi_entry_files.entry_path(browser_harness.root, "question.md").unlink()
    key = config_settings.config_env_name("repositories")
    settings = {"edit": "awi", "short_name": "明示名"} if named else {"edit": "awi"}
    monkeypatch.setenv(key, json.dumps({repo: settings}))
    await page.goto(browser_harness.base_url + "/")
    expect = playwright.async_api.expect
    await _open_filters(page)
    await page.locator("#target-filter").select_option(repo)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    text = "明示名" if named else tail
    await expect(page.locator(f'.entry-row:has([data-key="{filename}"]) .target-repo-cell')).to_have_text(text)
    await expect(page.locator("#screen-wi select:visible")).to_have_count(0)
    await expect(page.locator("#wi-effective-conditions")).not_to_contain_text("target_repo")
    await expect(page.locator("#wi-state-counts")).to_be_hidden()
    copy = page.locator(f'.entry-copy[data-copy-key="entry:{filename}"]')
    await browser_harness.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=browser_harness.base_url)
    await copy.click()
    assert (await page.evaluate("navigator.clipboard.readText()")) == filename


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "保存と、ページをまたぐ前後の移動を標準キーで操作できる。実ブラウザーの観測とトレース回収が必要（CPU最大実測0.797秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_keyboard_save_and_move_across_page_boundary(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    wi_entry_files.entry_path(harness.root, "question.md").unlink()
    names = [f"20200101-000000-{index:03d}.md" for index in range(301)]
    for index, name in enumerate(names):
        _question(harness.root, name, repo="a" if index % 2 == 0 else "b")
    first_item = wi_entry_files.entry_path(harness.root, names[0])
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await playwright.async_api.expect(page.locator(".entry-select").first).to_have_attribute("data-key", first_item.name)
    await page.locator(".entry-select").first.focus()
    await page.keyboard.press("Enter")
    await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(first_item.name)
    await page.get_by_role("button", name="はい", exact=True).click()
    assert harness.operations.answer_calls == 0
    expect = playwright.async_api.expect
    answer = page.locator("#answer-input")
    previous, following = page.locator("#waiting-previous-button"), page.locator("#waiting-next-button")
    await expect(previous).to_be_disabled()
    await page.locator("#save-answer-button").focus()
    await page.keyboard.press("Enter")
    await expect(page.locator("#detail-announcement")).to_contain_text("回答しました")
    await expect(page.locator("#detail-filename")).to_have_text(first_item.name)
    assert first_item.read_text(encoding="utf-8").endswith("はい\n")
    await following.focus()
    await page.keyboard.press("Enter")
    await expect(page.locator("#detail-filename")).to_have_text(names[1])
    await expect(answer).to_have_value("")
    await previous.focus()
    await page.keyboard.press("Enter")
    await expect(page.locator("#detail-filename")).to_have_text(first_item.name)
    await expect(answer).to_have_value("はい")
    await page.keyboard.press("Escape")
    await page.locator(".entry-select").last.click()
    await expect(page.locator("#detail-filename")).to_have_text(names[299])
    await following.click()
    await expect(page.locator("#detail-filename")).to_have_text(names[300])
    await expect(page.locator("#waiting-progress")).to_have_text("判断待ち 301 / 301件")
    await expect(following).to_be_disabled()
    await previous.click()
    await expect(page.locator("#detail-filename")).to_have_text(names[299])
    await expect(page.locator("#waiting-progress")).to_have_text("判断待ち 300 / 301件")
    assert harness.operations.answer_calls == 1
    await page.keyboard.press("Escape")
    await page.get_by_role("radio", name="通常表示", exact=True).check()
    await playwright.async_api.expect(page.locator("#wi-effective-conditions")).to_be_hidden()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_edit_answered_question_saves_once_and_stays(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    answered = _question(harness.root, "20200101-000000-001.md")
    answered.write_text(answered.read_text(encoding="utf-8") + "はい\n", encoding="utf-8")
    page = harness.page
    expect = playwright.async_api.expect
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{answered.name}"]').click()
    answer = page.locator("#answer-input")
    save = page.locator("#save-answer-button")
    await expect(answer).to_have_value("はい")
    await page.get_by_role("button", name="いいえ", exact=True).click()

    started, release = asyncio.Event(), asyncio.Event()

    async def hold_answer(route: playwright.async_api.Route) -> None:
        started.set()
        await release.wait()
        await route.continue_()

    await page.route("**/api/entries/answer", hold_answer)
    await save.click()
    await started.wait()
    await expect(save).to_be_disabled()
    await page.evaluate("document.getElementById('save-answer-button').click()")
    release.set()
    await expect(page.locator("#detail-announcement")).to_contain_text("回答しました")
    await page.unroute("**/api/entries/answer", hold_answer)
    assert harness.operations.answer_calls == 1
    assert answered.read_text(encoding="utf-8").endswith("いいえ\n")
    await expect(page.locator("#detail-filename")).to_have_text(answered.name)
    await expect(answer).to_have_value("いいえ")
    await answer.fill("やはり、はい")
    await save.click()
    await expect(answer).to_be_enabled()
    assert harness.operations.answer_calls == 2
    assert answered.read_text(encoding="utf-8").endswith("やはり、はい\n")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_move_failure_keeps_input_and_can_be_retried(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    first = _question(harness.root, "20200101-000000-001.md")
    second = _question(harness.root, "20200101-000000-002.md")
    page = harness.page
    expect = playwright.async_api.expect
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{first.name}"]').click()
    answer = page.locator("#answer-input")
    following = page.locator("#waiting-next-button")
    await answer.fill("書きかけ")
    failures = 0

    async def fail_detail(route: playwright.async_api.Route) -> None:
        nonlocal failures
        failures += 1
        await route.fulfill(status=500, json={"error": "詳細の取得に失敗"})

    await page.route(f"**/api/entries/{second.name}", fail_detail)
    await following.click()
    await _wait_read_retry(lambda: failures)
    await expect(page.locator("#detail-alert")).to_contain_text("次へ移れませんでした")
    await expect(answer).to_have_value("書きかけ")
    await page.unroute(f"**/api/entries/{second.name}", fail_detail)
    await following.click()
    await expect(page.locator("#detail-filename")).to_have_text(second.name)
    await expect(answer).to_have_value("")
    await page.locator("#waiting-previous-button").click()
    await expect(page.locator("#detail-filename")).to_have_text(first.name)
    await expect(answer).to_have_value("")
    await _restore_draft(page.locator("#detail-dialog"))
    await expect(answer).to_have_value("書きかけ")
    assert harness.operations.answer_calls == 0


@routed_responses
@pytest.mark.lasting_failures
@pytest.mark.parametrize("operation", ["sync", "search", "usage"])
@pytest.mark.asyncio(loop_scope="session")
async def test_operation_failure_does_not_wait_for_the_retried_read(browser_harness: _BrowserHarness, operation: str) -> None:
    harness, page = browser_harness, browser_harness.page
    expect = playwright.async_api.expect
    reads = 0

    async def fail(route: playwright.async_api.Route) -> None:
        nonlocal reads
        reads += route.request.method == "GET"
        await route.fulfill(status=503, json={"error": "一時的な失敗"})

    await page.goto(f"{harness.base_url}/{'usage' if operation == 'usage' else ''}")
    await _wait_connected(page)
    for url in ("**/api/entries?*", "**/api/sync", "**/api/usage", "**/api/usage/refresh"):
        await page.route(url, fail)
    await page.evaluate("document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'usage', host: ''}}))")
    harness.current_state.publish()
    await _wait_read_retry(lambda: reads)
    if operation == "sync":
        await page.get_by_role("button", name="今すぐ同期", exact=True).click()
        await expect(page.get_by_role("alert").filter(has_text="Git同期に失敗しました")).to_be_visible()
    elif operation == "search":
        await page.locator("#search-input").fill("探す語")
        await expect(page.locator("#update-status")).to_contain_text("WI一覧を取得できません")
    else:
        await page.locator("#usage-refresh").click()
        await expect(page.locator("#update-status")).to_contain_text("利用枠を取得できません")


@routed_responses
@pytest.mark.parametrize("ending", ["failed", "closed"])
@pytest.mark.asyncio(loop_scope="session")
async def test_list_failure_recovers_after_an_unfinished_move(browser_harness: _BrowserHarness, ending: str) -> None:
    harness, page = browser_harness, browser_harness.page
    first = _question(harness.root, "20200101-000000-001.md")
    second = _question(harness.root, "20200101-000000-002.md")
    expect = playwright.async_api.expect
    warning = page.locator("#update-status")
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{first.name}"]').click()
    list_reads = detail_reads = 0
    moving, release = asyncio.Event(), asyncio.Event()

    async def fail_list(route: playwright.async_api.Route) -> None:
        nonlocal list_reads
        list_reads += 1
        if moving.is_set():
            await route.continue_()
        else:
            await route.fulfill(status=503, json={"error": "一時的な失敗"})

    async def hold_detail(route: playwright.async_api.Route) -> None:
        nonlocal detail_reads
        detail_reads += 1
        if ending == "closed":
            await release.wait()
        await route.fulfill(status=503, json={"error": "一時的な失敗"})

    await page.route("**/api/entries?*", fail_list)
    await page.route(f"**/api/entries/{second.name}", hold_detail)
    third = _question(harness.root, "20200101-000000-003.md")
    harness.current_state.publish()
    await _wait_read_retry(lambda: list_reads)
    await expect(warning).to_contain_text("WI一覧を取得できません")
    moving.set()
    await page.locator("#waiting-next-button").click()
    await _wait_read_retry(lambda: detail_reads, count=1)
    if ending == "closed":
        await page.locator("#detail-close-button").click()
        release.set()
    await _wait_read_retry(lambda: detail_reads)
    if ending == "failed":
        await expect(page.locator("#detail-alert")).to_contain_text("次へ移れませんでした")
        await page.locator("#detail-close-button").click()
    await expect(page.locator(f'.entry-select[data-key="{third.name}"]')).to_be_visible()
    await expect(warning).to_be_hidden()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_save_failure_and_external_change_keep_current_input(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    first = _question(harness.root, "20200101-000000-001.md")
    second = _question(harness.root, "20200101-000000-002.md")
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await playwright.async_api.expect(page.locator(".entry-select").first).to_have_attribute("data-key", first.name)
    await page.locator(".entry-select").first.click()
    await page.get_by_role("textbox", name="質問への回答", exact=True).fill("入力中の回答")

    async def fail_save(route: playwright.async_api.Route) -> None:
        await route.fulfill(status=409, json={"code": "edit_conflict", "error": "外部更新"})

    await page.route("**/api/entries/answer", fail_save)
    await page.locator("#save-answer-button").click()
    await playwright.async_api.expect(page.locator("#detail-alert")).to_contain_text(
        "まだ処理していません。もう一度操作してください。"
    )
    await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(first.name)
    await playwright.async_api.expect(page.locator("#answer-input")).to_have_value("入力中の回答")
    await page.unroute("**/api/entries/answer", fail_save)
    first.unlink()
    harness.current_state.publish("changed")
    await playwright.async_api.expect(page.locator("#detail-alert")).to_contain_text("削除されました")
    await playwright.async_api.expect(page.locator("#answer-input")).to_have_value("入力中の回答")
    await page.locator("#waiting-next-button").click()
    await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(second.name)
    await playwright.async_api.expect(page.locator("#answer-input")).to_have_value("")
    assert harness.operations.answer_calls == 0


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_initial_loading_finishing_during_answer_keeps_waiting_navigation(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    first = _question(harness.root, "20200101-000000-001.md")
    second = _question(harness.root, "20200101-000000-002.md")
    page = harness.page
    initial_started, initial_release = asyncio.Event(), asyncio.Event()
    answer_started, answer_release = asyncio.Event(), asyncio.Event()

    async def hold_initial(route: playwright.async_api.Route) -> None:
        initial_started.set()
        await initial_release.wait()
        await route.continue_()

    async def hold_answer(route: playwright.async_api.Route) -> None:
        answer_started.set()
        await answer_release.wait()
        await route.continue_()

    await page.route("**/api/uwi-notices", hold_initial)
    await page.route("**/api/entries/answer", hold_answer)
    try:
        await page.goto(harness.base_url + "/")
        await initial_started.wait()
        await page.get_by_role("radio", name="判断待ち", exact=True).check()
        await playwright.async_api.expect(page.locator(".entry-select").first).to_have_attribute("data-key", first.name)
        await page.locator(".entry-select").first.click()
        await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(first.name)
        await page.get_by_role("button", name="はい", exact=True).click()
        await page.locator("#save-answer-button").click()
        await answer_started.wait()
        initial_release.set()
        await _wait_connected(page)
        answer_release.set()
        await playwright.async_api.expect(page.locator("#detail-announcement")).to_contain_text("回答しました")
        await page.locator("#waiting-next-button").click()
        await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(second.name)
        assert harness.operations.answer_calls == 1
        assert first.read_text(encoding="utf-8").endswith("はい\n")
    finally:
        initial_release.set()
        answer_release.set()


@counted_reads
@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_deleted_after_retry_clears_common_notice(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    first = _question(harness.root, "20200101-000000-001.md")
    _question(harness.root, "20200101-000000-002.md")
    page = harness.page
    await _observe_screen_requests(page)
    await page.goto(harness.base_url + "/")
    # 遅れた購読の読み直しが重なると、再取得がその完了を待つ。 pyfltr: allow-comment(判断の理由)
    await _wait_wi_initial_load(page)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await playwright.async_api.expect(page.locator(".entry-select").first).to_have_attribute("data-key", first.name)
    await page.locator(".entry-select").first.click()
    await page.locator("#answer-input").fill("入力中の回答")
    attempts = 0

    async def fail_then_missing(route: playwright.async_api.Route) -> None:
        nonlocal attempts
        attempts += 1
        await route.fulfill(status=503 if attempts <= 2 else 404)

    await page.route(f"**/api/entries/{first.name}", fail_then_missing)
    await _pause_clock(page)
    harness.current_state.publish("changed")
    notice = page.locator("#update-status")
    expect = playwright.async_api.expect
    await _step_read_retry(page, lambda: attempts)
    await expect(notice).to_contain_text("WIの詳細を取得できません。")
    await notice.get_by_role("button", name="再取得").click()
    await page.clock.run_for(100)
    await expect(page.locator("#detail-alert")).to_contain_text("削除されました")
    await expect(notice).to_be_hidden()
    await expect(page.locator("#answer-input")).to_have_value("入力中の回答")
    await expect(page.locator("#waiting-next-button")).to_be_enabled()
    assert attempts == 3


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("lookup_without_retry", [False, True], ids=["recent-retry", "old-reference"])
async def test_waiting_save_response_lost_keeps_confirmation_in_reach(
    browser_harness: _BrowserHarness, lookup_without_retry: bool
) -> None:
    harness = browser_harness
    name = "20200101-010000-001.md" if lookup_without_retry else "20261128-010000-001.md"
    path = _question(harness.root, name)
    page = harness.page
    await _observe_screen_requests(page)
    await page.clock.install()
    await page.goto(harness.base_url + "/")
    await _wait_wi_initial_load(page)
    if lookup_without_retry:
        await page.get_by_role("radio", name="条件検索", exact=True).check()
        await _open_filters(page)
        await page.locator("#period-filter").select_option("2w")
        await page.locator("#answer-filter").select_option("no")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{name}"]').click()
    await page.get_by_role("button", name="はい", exact=True).click()
    sent = await lose_answers(page, "**/api/entries/answer", SEND_ATTEMPTS)
    await _hold_asking(page)
    submit = page.locator("#save-answer-button")
    await submit.click()
    alert = page.locator("#detail-alert")
    expect = playwright.async_api.expect
    await wait_out_resends(page, alert, "入力は残っています。もう一度押す")
    await expect(page.locator("#answer-input")).to_have_value("はい")
    saved = path.read_text(encoding="utf-8")
    assert saved.endswith("はい\n")
    if lookup_without_retry:
        link = alert.get_by_role("link", name=name, exact=True)
        await expect(link).to_have_attribute("href", f"/?filename={name}")
        await link.press("Enter")
        reference = page.locator(".wi-reference-dialog[open]")
        await expect(reference.get_by_text("はい", exact=True)).to_be_visible()
        await reference.get_by_role("button", name="閉じる", exact=True).click()
        await expect(link).to_be_focused()
        await expect(page.locator("#answer-input")).to_have_value("はい")
        await page.keyboard.press("Escape")
        await expect(page.locator("#detail-dialog")).to_be_hidden()
        await page.get_by_role("radio", name="条件検索", exact=True).check()
        await expect(page.locator("#period-filter")).to_have_value("2w")
        await expect(page.locator("#answer-filter")).to_have_value("no")
    else:
        await submit.click()
        await expect(page.locator("#detail-announcement")).to_contain_text("回答しました")
        assert len(sent) == SEND_ATTEMPTS + 1 and len(set(sent)) == 1
        await expect(alert).to_be_hidden()
        await expect(page.locator("#detail-filename")).to_have_text(name)

    assert path.read_text(encoding="utf-8") == saved


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("gives_up", [False, True], ids=["resend", "update"])
async def test_waiting_lost_response_preserves_external_conflict(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch, gives_up: bool
) -> None:
    server_started_long_ago(monkeypatch)
    harness = browser_harness
    path = _question(harness.root, "20200101-010000-001.md")
    _question(harness.root, "20200101-010000-002.md")
    page = harness.page
    await page.clock.install()
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{path.name}"]').click()
    expect = playwright.async_api.expect
    await _wait_connected(page)
    await page.get_by_role("button", name="はい", exact=True).click()
    submit, alert = page.locator("#save-answer-button"), page.locator("#detail-alert")
    before = path.read_text(encoding="utf-8")

    async def answer_elsewhere() -> None:
        path.write_text(before + "いいえ\n", encoding="utf-8")

    count = SEND_ATTEMPTS if gives_up else 1
    sent = await lose_answers(page, "**/api/entries/answer", count, handled=False, before_loss=answer_elsewhere)
    await submit.click()
    if gives_up:
        await _wait_for_asked_answer(harness, alert, "今の内容を確かめ、反映されていなければ")
        assert len(sent) == SEND_ATTEMPTS
        await submit.click()
    await expect(alert).to_contain_text("他プロセスが対象を変更しました")
    await expect(page.locator("#answer-input")).to_have_value("はい")
    await expect(page.locator("#detail-filename")).to_have_text(path.name)
    assert len(set(sent)) == 1
    assert path.read_text(encoding="utf-8").endswith("いいえ\n")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_save_response_lost_keeps_the_reference_open_when_an_update_arrives(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    path = _question(harness.root, "20200101-010000-001.md")
    page = harness.page
    expect = playwright.async_api.expect
    await page.clock.install()
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{path.name}"]').click()
    await _wait_connected(page)
    await page.get_by_role("button", name="はい", exact=True).click()
    await lose_answers(page, "**/api/entries/answer", SEND_ATTEMPTS)
    await _hold_asking(page)
    await page.locator("#save-answer-button").click()
    alert = page.locator("#detail-alert")
    await wait_out_resends(page, alert, "確かめられません")
    reference = page.locator(".wi-reference-dialog[open]")
    await alert.get_by_role("link", name=path.name, exact=True).press("Enter")
    await expect(reference.get_by_text("はい", exact=True)).to_be_visible()
    await _allow_asking(page)
    harness.current_state.publish()
    await expect(reference).to_be_visible()
    await reference.get_by_role("button", name="閉じる", exact=True).click()
    await expect(reference).to_have_count(0)
    assert await page.evaluate("document.getElementById('detail-dialog').contains(document.activeElement)")
    await expect(page.locator("#detail-filename")).to_have_text(path.name)
    await expect(page.locator("#detail-announcement")).to_contain_text("回答しました")
    await expect(alert).to_be_hidden()
    assert path.read_text(encoding="utf-8").endswith("はい\n")


@pytest.mark.asyncio(loop_scope="session")
async def test_question_changed_elsewhere_keeps_the_typed_answer_until_moving_on(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    answered, closed, deleted, last = [_question(harness.root, f"20200101-000000-00{index}.md") for index in range(1, 5)]
    expect = playwright.async_api.expect
    detail, answer = page.locator("#detail-dialog"), page.locator("#answer-input")
    alert, following = page.locator("#detail-alert"), page.locator("#waiting-next-button")
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{answered.name}"]').click()
    for path, typed in ((answered, "編集中"), (closed, "編集中"), (deleted, "")):
        await expect(detail.locator("#detail-filename")).to_have_text(path.name)
        await answer.fill(typed)
        text = path.read_text(encoding="utf-8")
        if path == answered:
            path.write_text(text + "ほかの回答\n", encoding="utf-8")
        elif path == closed:
            path.write_text(text.replace("state: hold", "state: adopted"), encoding="utf-8")
        else:
            path.unlink()
        harness.current_state.publish()
        await expect(alert).to_contain_text("削除されました" if path == deleted else "外部で項目が更新されました")
        await expect(detail.locator("#detail-filename")).to_have_text(path.name)
        await expect(detail.locator("#detail-content")).to_contain_text("この方針で進めてよいか？")
        await expect(answer).to_be_visible()
        await expect(answer).to_have_value(typed)
        await expect(page.locator("#save-answer-button")).to_be_disabled()
        await expect(following).to_be_enabled()
        await following.click()
    await expect(detail.locator("#detail-filename")).to_have_text(last.name)
    await expect(answer).to_have_value("")
    assert harness.operations.answer_calls == 0


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_next_skips_a_missing_question_and_ignores_an_earlier_list(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    wi_entry_files.entry_path(harness.root, "question.md").unlink()
    first, missing, following = [_question(harness.root, f"20200101-000000-00{index}.md") for index in range(1, 4)]
    expect = playwright.async_api.expect
    detail, rows = page.locator("#detail-dialog"), page.locator(".entry-select")
    await _observe_screen_requests(page)
    await page.goto(harness.base_url + "/")
    await _wait_wi_initial_load(page)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{first.name}"]').click()
    await expect(detail.locator("#detail-filename")).to_have_text(first.name)
    started, release = asyncio.Event(), asyncio.Event()

    async def hold_first(route: playwright.async_api.Route) -> None:
        if started.is_set():
            await route.continue_()
            return
        started.set()
        response = await route.fetch()
        await release.wait()
        await route.fulfill(response=response)

    await page.route("**/api/entries?view=waiting*", hold_first)
    await page.route(f"**/api/entries/{missing.name}", lambda route: route.fulfill(status=404, json={"error": "消失"}))
    try:
        harness.current_state.publish()
        await started.wait()
        added = _question(harness.root, "20200101-000000-004.md")
        await page.locator("#waiting-next-button").click()
        await expect(detail.locator("#detail-filename")).to_have_text(following.name)
    finally:
        release.set()
    await page.wait_for_function("() => window.__screenRequests.pending === 0")
    await expect(rows).to_have_text([first.name, missing.name, following.name, added.name])
    await expect(page.locator("#waiting-progress")).to_have_text("判断待ち 3 / 4件")
    await expect(page.locator("#loading-indicator")).to_be_hidden()


@pytest.mark.parametrize("scroll", [0, 800, None])
@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_request_thread(browser_harness: _BrowserHarness, scroll: int | None) -> None:
    harness = browser_harness
    source = wi_entry_files.entry_path(harness.root, "20200101-000000-001.md")
    header = "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/a\n"
    source.write_text(header + "---\n\n初版", encoding="utf-8")
    git_repository.init_repository(harness.root, commit_message="初版")
    source.write_text(
        header + "---\n\n要約\n\n## ユーザー発言の逐語引用\n\n> 画像を変換したい\n\n## 完成条件\n\n条件",
        encoding="utf-8",
    )
    other = source.with_name("20200101-000000-002.md")
    other.write_text(header + "---\n\n向きを保って\n\n## 追記: メモ\n\n調査\n\n## 処理結果\n\n結果", encoding="utf-8")
    branch = source.with_name("20200101-000000-003.md")
    branch.write_text(header + f"origin_awi: [{source.name}]\n---\n\n途中", encoding="utf-8")
    question = _question(harness.root, "20200101-000000-004.md")
    question.write_text(
        question.read_text(encoding="utf-8")
        .replace("type: uwi", f"type: uwi\norigin_awi: [{source.name}, {branch.name}, {other.name}]")
        .replace("## 質問", "## 質問\n\n" + "説明\n\n" * (60 if scroll != 0 else 0)),
        encoding="utf-8",
    )
    branch.with_name("20200101-000000-005.md").write_text(
        header + f"origin_awi: [{source.name}]\n---\n\n後発", encoding="utf-8"
    )
    git_repository.commit_all(harness.root, "追記と分割")
    page = harness.page
    expect = playwright.async_api.expect
    started, release = asyncio.Event(), asyncio.Event()

    await page.route("**/api/wi-origins?*", functools.partial(_hold_route, started=started, release=release))
    if scroll is None:
        await page.set_viewport_size({"width": 844, "height": 390})
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{question.name}"]').press("Enter")
    answer = page.locator("#answer-input")
    content = page.locator("#detail-content")
    try:
        await expect(content).to_contain_text("この方針で進めてよいか？")
        await started.wait()
        if scroll is not None:
            await answer.fill("はい")
            await page.locator("#detail-dialog-body").evaluate("(b, top) => b.scrollTop = top", scroll)
        top = await measure(content, "c => c.getBoundingClientRect().top")
    finally:
        release.set()
    requests = page.locator(".wi-origins section")
    await expect(requests.get_by_role("link")).to_have_text([source.name, other.name])
    await expect(requests.locator(".markdown-body")).to_have_text(["画像を変換したい", "向きを保って"])
    assert await measure(content, "c => c.getBoundingClientRect().top") == pytest.approx(top, abs=1)
    if scroll is None:
        await expect(page.locator("#detail-close-button")).to_be_in_viewport(ratio=1)
        await expect(page.locator("#detail-scroll-actions")).to_be_in_viewport(ratio=1)
        return
    await expect(answer).to_have_value("はい")
    await expect(answer).to_be_focused()
    await page.locator("#save-answer-button").press("Enter")
    await expect(page.locator("#detail-announcement")).to_contain_text("回答しました")
    await page.set_viewport_size({"width": 844, "height": 390})
    dialog = page.locator("#detail-dialog")
    actions = page.locator("#detail-scroll-actions")
    await actions.get_by_role("button", name="末尾へ").click()
    assert await measure(dialog, "d => d.scrollTop") > 0
    await actions.get_by_role("button", name="先頭へ").click()
    assert await measure(dialog, "d => d.scrollTop") == 0
    assert question.read_text(encoding="utf-8").endswith("はい\n")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_missing_origin_retry_and_switch(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    expect = playwright.async_api.expect
    source = wi_entry_files.entry_path(harness.root, "20200101-000000-001.md")
    question = _question(harness.root, "20200101-000000-002.md")
    question.write_text(
        question.read_text(encoding="utf-8").replace("type: uwi", f"type: uwi\norigin_awi: [{source.name}]"), encoding="utf-8"
    )
    following = _question(harness.root, "20200101-000000-003.md")
    git_repository.init_repository(harness.root, commit_message="元のAWIが未到着")
    await page.set_viewport_size({"width": 320, "height": 640})
    await _observe_screen_requests(page, "/api/wi-origins")
    await page.goto(harness.base_url + "/")
    await _wait_wi_initial_load(page)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{question.name}"]').click()
    alert = page.locator(".origin-error")
    await expect(alert).to_contain_text("元のAWI")
    await expect(alert).to_contain_text(source.name)
    await expect(alert.get_by_role("button", name="再取得")).to_be_in_viewport(ratio=1)
    await page.locator("#answer-input").fill("下書き")
    await watch_retry_presses(page)

    async def deliver(route: playwright.async_api.Route) -> None:
        if not source.exists() and await retry_pressed(page):
            source.write_text("---\ntype: awi\nstate: inbox\n---\n\n依頼\n\n## 処理結果\n\n結果", encoding="utf-8")
        await route.continue_()

    await page.route("**/api/wi-origins?*", deliver)
    await alert.get_by_role("button", name="再取得").press("Enter")
    await expect(page.locator(".wi-origins .markdown-body")).to_have_text("依頼")
    await page.unroute("**/api/wi-origins?*", deliver)
    await expect(alert).to_be_hidden()
    await expect(page.locator("#answer-input")).to_have_value("下書き")
    await page.locator("#waiting-next-button").click()
    await expect(page.locator("#detail-filename")).to_have_text(following.name)
    await expect(page.locator(".wi-origins")).to_be_hidden()
    started, release = asyncio.Event(), asyncio.Event()
    await page.route("**/api/wi-origins?*", functools.partial(_hold_route, started=started, release=release))
    try:
        await page.locator("#waiting-previous-button").click()
        await started.wait()
        await page.locator("#answer-input").fill("はい")
        await page.locator("#save-answer-button").press("Enter")
        await expect(page.locator("#detail-announcement")).to_contain_text("回答しました")
        assert question.read_text(encoding="utf-8").endswith("はい\n")
        await page.locator("#waiting-next-button").click()
        await expect(page.locator("#detail-filename")).to_have_text(following.name)
    finally:
        release.set()
    await page.wait_for_function("() => window.__screenRequests.pending === 0")
    await expect(page.locator(".wi-origins")).to_be_hidden()
    await expect(alert).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_origin_updates_while_answering(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    expect = playwright.async_api.expect
    question = _question(harness.root, "20200101-000000-004.md")
    first, second, third = (question.with_name(f"20200101-000000-00{i}.md") for i in range(1, 4))
    header = "---\ntype: awi\nstate: inbox\n---\n\n"
    first.write_text(header + "元の依頼", encoding="utf-8")
    parents = f"origin_awi: [{first.name}, {second.name}, {third.name}]"
    question.write_text(question.read_text(encoding="utf-8").replace("type: uwi", f"type: uwi\n{parents}"), encoding="utf-8")
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{question.name}"]').press("Enter")
    alert = page.locator(".origin-error")
    requests = page.locator(".wi-origins .markdown-body")
    await expect(alert).to_contain_text(second.name)
    await expect(alert).to_contain_text(third.name)
    await expect(requests).to_have_text(["元の依頼"])
    answer = page.locator("#answer-input")
    await answer.fill("下書き")
    second.write_text(header + "別の依頼", encoding="utf-8")
    harness.current_state.publish()
    await expect(requests).to_have_text(["元の依頼", "別の依頼"])
    await expect(alert).not_to_contain_text(second.name)
    await expect(alert).to_contain_text(third.name)
    first.unlink()
    harness.current_state.publish()
    await expect(alert).to_contain_text(first.name)
    await expect(requests.filter(has_text="元の依頼")).to_be_visible()
    await expect(page.locator(".wi-origins").get_by_role("heading").filter(has_text=first.name)).to_contain_text("前回分")
    first.write_text(header + "最新の依頼", encoding="utf-8")
    third.write_text(header + "最後の依頼", encoding="utf-8")
    harness.current_state.publish()
    await expect(requests).to_have_text(["最新の依頼", "別の依頼", "最後の依頼"])
    await expect(alert).to_be_hidden()
    await expect(answer).to_have_value("下書き")
    await expect(answer).to_be_focused()


@pytest.mark.parametrize("height", [480, 844])
@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_reference_origin_arrives_after_open(browser_harness: _BrowserHarness, height: int) -> None:
    harness = browser_harness
    page = harness.page
    expect = playwright.async_api.expect
    source = wi_entry_files.entry_path(harness.root, "20200101-000000-001.md")
    header = "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/a\n---\n\n"
    source.write_text(header + "元の依頼\n\n" * 40, encoding="utf-8")
    question = _question(harness.root, "20200101-000000-002.md")
    question.write_text(
        question.read_text(encoding="utf-8").replace("type: uwi", f"type: uwi\norigin_awi: [{source.name}]"), encoding="utf-8"
    )
    parent = source.with_name("20200101-000000-003.md")
    parent.write_text(header + question.name, encoding="utf-8")
    git_repository.init_repository(harness.root, commit_message="質問を参照するWI")
    await page.set_viewport_size({"width": 390, "height": height})
    await page.goto(f"{harness.base_url}/?filename={parent.name}")
    await _wait_connected(page)
    started, release = asyncio.Event(), asyncio.Event()
    await page.route("**/api/wi-origins?*", functools.partial(_hold_route, started=started, release=release))
    dialog = page.locator(".wi-reference-dialog[open]")
    content = dialog.locator(".detail-body > .entry-content")
    try:
        await page.locator("#detail-content").get_by_text(question.name, exact=True).first.press("Enter")
        await expect(content).to_be_visible()
        await started.wait()
        top = await measure(content, "c => c.getBoundingClientRect().top")
    finally:
        release.set()
    await expect(dialog.locator(".wi-origins section")).to_be_attached()
    await expect(dialog.get_by_role("button", name="閉じる", exact=True)).to_be_in_viewport(ratio=1)
    assert await measure(content, "c => c.getBoundingClientRect().top") == pytest.approx(top, abs=1)
