import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk.wi import attachments, uwi_thread
from agent_toolkit._testing.serve_browser_layout_support import measure, measured_box
from agent_toolkit._testing.serve_browser_support import _BrowserHarness, _hold_route
from agent_toolkit._testing.serve_browser_transport import (
    SEND_ATTEMPTS,
    lose_answers,
    routed_responses,
    wait_for_resend,
    wait_out_resends,
)
from agent_toolkit._testing.serve_browser_wi_support import (
    _entry_path,
    _hold_asking,
    _restore_draft,
    append_agent_post,
)

pytestmark = [pytest.mark.browser]

_NAME = "20261222-010203-001.md"
_expect = playwright.async_api.expect

_COPY_IMAGE = """async () => {
  const canvas = new OffscreenCanvas(480, 270);
  const context = canvas.getContext('2d');
  context.fillStyle = '#3157d5';
  context.fillRect(0, 0, 480, 270);
  const blob = await canvas.convertToBlob({type: 'image/png'});
  await navigator.clipboard.write([new ClipboardItem({'image/png': blob})]);
}"""


def _write(root: pathlib.Path, *own: str) -> pathlib.Path:
    question, _extra, _type = uwi_thread.question_input_from_json(
        '{"question": "どちらにしますか？", "choices": [{"label": "A"}, {"label": "B"}], "body": "背景 attachment:agent.txt"}'
    )
    thread = uwi_thread.new_question_thread(question)
    path = _entry_path(root, _NAME)
    path.write_text(
        "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nsource: agent\nquestion_type: choice\n---\n\n"
        + thread.with_posts([*thread.posts, *map(uwi_thread.user_post, own)]).render(),
        encoding="utf-8",
    )
    folder = root / "attachments" / _NAME.removesuffix(".md")
    folder.mkdir(parents=True)
    for name in ("agent.txt", *(["mine.txt"] if own else [])):
        (folder / name).write_bytes(name.encode())
    return path


def _bodies(path: pathlib.Path) -> list[str]:
    posts = uwi_thread.parse(uwi_thread.body_of(path.read_text(encoding="utf-8"))).posts
    return [post.body for post in posts if post.is_user]


def _names(root: pathlib.Path) -> list[str]:
    return [path.name for path in attachments.paths(root, _NAME)]


async def _open(harness: _BrowserHarness, *, waiting: bool = False) -> playwright.async_api.Locator:
    page = harness.page
    await page.goto(harness.base_url + "/")
    if waiting:
        await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{_NAME}"]').click()
    detail = page.locator("#detail-dialog")
    await detail.locator("#answer-input").wait_for(state="visible")
    return detail


@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_answer_sends_a_pasted_image_with_ctrl_enter(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness.root)
    detail = await _open(harness, waiting=True)
    answer = detail.locator("#answer-input")
    await answer.fill("Aで。")
    await page.evaluate(_COPY_IMAGE)
    await answer.press("End")
    await answer.press("Control+v")
    await _expect(detail.locator("#answer-attachment-list .attachment-row")).to_have_count(1)
    await answer.dispatch_event("keydown", {"key": "Enter", "ctrlKey": True, "isComposing": True, "bubbles": True})
    await answer.press("Enter")
    assert _bodies(path) == []
    await answer.press("Control+Enter")
    await page.get_by_role("status").filter(has_text="回答しました").wait_for(state="visible")
    [body] = _bodies(path)
    assert body.startswith("Aで。 attachment:image-")
    await _expect(detail.locator(".uwi-post-user .uwi-post-body img")).to_have_count(1)


@pytest.mark.asyncio(loop_scope="session")
async def test_second_post_follows_the_first_and_choices_keep_the_attachment(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness.root, "A attachment:mine.txt")
    question, _extra, _type = uwi_thread.question_input_from_json(
        '{"question": "もう一度、どちらにしますか？", "choices": [{"label": "B"}, {"label": "C"}], "body": ""}'
    )
    again = uwi_thread.agent_post("", kind=uwi_thread.KIND_QUESTION, question=question)
    append_agent_post(path, again)
    detail = await _open(harness)
    await _expect(detail.locator("#answer-choices button:visible")).to_have_text(["B", "C"])
    answer = detail.locator("#answer-input")
    await _expect(answer).to_have_value("")
    await _expect(detail.locator("#answer-attachment-list")).to_be_hidden()
    await detail.locator("#answer-attachment-input").set_input_files(
        [{"name": name, "mimeType": "", "buffer": b"new"} for name in ("mine.txt", "agent.txt")]
    )
    await _expect(answer).to_have_value("attachment:mine-2.txt\nattachment:agent-2.txt")
    await detail.get_by_role("button", name="B", exact=True).click()
    await answer.press("Meta+Enter")
    await page.get_by_role("status").filter(has_text="回答しました").wait_for(state="visible")
    assert _bodies(path) == ["A attachment:mine.txt", "B\n\nattachment:mine-2.txt\nattachment:agent-2.txt"]
    assert _names(harness.root) == ["agent-2.txt", "agent.txt", "mine-2.txt", "mine.txt"]


@pytest.mark.asyncio(loop_scope="session")
async def test_editing_rewrites_or_cancels_only_the_last_post(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness.root, "1件目", "2件目 attachment:mine.txt")
    detail = await _open(harness)
    answer = detail.locator("#answer-input")
    edit = detail.get_by_role("button", name="この回答を編集")
    await _expect(edit).to_have_count(1)
    await edit.click()
    await _expect(answer).to_be_focused()
    await _expect(answer).to_have_value("2件目 attachment:mine.txt")
    await _expect(detail.locator("#answer-attachment-list .attachment-name")).to_have_text(["mine.txt"])
    await _expect(detail.locator("#answer-clear-hint")).to_be_visible()
    await _expect(edit).to_be_hidden()
    await page.evaluate("async () => (await import('./static/wi.js')).reloadFromExternalChange()")
    await _expect(detail.locator("#cancel-answer-edit-button")).to_be_visible()
    await answer.fill("書きかけ")
    await detail.get_by_role("button", name="編集をやめる").click()
    await _expect(answer).to_have_value("")
    await _expect(detail.locator("#answer-attachment-list")).to_be_hidden()
    await _expect(edit).to_be_focused()

    await edit.click()
    await _expect(answer).to_have_value("2件目 attachment:mine.txt")
    await _restore_draft(detail)
    await _expect(answer).to_have_value("書きかけ")
    await answer.fill("2件目を直した attachment:mine.txt")
    await answer.press("Control+Enter")
    await page.get_by_role("status").filter(has_text="回答しました").wait_for(state="visible")
    assert _bodies(path) == ["1件目", "2件目を直した attachment:mine.txt"]

    await _expect(answer).to_have_value("")
    await _expect(detail.locator(".uwi-post-user").last).to_contain_text("2件目を直した")
    await edit.click()
    await answer.fill("")
    await answer.press("Control+Enter")
    await page.get_by_role("status").filter(has_text="回答を削除しました").wait_for(state="visible")
    assert _bodies(path) == ["1件目"]
    assert _names(harness.root) == ["agent.txt"]


@pytest.mark.parametrize("action", ["edit", "clear", "restore", "refresh"])
@pytest.mark.asyncio(loop_scope="session")
async def test_replaced_answer_attachment_requires_a_new_choice(browser_harness: _BrowserHarness, action: str) -> None:
    harness, page = browser_harness, browser_harness.page
    original = "本文 attachment:mine.txt attachment:other.txt"
    path = _write(harness.root, original)
    folder = harness.root / "attachments" / _NAME.removesuffix(".md")
    (folder / "other.txt").write_bytes(b"other")
    detail = await _open(harness)
    answer = detail.locator("#answer-input")
    edit = detail.get_by_role("button", name="この回答を編集")
    await edit.click()
    remove = detail.get_by_role("button", name="mine.txtを外す")
    if action in {"edit", "clear"}:
        await remove.click()
        await detail.get_by_role("button", name="other.txtを外す").click()
    text = "訂正" if action == "edit" else ""
    await answer.fill(text)
    await _expect(answer).to_have_attribute("data-draft-kept", "")
    (folder / "mine.txt").write_bytes(b"replaced")
    if action == "restore":
        await page.reload()
        await edit.click()
        await _restore_draft(detail)
    elif action == "refresh":
        await page.evaluate("async () => (await import('./static/wi.js')).reloadFromExternalChange()")
    else:
        await answer.press("Control+Enter")
    error = detail.locator("#answer-attachment-error")
    await _expect(error).to_contain_text("mine.txt")
    await _expect(remove).to_be_visible()
    await _expect(answer).to_have_value(text)
    if not text:
        await answer.press("Control+Enter")
        await _expect(error).to_contain_text("取り消すには")
    if action in {"restore", "refresh"}:
        await answer.fill("訂正")
        await _expect(error).to_contain_text("最新の添付")
        await answer.press("Control+Enter")
        await _expect(error).to_contain_text("もう一度送信")
        await _expect(answer).to_have_value("訂正")
        await answer.fill("")
        await _expect(error).to_contain_text("取り消すには")
        if action == "refresh":
            await answer.fill("再訂正")
            await answer.press("Control+Enter")
            await _expect(error).to_contain_text("もう一度送信")
            await _expect(answer).to_have_value("再訂正")
            assert _bodies(path) == [original]
            await answer.press("Control+Enter")
            await page.get_by_role("status").filter(has_text="回答しました").wait_for(state="visible")
            assert _bodies(path) == ["再訂正 attachment:mine.txt\nattachment:other.txt"]
            assert (folder / "mine.txt").read_bytes() == b"replaced"
            return
    assert _bodies(path) == [original]
    assert (folder / "mine.txt").read_bytes() == b"replaced" and (folder / "other.txt").read_bytes() == b"other"
    await remove.press("Enter")
    await answer.press("Control+Enter")
    await page.get_by_role("status").filter(has_text="回答しました" if text else "回答を削除しました").wait_for(state="visible")
    assert _bodies(path) == ([text] if text else [])
    assert _names(harness.root) == ["agent.txt"]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_unsaved_attachment_survives_closing_and_lost_response_is_not_posted_twice(
    browser_harness: _BrowserHarness,
) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness.root)
    await page.clock.install()
    detail = await _open(harness)
    await detail.locator("#answer-attachment-input").set_input_files({"name": "a.txt", "mimeType": "", "buffer": b"a"})
    await detail.locator("#detail-close-button").click()
    await _expect(detail).to_be_hidden()
    detail = await _open(harness)
    await _restore_draft(detail)
    await _expect(detail.locator("#answer-attachment-list .attachment-name")).to_have_text(["a.txt"])

    sent = await lose_answers(page, "**/api/entries/answer", SEND_ATTEMPTS)
    await _hold_asking(page)
    await detail.locator("#answer-input").press("Control+Enter")
    await wait_out_resends(page, detail.locator("#detail-alert"), "入力は残っています。もう一度押す")
    await detail.locator("#answer-input").press("Control+Enter")
    await _expect(detail.locator("#detail-announcement")).to_contain_text("回答しました")
    assert len(sent) == SEND_ATTEMPTS + 1 and len(set(sent)) == 1
    await _expect(detail.locator("#detail-alert")).to_be_hidden()
    await _expect(detail.locator(".uwi-post-user")).to_have_count(1)
    assert _bodies(path) == ["attachment:a.txt"]
    assert _names(harness.root) == ["a.txt", "agent.txt"]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_answer_controls_keep_alignment_focus_and_errors(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    _write(harness.root, "1件目")
    detail = await _open(harness)
    answer = detail.locator("#answer-input")
    edit = detail.get_by_role("button", name="この回答を編集")
    layout = await page.evaluate("""() => {
      const box = selector => document.querySelector(selector).getBoundingClientRect();
      const middle = rect => rect.top + rect.height / 2;
      return {
        rowGap: box('#answer-row').bottom - box('#answer-input').bottom,
        offset: middle(box('#edit-answer-button')) - middle(box('.uwi-post-header:has(#edit-answer-button) .uwi-post-author')),
        heights: [box('#edit-answer-button').height, box('#save-answer-button').height],
      };
    }""")
    assert abs(layout["rowGap"]) < 0.5 and abs(layout["offset"]) < 1, layout
    assert abs(layout["heights"][0] - layout["heights"][1]) < 0.5, layout

    await answer.press("Control+Enter")
    await _expect(detail.locator("#answer-input-error")).to_be_visible()
    await _expect(answer).to_be_focused()
    await edit.click()
    await _expect(detail.locator("#answer-input-error")).to_be_hidden()
    await _expect(answer).not_to_have_attribute("aria-invalid", "true")

    async with _hold_route(page, "**/api/entries/answer"):
        await answer.fill("直した")
        await answer.press("Control+Enter")
        await _expect(answer).to_be_disabled()
        await _expect(detail.locator("#save-answer-button")).to_be_focused()
    await page.get_by_role("status").filter(has_text="回答しました").wait_for(state="visible")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("lost", [False, True], ids=["saved", "lost-response"])
async def test_hidden_secret_is_shown_after_answering(browser_harness: _BrowserHarness, lost: bool) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness.root)
    detail = await _open(harness)
    await detail.locator("#answer-attachment-input").set_input_files(
        {"name": "server.log", "mimeType": "", "buffer": b"password=k7Qzk7Qzk7Qzk7Qzk7Qz"}
    )

    sent = await lose_answers(page, "**/api/entries/answer", int(lost))
    await detail.locator("#answer-input").press("Control+Enter")
    if lost:
        await wait_for_resend(sent)
    await _expect(detail.locator(".ui-toast")).to_contain_text("秘匿値を伏せて保存した添付: server.log")
    await _expect(detail.locator(".ui-toast")).to_be_in_viewport()
    assert len(_bodies(path)) == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_choosing_after_writing_keeps_the_written_text(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness.root)
    detail = await _open(harness)
    answer = detail.locator("#answer-input")
    first, second = (detail.get_by_role("button", name=name, exact=True) for name in ("A", "B"))
    await first.click()
    await _expect(answer).to_have_value("A")
    await second.click()
    await _expect(answer).to_have_value("B")
    await answer.fill("Aだと遅いと思う。\n理由は後で書く")
    await answer.fill("\n".join(["長い理由"] * 40))
    await first.click()
    assert await measure(answer, "element => element.scrollTop") == 0
    await answer.fill("Aだと遅いと思う。\n理由は後で書く")
    await first.click()
    await _expect(answer).to_have_value("A\n\nAだと遅いと思う。\n理由は後で書く")
    await second.click()
    await _expect(answer).to_be_focused()
    await detail.get_by_role("button", name="送信", exact=True).click()
    await page.get_by_role("status").filter(has_text="回答しました").wait_for(state="visible")
    assert _bodies(path) == ["B\n\nAだと遅いと思う。\n理由は後で書く"]
    await detail.locator("#edit-answer-button").click()
    await _expect(answer).to_have_value("B\n\nAだと遅いと思う。\n理由は後で書く")
    await first.click()
    await _expect(answer).to_have_value("A\n\nAだと遅いと思う。\n理由は後で書く")


@pytest.mark.asyncio(loop_scope="session")
async def test_long_unbroken_text_wraps_inside_the_answer_box_and_body(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    name = "identifier_" * 24
    table = f"| 短い語 | 値 |\n| --- | --- |\n| 短い語 | 配る{name} |"
    path = _write(harness.root)
    body = f"配る`{name}`には入れない。\n\n配る{name}\n\n{table}\n\n```text\n配る {name}\n```\n"
    append_agent_post(path, uwi_thread.agent_post(body, kind="reply"))
    detail = await _open(harness)
    answer = detail.locator("#answer-input")
    for width in (1280, 390):
        await page.set_viewport_size({"width": width, "height": 800})
        for text in ("!" * 300, name):
            await answer.fill("")
            empty = await measured_box(answer)
            await answer.fill(text)
            filled = await measured_box(answer)
            assert empty is not None and filled is not None and abs(filled["width"] - empty["width"]) < 1
            assert await measure(detail, "dialog => dialog.scrollWidth <= dialog.clientWidth")
        blocks = await measure(
            detail,
            """(dialog, name) => {
              const post = [...dialog.querySelectorAll(".uwi-post")].filter(item => item.textContent.includes(name)).at(-1);
              return [...post.querySelectorAll("p, td, pre")].filter(item => item.textContent.includes(name)).map(block => {
                const range = document.createRange();
                range.selectNodeContents(block);
                const rects = [...range.getClientRects()].filter(rect => rect.width > 0);
                const first = Math.min(...rects.map(rect => rect.top));
                const style = getComputedStyle(block);
                const right = block.getBoundingClientRect().right - parseFloat(style.paddingRight);
                const end = Math.max(...rects.filter(rect => rect.top < first + 8).map(rect => rect.right));
                return {tag: block.tagName, gap: (right - end) / parseFloat(style.fontSize),
                  fits: block.scrollWidth <= block.clientWidth + 1};
              });
            }""",
            name,
        )
        assert sorted(item["tag"] for item in blocks) == ["P", "P", "PRE", "TD"]
        assert all(item["gap"] < 2 and item["fits"] for item in blocks), (width, blocks)
        short = detail.locator(".uwi-post td", has_text="短い語").last
        box = await measured_box(short)
        assert box is not None and box["width"] > 40


@pytest.mark.asyncio(loop_scope="session")
async def test_long_unbroken_text_keeps_the_width_of_the_other_inputs(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    name = "20261222-010203-002.md"
    _entry_path(harness.root, name).write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\nsource: agent\n---\n\n# 件名\n", encoding="utf-8"
    )
    detail = page.locator("#detail-dialog")
    await page.goto(harness.base_url + "/")
    await page.locator(f'.entry-select[data-key="{name}"]').click()
    for opener, field, cancel in (
        ("#edit-button", "#edit-content", "#cancel-detail-edit-button"),
        ("#user-comment-button", "#user-comment-input", "#cancel-detail-comment-button"),
        ("#adopt-button", "#decision-note", "#cancel-decision-button"),
    ):
        await detail.locator(opener).click()
        box = detail.locator(field)
        written = await box.input_value()
        for width in (1280, 390):
            await page.set_viewport_size({"width": width, "height": 800})
            await box.fill("")
            empty = await measured_box(box)
            await box.fill("!" * 300)
            filled = await measured_box(box)
            assert empty is not None and filled is not None
            assert abs(filled["width"] - empty["width"]) < 1, (width, field)
            assert await measure(detail, "dialog => dialog.scrollWidth <= dialog.clientWidth"), (width, field)
        await box.fill(written)
        await detail.locator(cancel).click()
