import asyncio
import json
import pathlib
import re

import playwright.async_api
import pytest

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.wi import entries as wi_entries
from agent_toolkit._atk.wi import frontmatter, uwi_thread
from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _open_filters,
    _wait_read_retry,
)
from agent_toolkit._testing.serve_browser_transport import (
    routed_responses,
)
from agent_toolkit._testing.serve_browser_wi_support import (
    _question,
    _restore_draft,
)

pytestmark = [pytest.mark.browser]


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
