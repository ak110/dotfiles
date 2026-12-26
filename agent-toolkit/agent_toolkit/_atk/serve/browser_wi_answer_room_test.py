import os
import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.serve_browser_harness_support import _browser_harness_fixture  # noqa: F401
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import _at_viewport, _browser_fixture, _BrowserHarness  # noqa: F401
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [pytest.mark.browser]

_NAME = "20261227-010201-001.md"
_ANSWER = ("名前順だと探しにくい時がある。", "日付の古いものは", "一覧から外してほしい。", "以上。")
_expect = playwright.async_api.expect


def _write(root: pathlib.Path) -> pathlib.Path:
    question, _extra, _type = uwi_thread.question_input_from_json(
        '{"question": "一覧の並び順をどうしますか？", "choices": [{"label": "日付順（新しいものを上に出す）"},'
        ' {"label": "名前順"}, {"label": "名前順（大文字と小文字を区別しない）"}], "body": "'
        + "\\n\\n".join(f"背景の{number}段落目。今の一覧は名前順で、新しいものが下に出る。" for number in range(1, 7))
        + '\\n\\n最後の段落。"}'
    )
    path = _entry_path(root, _NAME)
    path.write_text(
        "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nsource: agent\nquestion_type: choice\n---\n\n"
        + uwi_thread.new_question_thread(question).render(),
        encoding="utf-8",
    )
    return path


async def _shot(page: playwright.async_api.Page, name: str) -> None:
    if directory := os.environ.get("ANSWER_ROOM_EVIDENCE"):
        await page.screenshot(path=pathlib.Path(directory) / f"{name}.png")


@pytest.mark.asyncio(loop_scope="session")
async def test_question_stays_readable_while_writing_an_answer_on_a_narrow_screen(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    path = _write(browser_harness.root)
    async with _at_viewport(page, 320, 640):
        await page.goto(browser_harness.base_url + "/")
        await page.locator(f'.entry-select[data-key="{_NAME}"]').click()
        detail = page.locator("#detail-dialog")
        answer = detail.locator("#answer-input")
        body = detail.locator("#detail-dialog-body")
        send = detail.get_by_role("button", name="送信", exact=True)
        await _expect(answer).to_be_visible()
        await _shot(page, "opened")
        await detail.get_by_role("button", name="日付順（新しいものを上に出す）").click()
        await answer.press("Control+End")
        for line in _ANSWER:
            await answer.press("Enter")
            await answer.press_sequentially(line)
        await _shot(page, "written")
        room = await measure(
            body,
            "node => node.clientHeight - parseFloat(getComputedStyle(node).paddingTop)"
            " - parseFloat(getComputedStyle(node).paddingBottom)",
        )
        paragraph = body.locator(".uwi-post-body p").first
        line_height = await measure(paragraph, "node => parseFloat(getComputedStyle(node).lineHeight)")
        await _shot(page, "written")
        assert room >= 4 * line_height, f"本文の表示域が{room}pxで、4行（{4 * line_height}px）を読めない"
        await _expect(send).to_be_in_viewport(ratio=1)
        last = body.get_by_text("最後の段落。")
        await last.scroll_into_view_if_needed()
        await _expect(last).to_be_in_viewport(ratio=1)
        await _shot(page, "reading-end")
        written = await answer.input_value()
        assert all(line in written for line in _ANSWER)
        await send.click()
        await _expect(page.get_by_role("status").filter(has_text="回答しました")).to_be_visible()
    posts = uwi_thread.parse(uwi_thread.body_of(path.read_text(encoding="utf-8"))).posts
    assert [post.body for post in posts if post.is_user] == [written]


@pytest.mark.asyncio(loop_scope="session")
async def test_answer_stays_visible_with_a_long_attachment_and_a_failure_band(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    _write(browser_harness.root)
    await page.goto(browser_harness.base_url + "/")
    await page.locator(f'.entry-select[data-key="{_NAME}"]').click()
    detail = page.locator("#detail-dialog")
    answer = detail.locator("#answer-input")
    send = detail.get_by_role("button", name="送信", exact=True)
    await _expect(answer).to_be_visible()
    async with _at_viewport(page, 320, 640):
        await detail.locator("#answer-attachment-input").set_input_files(
            [{"name": f"{'screenshot' * 8}.png", "mimeType": "image/png", "buffer": b"image"}]
        )
        await _expect(detail.locator("#answer-attachment-list .attachment-row")).to_have_count(1)
        await _shot(page, "long-attachment")
        footer = detail.locator("#detail-footer")
        assert await measure(footer, "node => node.scrollWidth <= node.clientWidth"), "操作欄が横にあふれる"
        assert await measure(
            answer,
            "node => node.getBoundingClientRect().left >= node.closest('footer').getBoundingClientRect().left",
        ), "回答欄の左端が欠ける"
    await detail.locator("#answer-attachment-list").get_by_role("button").last.click()
    await page.evaluate(
        "async () => (await import('./static/read_status.js')).setUpdateError('wi', 'sync', 'WIを同期できません。', () => {})"
    )
    async with _at_viewport(page, 320, 500):
        await _expect(detail.locator("#update-status")).to_be_visible()
        await answer.fill("")
        for line in _ANSWER:
            await answer.press_sequentially(line)
            await answer.press("Enter")
        await _shot(page, "failure-band")
        await _expect(send).to_be_in_viewport(ratio=1)
