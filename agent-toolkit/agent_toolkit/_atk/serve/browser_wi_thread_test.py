"""スレッド形式のUWIの詳細を、会話の表示と回答の操作で確かめる。  pyfltr: allow-comment"""

import json
import re

import playwright.async_api
import pytest

from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _BrowserHarness,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [
    pytest.mark.browser,
]

_QUESTION = {
    "question": "一覧を日付順にしますか、名前順にしますか？",
    "choices": [
        {"label": "日付順", "description": "新しいものが上に並びます。"},
        {"label": "名前順", "description": "ファイル名の昇順に並びます。"},
    ],
    "reason": "[出所: なし] どちらの並びも機能を満たし、普段の使い方に合う順は試験では判定できません。",
    "verification": "不要（選好を尋ねる問いのため）",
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
    await playwright.async_api.expect(detail.get_by_role("button", name="前の自分の回答を読む")).to_have_count(0)
    await playwright.async_api.expect(posts.first.locator(".uwi-post-author")).to_have_text("エージェント")
    await playwright.async_api.expect(posts.first.locator("time")).to_have_count(1)
    await playwright.async_api.expect(posts.first.locator(".uwi-post-question-text")).to_have_count(0)
    reason = posts.first.locator(".uwi-post-reason")
    await playwright.async_api.expect(reason).to_contain_text("どちらの並びも機能を満たし")
    await playwright.async_api.expect(reason).not_to_contain_text("[出所: なし]")
    await playwright.async_api.expect(posts.first.locator(".uwi-post-verification")).to_have_count(0)

    await detail.get_by_role("button", name="日付順").click()
    await detail.get_by_role("button", name="回答を保存").click()
    await page.get_by_role("status").filter(has_text="回答しました").wait_for(state="visible")
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    await playwright.async_api.expect(posts).to_have_count(2)
    await playwright.async_api.expect(posts.nth(1).locator(".uwi-post-author")).to_have_text("あなた")
    await playwright.async_api.expect(detail.locator("#answer-input")).to_have_value("")
    await playwright.async_api.expect(detail.locator("#answer-clear-hint")).to_be_hidden()
    await playwright.async_api.expect(posts.nth(1).get_by_role("button", name="この回答を編集")).to_be_visible()

    text, _post = uwi_thread.add_agent_post(
        path.read_text(encoding="utf-8"), uwi_thread.agent_post("日付順にします。", kind=uwi_thread.KIND_REPLY)
    )
    path.write_text(text, encoding="utf-8")
    await page.goto(harness.base_url + "/")
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    await playwright.async_api.expect(posts).to_have_count(3)
    await playwright.async_api.expect(posts.nth(2)).to_contain_text("日付順にします。")
    await posts.nth(2).get_by_role("button", name="前の自分の回答を読む").click()
    await playwright.async_api.expect(posts.nth(1)).to_be_focused()
    await playwright.async_api.expect(detail.locator("#answer-input")).to_have_value("")
    await playwright.async_api.expect(detail.locator("#answer-clear-hint")).to_be_hidden()

    # 聞き直しでは直近の回答へ戻り、より前の回答もその位置に残る。  pyfltr: allow-comment
    await detail.locator("#answer-input").fill("次の並びも日付順で。")
    await detail.locator("#save-answer-button").click()
    await page.get_by_role("status").filter(has_text="返信しました").wait_for(state="visible")
    again = uwi_thread.agent_post("", kind=uwi_thread.KIND_QUESTION, question=question)
    updated, _post = uwi_thread.add_agent_post(path.read_text(encoding="utf-8"), again)
    path.write_text(updated, encoding="utf-8")
    await page.goto(harness.base_url + "/")
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    await playwright.async_api.expect(posts).to_have_count(5)
    await posts.nth(4).get_by_role("button", name="前の自分の回答を読む").click()
    await playwright.async_api.expect(posts.nth(3)).to_be_focused()
    await playwright.async_api.expect(posts.nth(3)).to_contain_text("次の並びも日付順で。")
    await playwright.async_api.expect(posts.nth(1)).to_contain_text("日付順")


def _replied_report(harness: _BrowserHarness, filename: str) -> None:
    """報告・ユーザーの返信・エージェントの長い返事の3件のスレッドを置く。  pyfltr: allow-comment"""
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


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.asyncio(loop_scope="session")
async def test_replied_report_focuses_latest_post_and_guides_confirm(browser_harness: _BrowserHarness, width: int) -> None:
    harness = browser_harness
    filename = f"20200101-000000-01{0 if width > 700 else 2}.md"
    _replied_report(harness, filename)
    expect = playwright.async_api.expect
    page = harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    detail = page.locator("#detail-dialog")
    await page.goto(harness.base_url + "/")
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    posts = detail.locator(".uwi-post")
    await expect(posts).to_have_count(3)
    latest = detail.locator("#uwi-latest-post")
    await expect(latest).to_contain_text("戻せます。")
    # 開いた直後は最新のエージェントの投稿にフォーカスがあり、先頭が表示域の上端にある。  pyfltr: allow-comment
    await expect(latest).to_be_focused()
    position = await page.evaluate(_LATEST_IN_VIEW)
    assert abs(position["offset"]) <= 2
    await page.keyboard.press("Tab")
    assert (await page.evaluate(_LATEST_IN_VIEW))["visible"], "Tabの後も最新の投稿が表示域に残る"
    back = latest.get_by_role("button", name="前の自分の回答を読む")
    await expect(back).to_be_focused()
    await expect(detail.locator("#answer-input")).to_have_attribute("placeholder", "新しい返信を入力")
    before_url = page.url
    await back.press("Enter")
    previous = posts.nth(1)
    await expect(previous).to_be_focused()
    await expect(previous).to_contain_text("名前順に戻せますか？")
    assert await previous.evaluate(
        "element => {const box = element.getBoundingClientRect();"
        " const dialog = element.closest('.dialog-body').getBoundingClientRect();"
        " return box.top >= dialog.top - 2 && box.top < dialog.bottom;}"
    )
    assert page.url == before_url
    await expect(detail.locator(".uwi-post-kind")).to_have_count(0)
    weight = await posts.first.evaluate("element => getComputedStyle(element).fontWeight")
    assert weight == "400"

    # 閉じる選択は事後承認の選択肢と同じ行・見た目で、その下の保存ボタンが主操作になる。  pyfltr: allow-comment
    save = detail.locator("#save-answer-button")
    confirm = detail.locator("#answer-choices #confirm-report-button")
    answer = detail.locator("#answer-input")
    await expect(save).to_have_text("返信を保存")
    await expect(confirm).to_have_class("button-secondary")
    await expect(save).to_have_class("button-primary")
    await answer.fill("やはり日付順のままで。")
    await confirm.click()
    await expect(detail.locator("#answer-input-error")).to_contain_text("「返信を保存」で保存するか")
    await expect(answer).to_have_value("やはり日付順のままで。")
    await save.click()
    await page.get_by_role("status").filter(has_text="返信しました").wait_for(state="visible")

    # 未処理の返信がある間は確認を押せず、理由を示す。返信を取り消すと確認できる。  pyfltr: allow-comment
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    await expect(posts).to_have_count(4)
    await expect(detail.get_by_role("button", name="前の自分の回答を読む")).to_have_count(0)
    await expect(answer).to_have_value("")
    await expect(confirm).to_be_disabled()
    await expect(detail.locator("#confirm-report-hint")).to_be_visible()
    await expect(detail.locator("#confirm-report-hint")).to_contain_text("返信への返事を待っている")
    await posts.nth(3).get_by_role("button", name="この返信を編集").click()
    await expect(answer).to_have_value("やはり日付順のままで。")
    # 理由は1行に収まり、取り消し方の説明は入力欄の下の案内の1か所だけにある。  pyfltr: allow-comment
    lines = await detail.locator("#confirm-report-hint").evaluate(
        "element => Math.round(element.getBoundingClientRect().height / parseFloat(getComputedStyle(element).lineHeight))"
    )
    assert lines == 1
    await expect(detail.locator("#answer-panel p:visible").filter(has_text="取り消")).to_have_count(1)
    await answer.fill("")
    await save.click()
    await page.get_by_role("status").filter(has_text="返信を削除しました").wait_for(state="visible")
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    await expect(posts).to_have_count(3)
    await expect(confirm).to_be_enabled()
    await expect(detail.locator("#confirm-report-hint")).to_be_hidden()
    assert "state: inbox" in _entry_path(harness.root, filename).read_text(encoding="utf-8")


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.asyncio(loop_scope="session")
async def test_own_answer_keeps_answer_wording_and_question_in_view(browser_harness: _BrowserHarness, width: int) -> None:
    harness = browser_harness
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
    await page.set_viewport_size({"width": width, "height": 844})
    detail = page.locator("#detail-dialog")
    await page.goto(harness.base_url + "/")
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    # 自分の回答の直後は「回答」のまま。  pyfltr: allow-comment
    await expect(detail.locator("#save-answer-button")).to_have_text("回答を保存")
    await expect(detail.get_by_role("button", name="この回答を編集")).to_be_visible()
    # 最新のエージェントの投稿が1件目なら、問いの表題が表示域に残る。  pyfltr: allow-comment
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
    save_next = detail.get_by_role("button", name="保存して次へ", exact=True)
    await expect(save_next).to_be_visible()
    await expect(save_next).to_be_disabled()
    await detail.locator("#answer-input").fill("日付順のままで。")
    await expect(save_next).to_be_enabled()
    await expect(detail.locator("#answer-choices").get_by_role("button", name="確認して次へ", exact=True)).to_have_class(
        "button-secondary"
    )
    await expect(save_next).to_have_class("button-primary")
    await detail.get_by_role("button", name="確認して次へ", exact=True).click()
    await expect(detail.locator("#answer-input-error")).to_contain_text("「保存して次へ」で保存するか")
    await save_next.click()
    await page.get_by_role("status").filter(has_text="返信しました").wait_for(state="visible")
    text = _entry_path(harness.root, filename).read_text(encoding="utf-8")
    assert "日付順のままで。" in text
    # 判断待ちでも、未処理の返信がある報告は「確認して次へ」を押せない。  pyfltr: allow-comment
    if await detail.evaluate("element => element.open"):
        await page.keyboard.press("Escape")
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    await expect(detail.get_by_role("button", name="確認して次へ", exact=True)).to_be_disabled()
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

    text, _post = uwi_thread.add_agent_post(
        path.read_text(encoding="utf-8").replace("決めますか", "きめますか"),
        uwi_thread.agent_post("決めます。", kind=uwi_thread.KIND_REPLY),
    )
    path.write_text(text, encoding="utf-8")
    await edit_title()
    await expect(detail).to_contain_text("エージェントの投稿の後は書き換えられない")
    await expect(detail).to_contain_text("新しい投稿として送る")


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.asyncio(loop_scope="session")
async def test_edit_rejection_guides_user_to_answer_field(browser_harness: _BrowserHarness, width: int) -> None:
    """編集の拒否表示は、ユーザーの操作として回答欄を示し、`atk wi reply`をエージェントの操作としてだけ書く。

    `atk wi reply`をユーザーが実行するとエージェントの投稿になるため。390幅でも本文欄を覆わない。
    pyfltr: allow-comment
    """
    harness = browser_harness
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
    await page.set_viewport_size({"width": width, "height": 844})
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
    alert_box, input_box = await alert.bounding_box(), await edit_input.bounding_box()
    assert alert_box is not None and input_box is not None
    # 拒否表示はダイアログ上部に重ねて出るため、本文欄の半分以上が覆われずに見えることを確かめる。  pyfltr: allow-comment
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


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.parametrize("waiting", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_report_and_post_approval_share_answer_layout(
    browser_harness: _BrowserHarness, width: int, waiting: bool
) -> None:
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
                question=uwi_thread.QuestionInput(
                    question=uwi_thread.POST_APPROVAL_QUESTION,
                    choices=(uwi_thread.Choice("その対応で問題無い"), uwi_thread.Choice("問題がある")),
                    reason=None,
                    verification=None,
                ),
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
    await page.set_viewport_size({"width": width, "height": 844})
    detail = page.locator("#detail-dialog")
    await page.goto(harness.base_url + "/")
    if waiting:
        await page.get_by_role("radio", name="判断待ち", exact=True).check()
    layouts = {}
    for name, closing in (
        (report_name, ["確認して次へ" if waiting else "確認した"]),
        (approval_name, ["その対応で問題無い", "問題がある"]),
    ):
        await page.locator(f'.entry-select[data-key="{name}"]').click()
        choices = detail.locator("#answer-choices button:visible")
        await expect(choices).to_have_text(closing)
        for index in range(len(closing)):
            await expect(choices.nth(index)).to_have_class("button-secondary")
        save = detail.locator("#save-next-answer-button" if waiting else "#save-answer-button")
        await expect(save).to_have_class("button-primary")
        await expect(detail.locator("#answer-input")).to_be_visible()
        # 回答欄の中の相対位置と見た目を比べる（回答欄の外の「その他の操作」は項目により行数が違う）。  pyfltr: allow-comment
        layouts[name] = await page.evaluate(
            """() => {
              const box = element => element.getBoundingClientRect();
              const panel = box(document.getElementById('answer-panel'));
              const choice = document.querySelector('#answer-choices button:not([hidden])');
              const input = document.getElementById('answer-input');
              const save = [...document.querySelectorAll('#save-answer-button, #save-next-answer-button')]
                .find(element => !element.hidden);
              const at = element => [Math.round(box(element).left - panel.left), Math.round(box(element).top - panel.top)];
              return {choice: at(choice), choiceHeight: Math.round(box(choice).height), input: at(input), save: at(save),
                      choiceBelowInput: box(choice).top > box(input).top};
            }"""
        )
        await page.keyboard.press("Escape")
    assert layouts[report_name] == layouts[approval_name], layouts
    assert not layouts[report_name]["choiceBelowInput"], "閉じる選択は入力欄の上に並ぶ"
