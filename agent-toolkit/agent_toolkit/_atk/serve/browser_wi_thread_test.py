import dataclasses
import json
import re

import playwright.async_api
import pytest

from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.serve_browser_layout_support import measure, measured_box
from agent_toolkit._testing.serve_browser_support import _at_viewport, _BrowserHarness
from agent_toolkit._testing.serve_browser_wi_support import _entry_path, append_agent_post

pytestmark = [
    pytest.mark.browser,
]

_QUESTION = {
    "question": "一覧を日付順にしますか、名前順にしますか？",
    "choices": [
        {"label": "日付順", "description": "新しいものが上に並びます。"},
        {"label": "名前順", "description": "ファイル名の昇順に並びます。"},
    ],
    "body": "画面の一覧の並び順を決めます。",
}


@pytest.mark.asyncio(loop_scope="session")
async def test_thread_uwi_shows_conversation_and_limits_answer_edits(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    filename = "thread.md"
    path = _entry_path(harness.root, filename)
    question, _extra, _type = uwi_thread.question_input_from_json(json.dumps(_QUESTION, ensure_ascii=False))
    body = uwi_thread.new_question_thread(question).render()
    path.write_text(
        "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nsource: agent\nquestion_type: choice\n---\n\n" + body,
        encoding="utf-8",
    )
    page = harness.page
    detail = page.locator("#detail-dialog")
    await page.goto(harness.base_url + "/")
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    posts = detail.locator(".uwi-post")
    await playwright.async_api.expect(posts).to_have_count(1)
    await playwright.async_api.expect(posts.first.locator(".uwi-post-author")).to_have_text("エージェント")
    await playwright.async_api.expect(posts.first.locator("time")).to_have_count(1)
    await playwright.async_api.expect(posts.first.locator(".uwi-post-question-text")).to_have_count(0)
    await playwright.async_api.expect(posts.first.locator(".uwi-post-reason, .uwi-post-verification")).to_have_count(0)

    await detail.get_by_role("button", name="日付順").click()
    await detail.get_by_role("button", name="送信", exact=True).click()
    await playwright.async_api.expect(posts).to_have_count(2)
    await playwright.async_api.expect(posts.nth(1).locator(".uwi-post-author")).to_have_text("あなた")
    await playwright.async_api.expect(detail.locator("#answer-input")).to_have_value("")
    await playwright.async_api.expect(detail.locator("#answer-clear-hint")).to_be_hidden()
    await playwright.async_api.expect(posts.nth(1).get_by_role("button", name="この回答を編集")).to_be_visible()

    append_agent_post(path, uwi_thread.agent_post("日付順にします。", kind=uwi_thread.KIND_REPLY))
    await page.goto(harness.base_url + "/")
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    await playwright.async_api.expect(posts).to_have_count(3)
    await playwright.async_api.expect(posts.nth(2)).to_contain_text("日付順にします。")
    await playwright.async_api.expect(detail.locator("#answer-input")).to_have_value("")
    await playwright.async_api.expect(detail.locator("#answer-clear-hint")).to_be_hidden()

    await detail.locator("#answer-input").fill("次の並びも\n日付順で。")
    await detail.locator("#save-answer-button").click()
    await page.get_by_role("status").filter(has_text="返信しました").wait_for(state="visible")
    next_question = dataclasses.replace(question, question="次の`serve`の画面はどう並べますか？")
    again = uwi_thread.agent_post("", kind=uwi_thread.KIND_QUESTION, question=next_question)
    append_agent_post(path, again)
    await page.goto(harness.base_url + "/")
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    await playwright.async_api.expect(posts).to_have_count(5)
    await playwright.async_api.expect(posts.nth(3).locator(".uwi-post-body")).to_have_text(
        re.compile(r"^\s*次の並びも\n日付順で。\s*$"), use_inner_text=True
    )
    await playwright.async_api.expect(posts.nth(1)).to_contain_text("日付順")
    heading = detail.get_by_role("heading", level=1, name="次のserveの画面はどう並べますか？", exact=True)
    await playwright.async_api.expect(heading.locator("code")).to_have_text("serve")
    await playwright.async_api.expect(posts.first.locator(".uwi-post-question-text")).to_have_text(question.question)
    row = page.locator(f'.entry-row:has([data-key="{filename}"])')
    await playwright.async_api.expect(row).to_contain_text("次の`serve`の画面はどう並べますか？")


_SAVED_QUESTION = (
    '<!-- atk-uwi-post {"id":"a1","author":"agent","kind":"question","at":"2026-12-20T10:00:00+09:00",'
    '"question":"更新済みですか？","choices":[{"label":"更新済み","description":"移行へ進みます。"},'
    '{"label":"未更新","description":"手順を案内します。"}],"reason":"接続できるのはユーザーだけです。",'
    '"verification":"次を実行します。\\n\\n```\\natk --version\\n```"} -->'
)


@pytest.mark.asyncio(loop_scope="session")
async def test_question_saved_with_grounds_shows_them_last_and_keeps_them_when_answered(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    expect = playwright.async_api.expect
    page = harness.page
    detail = page.locator("#detail-dialog")
    for width in [1280, 390]:
        async with _at_viewport(page, width, 844):
            path = _entry_path(harness.root, f"20200101-000000-06{0 if width == 1280 else 1}.md")
            path.write_text(
                "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nsource: agent\nquestion_type: choice\n"
                f"question_review: 点検の記録\n---\n\n# 更新済みですか？\n\n{_SAVED_QUESTION}\n\n背景の説明。\n\n"
                f"{uwi_thread.THREAD_END_MARKER}\n",
                encoding="utf-8",
            )
            await page.goto(harness.base_url + "/")
            await page.locator(f'.entry-select[data-key="{path.name}"]').click()
            post = detail.locator(".uwi-post").first
            parts = [".uwi-post-body", ".uwi-post-choices", ".uwi-post-reason", ".uwi-post-verification"]
            await expect(post.locator(parts[-1])).to_contain_text("atk --version")
            boxes = [await measured_box(post.locator(part)) for part in parts]
            for above, below in zip(boxes, boxes[1:], strict=False):
                assert above is not None and below is not None
                assert below["y"] - (above["y"] + above["height"]) >= 8
            await expect(detail).not_to_contain_text("点検の記録")
            await detail.get_by_role("button", name="未更新", exact=True).press("Enter")
            await detail.get_by_role("button", name="送信", exact=True).press("Enter")
            await expect(detail.locator(".uwi-post")).to_have_count(2)
            assert _SAVED_QUESTION in path.read_text(encoding="utf-8")


def _replied_report(harness: _BrowserHarness, filename: str) -> None:
    background = "\n\n".join(f"変更の経緯{index}。" for index in range(40))
    report = uwi_thread.new_report_thread(f"# 報告: 一覧の並びを日付順にした\n\n{background}")
    reply = "\n\n".join(f"返事の説明{index}。" for index in range(40))
    thread = report.with_posts(
        [
            *report.posts,
            uwi_thread.user_post("名前順に戻せますか？"),
            uwi_thread.agent_post(f"戻せます。\n\n{reply}", kind=uwi_thread.KIND_REPLY),
        ]
    )
    _entry_path(harness.root, filename).write_text(
        "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nsource: agent\nquestion_type: report\n---\n\n"
        + thread.render(),
        encoding="utf-8",
    )


_LATEST_IN_VIEW = """() => {
  const post = document.getElementById('uwi-latest-post').getBoundingClientRect();
  const body = document.getElementById('detail-dialog-body').getBoundingClientRect();
  return {offset: post.top - body.top, visible: post.bottom > body.top && post.top < body.bottom};
}"""


@pytest.mark.asyncio(loop_scope="session")
async def test_replied_report_focuses_latest_post_and_guides_confirm(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    for width in [1280, 390]:
        async with _at_viewport(harness.page, width, 900):
            filename = f"20200101-000000-01{0 if width > 700 else 2}.md"
            _replied_report(harness, filename)
            expect = playwright.async_api.expect
            page = harness.page
            detail = page.locator("#detail-dialog")
            await page.goto(harness.base_url + "/")
            await page.locator(f'.entry-select[data-key="{filename}"]').click()
            posts = detail.locator(".uwi-post")
            await expect(posts).to_have_count(3)
            latest = detail.locator("#uwi-latest-post")
            await expect(latest).to_contain_text("戻せます。")
            await expect(latest).to_be_focused()
            position = await page.evaluate(_LATEST_IN_VIEW)
            assert abs(position["offset"]) <= 2
            await page.keyboard.press("Tab")
            assert (await page.evaluate(_LATEST_IN_VIEW))["visible"], "Tabの後も最新の投稿が表示域に残る"
            await expect(detail.locator("#answer-input")).to_have_attribute("placeholder", "新しい返信を入力")
            await latest.focus()
            await page.keyboard.press("PageUp")
            await expect(posts.nth(1)).to_be_in_viewport()
            await expect(posts.nth(1)).to_contain_text("名前順に戻せますか？")
            await expect(detail.locator(".uwi-post-kind")).to_have_count(0)
            weight = await measure(posts.first, "element => getComputedStyle(element).fontWeight")
            assert weight == "400"

            save = detail.locator("#save-answer-button")
            confirm = detail.locator("#confirm-report-button")
            answer = detail.locator("#answer-input")
            await expect(save).to_have_text("送信")
            await expect(confirm).to_have_class("button-primary")
            await expect(save).to_have_class("button-secondary")
            await answer.fill("やはり日付順のままで。")
            await expect(confirm).to_have_class("button-secondary")
            await expect(save).to_have_class("button-primary")
            await confirm.click()
            await expect(detail.locator("#answer-input-error")).to_contain_text("先に「送信」を押すか")
            await expect(answer).to_have_value("やはり日付順のままで。")
            await save.click()
            await page.get_by_role("status").filter(has_text="返信しました").wait_for(state="visible")

            await expect(posts).to_have_count(4)
            await expect(answer).to_have_value("")
            await expect(confirm).to_be_disabled()
            await expect(detail.locator("#confirm-report-hint")).to_be_visible()
            await expect(detail.locator("#confirm-report-hint")).to_contain_text("返信への返事を待っている")
            await posts.nth(3).get_by_role("button", name="この返信を編集").click()
            await expect(answer).to_have_value("やはり日付順のままで。")
            lines = await measure(
                detail.locator("#confirm-report-hint"),
                """element =>
                  Math.round(element.getBoundingClientRect().height / parseFloat(getComputedStyle(element).lineHeight))""",
            )
            assert lines == 1
            await expect(detail.locator("#answer-panel p:visible").filter(has_text="取り消")).to_have_count(1)
            await answer.fill("")
            await save.click()
            await page.get_by_role("status").filter(has_text="返信を削除しました").wait_for(state="visible")
            await expect(posts).to_have_count(3)
            await expect(confirm).to_be_enabled()
            await expect(detail.locator("#confirm-report-hint")).to_be_hidden()
            path = _entry_path(harness.root, filename)
            stored = path.read_text(encoding="utf-8")
            assert "state: inbox" in stored

            path.write_text(stored.replace("state: inbox", "state: processing"), encoding="utf-8")
            await page.goto(harness.base_url + "/")
            await page.locator(f'.entry-select[data-key="{filename}"]').click()
            await expect(posts).to_have_count(3)
            await expect(confirm).to_be_disabled()
            await expect(detail.locator("#confirm-report-hint")).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_mode_shows_the_result_of_confirming_while_the_agent_investigates(
    browser_harness: _BrowserHarness,
) -> None:
    harness, page, expect = browser_harness, browser_harness.page, playwright.async_api.expect
    filename = "20200101-000000-013.md"
    path = _entry_path(harness.root, filename)
    thread = uwi_thread.new_report_thread("# 報告: 受け取りました。原因を調べます\n\n次の点を調べます。")
    exchanged = thread.with_posts(
        [
            *thread.posts,
            uwi_thread.user_post("理由も知りたい"),
            uwi_thread.agent_post("受け取りました。", kind=uwi_thread.KIND_REPLY),
        ]
    )

    def write(body: uwi_thread.Thread, extra: str = "") -> None:
        path.write_text(
            "---\ntype: uwi\nstate: processing\ntarget_repo: example/repo\nsource: agent\nquestion_type: report\n"
            f"{extra}---\n\n{body.render()}",
            encoding="utf-8",
        )

    detail = page.locator("#detail-dialog")
    hint = detail.locator("#confirm-report-hint")
    confirm = detail.locator("#confirm-report-button")

    async def open_waiting() -> None:
        await page.goto(harness.base_url + "/")
        await page.get_by_role("radio", name="判断待ち", exact=True).check()
        await page.locator(f'.entry-select[data-key="{filename}"]').click()

    write(thread)
    await open_waiting()
    await expect(confirm).to_be_disabled()
    await expect(hint).to_have_text("エージェントが調べています。最後の返事が届くと確認できます。")
    await expect(detail.get_by_role("textbox", name="返信", exact=True)).to_be_visible()

    write(exchanged, "unconfirmed_reply: true\n")
    await open_waiting()
    await expect(hint).to_be_hidden()
    await confirm.click()
    await expect(hint).to_have_text("確認済みです。エージェントが調べています。最後の返事が届くともう一度確認できます。")
    await expect(confirm).to_be_disabled()


@pytest.mark.asyncio(loop_scope="session")
async def test_own_answer_keeps_answer_wording_and_question_in_view(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    for width in [1280, 390]:
        async with _at_viewport(harness.page, width, 844):
            filename = f"answered-{width}.md"
            question, _extra, _type = uwi_thread.question_input_from_json(json.dumps(_QUESTION, ensure_ascii=False))
            thread = uwi_thread.new_question_thread(question)
            thread = thread.with_posts([*thread.posts, uwi_thread.user_post("日付順")])
            _entry_path(harness.root, filename).write_text(
                "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nsource: agent\nquestion_type: choice\n---\n\n"
                + thread.render(),
                encoding="utf-8",
            )
            expect = playwright.async_api.expect
            page = harness.page
            detail = page.locator("#detail-dialog")
            await page.goto(harness.base_url + "/")
            await page.locator(f'.entry-select[data-key="{filename}"]').click()
            await expect(detail.locator("#save-answer-button")).to_have_text("送信")
            await expect(detail.get_by_role("button", name="この回答を編集")).to_be_visible()
            await expect(detail.locator("#uwi-latest-post")).to_be_focused()
            title_visible = await page.evaluate(
                """() => {
                  const title = document.querySelector('#detail-content h1').getBoundingClientRect();
                  const body = document.getElementById('detail-dialog-body').getBoundingClientRect();
                  return title.top >= body.top && title.bottom <= body.bottom;
                }"""
            )
            assert title_visible


@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_mode_saves_reply_to_thread_report(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    filename = "20200101-000000-011.md"
    _replied_report(harness, filename)
    expect = playwright.async_api.expect
    page = harness.page
    detail = page.locator("#detail-dialog")
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    await expect(detail.locator("#uwi-latest-post")).to_be_focused()
    save = detail.get_by_role("button", name="送信", exact=True)
    confirm = detail.get_by_role("button", name="確認した", exact=True)
    await expect(confirm).to_have_class("button-primary")
    await expect(save).to_have_class("button-secondary")
    await detail.locator("#answer-input").fill("日付順のままで。")
    await expect(confirm).to_have_class("button-secondary")
    await expect(save).to_have_class("button-primary")
    await confirm.click()
    await expect(detail.locator("#answer-input-error")).to_contain_text("先に「送信」を押すか")
    await detail.locator("#answer-input").fill("")
    await expect(confirm).to_have_class("button-primary")
    await detail.locator("#answer-input").fill("日付順のままで。")
    await page.keyboard.press("Escape")
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    await expect(confirm).to_have_class("button-primary")
    await detail.get_by_role("button", name="前回の書きかけを戻す").click()
    await expect(detail.locator("#answer-input")).to_have_value("日付順のままで。")
    await expect(save).to_have_class("button-primary")
    await expect(confirm).to_have_class("button-secondary")
    await save.click()
    await expect(detail.locator(".uwi-post")).to_have_count(4)
    assert "日付順のままで。" in _entry_path(harness.root, filename).read_text(encoding="utf-8")
    await expect(confirm).to_be_disabled()
    await expect(confirm).to_have_class("button-secondary")
    await expect(save).to_have_class("button-primary")
    await expect(detail.locator("#confirm-report-hint")).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_own_question_is_edited_until_agent_posts(browser_harness: _BrowserHarness) -> None:
    from agent_toolkit._atk.wi import add_validation

    harness = browser_harness
    filename = "own-question.md"
    path = _entry_path(harness.root, filename)
    body = add_validation.thread_body("今週の予定をきめますか？\n\n背景", {}, question_type="yes-no", choices=None, source=None)
    path.write_text(
        "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nquestion_type: yes-no\n---\n\n" + body, encoding="utf-8"
    )
    expect = playwright.async_api.expect
    page = harness.page
    detail = page.locator("#detail-dialog")

    async def edit_title() -> None:
        await page.goto(harness.base_url + "/")
        await page.locator(f'.entry-select[data-key="{filename}"]').click()
        more = detail.locator("#detail-more")
        if not await more.evaluate("element => element.open"):
            await more.locator("summary").click()
        await detail.get_by_role("button", name="編集", exact=True).click()
        edit_input = detail.locator("#edit-content")
        await edit_input.fill((await edit_input.input_value()).replace("きめますか", "決めますか"))
        await detail.locator("#save-entry-button").click()

    await edit_title()
    await page.get_by_role("status").filter(has_text="保存しました").wait_for(state="visible")
    assert uwi_thread.parse(uwi_thread.body_of(path.read_text(encoding="utf-8"))).title == "今週の予定を決めますか？"

    path.write_text(path.read_text(encoding="utf-8").replace("決めますか", "きめますか"), encoding="utf-8")
    append_agent_post(path, uwi_thread.agent_post("決めます。", kind=uwi_thread.KIND_REPLY))
    await edit_title()
    await expect(detail).to_contain_text("エージェントの投稿の後は書き換えられない")
    await expect(detail).to_contain_text("新しい投稿として送る")


@pytest.mark.asyncio(loop_scope="session")
async def test_edit_rejection_guides_user_to_answer_field(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    for width in [1280, 390]:
        async with _at_viewport(harness.page, width, 844):
            filename = f"20200101-000000-05{0 if width == 1280 else 1}.md"
            question, _extra, _type = uwi_thread.question_input_from_json(
                json.dumps({"question": "どちらにしますか？", "choices": [{"label": "A"}, {"label": "B"}], "body": "背景"})
            )
            _entry_path(harness.root, filename).write_text(
                "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nsource: agent\nquestion_type: choice\n---\n\n"
                + uwi_thread.new_question_thread(question).render(),
                encoding="utf-8",
            )
            page = harness.page
            detail = page.locator("#detail-dialog")
            await page.goto(harness.base_url + "/")
            await page.locator(f'.entry-select[data-key="{filename}"]').click()
            more = detail.locator("#detail-more")
            if not await more.evaluate("element => element.open"):
                await more.locator("summary").click()
            await detail.get_by_role("button", name="編集", exact=True).click()
            edit_input = detail.locator("#edit-content")
            await edit_input.fill((await edit_input.input_value()).replace("\n背景\n", "\n背景を直した\n"))
            await detail.locator("#save-entry-button").click()
            alert = detail.locator("#detail-alert")
            await playwright.async_api.expect(alert).to_contain_text("回答欄（`atk wi answer`）から送る")
            text = await alert.inner_text()
            assert re.search(r"(?<!エージェントは)`atk wi reply", text) is None, text
            assert "--question-file" not in text, text
            alert_box, input_box = await measured_box(alert), await measured_box(edit_input)
            assert alert_box is not None and input_box is not None
            uncovered = input_box["y"] + input_box["height"] - max(input_box["y"], alert_box["y"] + alert_box["height"])
            assert uncovered >= input_box["height"] / 2, f"拒否表示が本文欄を覆う: {alert_box} {input_box}"
            draft = await edit_input.input_value()
            assert "背景を直した" in draft
            close = alert.get_by_role("button", name="操作通知を閉じる")
            await playwright.async_api.expect(close).to_be_visible()
            if width == 390:
                await close.click()
            else:
                await close.press("Enter")
            await playwright.async_api.expect(alert).to_be_hidden()
            await playwright.async_api.expect(edit_input).to_have_value(draft)
            await edit_input.press("Control+End")
            await page.keyboard.insert_text("追記")
            await playwright.async_api.expect(edit_input).to_have_value(draft + "追記")


@pytest.mark.parametrize("waiting", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_closing_actions_are_next_to_the_answer(browser_harness: _BrowserHarness, waiting: bool) -> None:
    harness = browser_harness
    report_name = f"20200101-000000-04{0 if waiting else 1}.md"
    approval_name = f"20200101-000000-04{2 if waiting else 3}.md"
    for name, question_type, thread in (
        (report_name, "report", uwi_thread.new_report_thread("# 報告: 一覧を日付順にした\n\n本文")),
        (
            approval_name,
            "post-approval",
            uwi_thread.new_report_thread(
                "# 報告: 一覧を名前順にした\n\n本文",
                question=uwi_thread.question_input_from_json(
                    json.dumps({"question": uwi_thread.POST_APPROVAL_QUESTION, "choices": ["その対応で問題無い", "問題がある"]})
                )[0],
            ),
        ),
    ):
        _entry_path(harness.root, name).write_text(
            f"---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nsource: agent\nquestion_type: {question_type}\n---\n\n"
            + thread.render(),
            encoding="utf-8",
        )
    expect = playwright.async_api.expect
    page = harness.page
    for width in [1280, 390]:
        async with _at_viewport(page, width, 844):
            detail = page.locator("#detail-dialog")
            await page.goto(harness.base_url + "/")
            if waiting:
                await page.get_by_role("radio", name="判断待ち", exact=True).check()
            for name, closing in (
                (report_name, []),
                (approval_name, ["その対応で問題無い", "問題がある"]),
            ):
                await page.locator(f'.entry-select[data-key="{name}"]').click()
                choices = detail.locator("#answer-choices button:visible")
                await expect(choices).to_have_text(closing)
                for index in range(len(closing)):
                    await expect(choices.nth(index)).to_have_class("button-secondary")
                save = detail.locator("#save-answer-button")
                await expect(save).to_have_class("button-secondary" if name == report_name else "button-primary")
                await expect(detail.locator("#answer-input")).to_be_visible()
                boxes = await page.evaluate(
                    """() => Object.fromEntries(Object.entries({
                      choice: '#answer-choices button:not([hidden])', input: '#answer-input', save: '#save-answer-button',
                      confirm: '#confirm-report-button', attach: '#answer-attachment-button', progress: '#waiting-progress',
                      next: '#waiting-next-button',
                    }).flatMap(([name, selector]) => {
                      const element = document.querySelector(selector);
                      return element?.checkVisibility() ? [[name, element.getBoundingClientRect().toJSON()]] : [];
                    }))"""
                )
                assert ("next" in boxes) == ("progress" in boxes) == waiting
                assert boxes["attach"]["top"] >= boxes["input"]["bottom"]
                assert abs(boxes["attach"]["left"] - boxes["input"]["left"]) < 1
                if name == approval_name:
                    assert boxes["choice"]["bottom"] <= boxes["input"]["top"]
                    assert "confirm" not in boxes
                else:
                    assert boxes["confirm"]["left"] >= boxes["save"]["right"]
                    assert abs(boxes["confirm"]["top"] - boxes["save"]["top"]) < 1
                if waiting:
                    assert boxes["progress"]["left"] >= boxes["attach"]["right"]
                    last = boxes["confirm" if name == report_name else "save"]
                    assert abs(boxes["next"]["right"] - last["right"]) < 1
                await page.keyboard.press("Escape")
