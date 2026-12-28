import asyncio
import json
import os
import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk.wi import entries as wi_entries
from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.screen_order import stale_screen
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measured_box
from agent_toolkit._testing.serve_browser_support import _browser_fixture, _BrowserHarness, _wait_connected  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import (
    _entry_path,
    _Held,
    _set_entry_state,
    _wait_for_detail_reload_deferred,
    append_agent_post,
)

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect


def _question(*labels: str) -> uwi_thread.QuestionInput:
    choices = [{"label": label, "description": f"{label}の説明"} for label in labels]
    text = json.dumps({"question": "どの並びにしますか？", "choices": choices, "body": "背景の説明。"})
    return uwi_thread.question_input_from_json(text)[0]


def _write(root: pathlib.Path, number: int, *own: str, state: str = "inbox") -> pathlib.Path:
    path = _entry_path(root, f"20200101-000000-00{number}.md")
    thread = uwi_thread.new_question_thread(_question("日付順", "名前順"))
    path.write_text(
        f"---\ntype: uwi\nstate: {state}\ntarget_repo: example/repo\nsource: agent\nquestion_type: choice\n---\n\n"
        + thread.with_posts([*thread.posts, *map(uwi_thread.user_post, own)]).render(),
        encoding="utf-8",
    )
    return path


def _agent_posts(path: pathlib.Path, body: str, *choices: str) -> None:
    kind = uwi_thread.KIND_QUESTION if choices else uwi_thread.KIND_REPLY
    post = uwi_thread.agent_post(body, kind=kind, question=_question(*choices) if choices else None)
    append_agent_post(path, post)


def _own(path: pathlib.Path) -> list[str]:
    posts = uwi_thread.parse(uwi_thread.body_of(path.read_text(encoding="utf-8"))).posts
    return [post.body for post in posts if post.is_user]


async def _open(harness: _BrowserHarness, path: pathlib.Path, *, waiting: bool = True) -> playwright.async_api.Locator:
    page = harness.page
    await page.goto(harness.base_url + "/")
    if waiting:
        await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await _wait_connected(page)
    await page.locator(f'.entry-select[data-key="{path.name}"]').click()
    detail = page.locator("#detail-dialog")
    await _expect(detail.locator("#detail-filename")).to_have_text(path.name)
    return detail


async def _screenshot(page: playwright.async_api.Page, name: str) -> None:
    if not (directory := os.environ.get("CHAT_EVIDENCE")):
        return
    assert page.viewport_size is not None
    for theme in ("dark", "light"):
        await page.emulate_media(color_scheme=theme)
        await page.screenshot(path=pathlib.Path(directory) / f"{name}-{page.viewport_size['width']}-{theme}.png")


@pytest.mark.parametrize("size", [(1280, 800), (320, 640)], ids=["wide", "narrow"])
@pytest.mark.asyncio(loop_scope="session")
async def test_sent_posts_line_up_and_only_current_choices_are_offered(
    browser_harness: _BrowserHarness, size: tuple[int, int]
) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness.root, 1)
    await page.set_viewport_size({"width": size[0], "height": size[1]})
    detail = await _open(harness, path)
    posts, answer = detail.locator(".uwi-post"), detail.locator("#answer-input")
    choices = detail.locator("#answer-choices button:visible")
    past = detail.locator(".uwi-post-past-choices")
    await _expect(choices).to_have_text(["日付順", "名前順"])
    await _expect(past).to_have_count(0)
    await _screenshot(page, "1-question")
    await choices.first.click()
    await detail.get_by_role("button", name="送信", exact=True).click()
    await _expect(posts).to_have_count(2)
    await _expect(posts.last).to_contain_text("日付順")
    await _expect(posts.last).to_be_in_viewport(ratio=0.9)
    await _expect(answer).to_have_value("")
    await _expect(answer).to_be_focused()
    await _expect(choices).to_have_count(0)
    await _expect(detail.locator("#detail-announcement")).to_have_text(f"{path.name}へ回答しました。")
    await _expect(page.locator("#operation-notice")).to_be_hidden()
    agent, own = [await measured_box(posts.nth(index)) for index in (0, 1)]
    assert agent is not None and own is not None
    assert own["x"] > agent["x"] and abs(own["x"] + own["width"] - agent["x"] - agent["width"]) < 1
    await _expect(past.locator("ul")).to_be_hidden()
    await past.locator("summary").click()
    await _expect(past.locator("ul")).to_contain_text("日付順の説明")
    async with page.expect_response(lambda response: response.url.endswith(f"/api/entries/{path.name}")):
        _write(harness.root, 2)
        harness.current_state.publish()
    await _expect(page.locator("#waiting-progress")).to_have_text("判断待ち 1 / 3件")
    await _expect(past.locator("ul")).to_be_visible()

    await answer.fill("古い順は不要です。")
    await answer.press("Control+Enter")
    await _expect(posts).to_have_count(3)
    assert _own(path) == ["日付順", "古い順は不要です。"]
    await _screenshot(page, "2-sent")

    await detail.get_by_role("button", name="この回答を編集").click()
    await _expect(choices).to_have_text(["日付順", "名前順"])
    await _expect(detail.get_by_role("button", name="送信", exact=True)).to_be_visible()
    await detail.get_by_role("button", name="編集をやめる").click()
    await _expect(choices).to_have_count(0)

    _agent_posts(path, "承知しました。")
    harness.current_state.publish()
    await _expect(posts).to_have_count(4)
    await _expect(choices).to_have_count(0)
    await _expect(detail.get_by_role("button", name="確認した", exact=True)).to_be_visible()
    _agent_posts(path, "", "昇順", "降順")
    harness.current_state.publish()
    await _expect(posts).to_have_count(5)
    await _expect(choices).to_have_text(["昇順", "降順"])
    await _expect(past).to_have_count(1)
    await _screenshot(page, "3-asked-again")


@stale_screen
@pytest.mark.parametrize("size", [(1280, 800), (320, 640)], ids=["wide", "narrow"])
@pytest.mark.asyncio(loop_scope="session")
async def test_draft_survives_updates_and_is_sent_after_reading_new_post(
    browser_harness: _BrowserHarness, size: tuple[int, int]
) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness.root, 1, "日付順")
    await page.set_viewport_size({"width": size[0], "height": size[1]})
    detail = await _open(harness, path)
    posts, answer, send = detail.locator(".uwi-post"), detail.locator("#answer-input"), detail.locator("#save-answer-button")
    notice, alert = detail.locator("#detail-status"), detail.locator("#detail-alert")
    await answer.fill("書きかけ")

    _set_entry_state(path, "processing")
    harness.current_state.publish()
    await _expect(detail.locator("#detail-state")).to_have_attribute("data-state", "processing")
    await _expect(answer).to_have_value("書きかけ")
    await _expect(send).to_be_enabled()
    await _expect(notice).to_be_hidden()
    await _expect(alert).to_be_hidden()

    _agent_posts(path, "書いている間の返事。")
    harness.current_state.publish()
    await _expect(posts).to_have_count(3)
    await _expect(notice).to_contain_text("新しい投稿が届きました")
    await _expect(answer).to_have_value("書きかけ")
    await _screenshot(page, "4-arrived")
    await notice.get_by_role("button", name="操作通知を閉じる").press("Enter")
    await _expect(notice).to_be_hidden()
    await _expect(answer).to_be_focused()
    await _expect(answer).to_have_value("書きかけ")

    _set_entry_state(path, "inbox")
    await send.click()
    await _expect(posts).to_have_count(4)
    await _expect(alert).to_be_hidden()
    assert _own(path) == ["日付順", "書きかけ"]

    reply = "続きの返信\n2行目\n3行目"
    await answer.fill(reply)
    _agent_posts(path, "送る直前の返事。")
    await send.click()
    await _expect(alert).to_contain_text("未送信です。更新を読み、再送してください。")
    assert await measure(alert, "node => node.scrollHeight <= node.clientHeight")
    await _expect(posts).to_have_count(5)
    shown, notice_box = await measured_box(posts.last), await measured_box(alert)
    assert shown is not None and notice_box is not None
    assert shown["y"] >= notice_box["y"] + notice_box["height"] - 1
    await _expect(posts.last).to_be_in_viewport()
    await _expect(answer).to_have_value(reply)
    await _expect(answer).to_be_focused()
    assert _own(path) == ["日付順", "書きかけ"]
    await _screenshot(page, "5-not-sent")
    await send.click()
    await _expect(posts).to_have_count(6)
    await _expect(alert).to_be_hidden()
    assert _own(path) == ["日付順", "書きかけ", reply]


@routed_responses
@pytest.mark.parametrize("arrival", ["while-writing", pytest.param("on-save", marks=stale_screen), "while-failing"])
@pytest.mark.asyncio(loop_scope="session")
async def test_interrupted_edit_becomes_a_new_post(browser_harness: _BrowserHarness, arrival: str) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness.root, 1, "日付順")
    detail = await _open(harness, path, waiting=False)
    answer, save = detail.locator("#answer-input"), detail.locator("#save-answer-button")
    await detail.get_by_role("button", name="この回答を編集").click()
    await answer.fill("やはり名前順")
    held = _Held("POST", {"status": 500, "json": {"error": "合成の失敗"}})
    if arrival == "while-failing":
        await page.route("**/api/entries/answer", held)
        await save.click()
        await held.started.wait()
    _agent_posts(path, "日付順にしました。")
    if arrival == "while-failing":
        harness.current_state.publish()
        await _wait_for_detail_reload_deferred(page)
        held.release.set()
        await _expect(detail.locator("#detail-alert")).to_contain_text("合成の失敗")
        await _expect(detail.locator("#detail-status")).to_contain_text("直すことも取り消すこともできません")
    elif arrival == "while-writing":
        harness.current_state.publish()
        await _expect(detail.locator("#detail-status")).to_contain_text("直すことも取り消すこともできません")
        _agent_posts(path, "続けて届いた返事。")
        harness.current_state.publish()
        await _expect(detail.locator("#detail-status")).to_contain_text("新しい投稿が届きました")
        await _expect(detail.locator("#detail-status")).to_contain_text("直すことも取り消すこともできません")
    else:
        await save.click()
        await _expect(detail.locator("#detail-alert")).to_contain_text("直すことも取り消すこともできません")
    await _expect(answer).to_have_value("やはり名前順")
    await _expect(save).to_have_text("送信")
    await _expect(detail.locator("#cancel-answer-edit-button")).to_be_hidden()
    assert _own(path) == ["日付順"]
    await save.click()
    await _expect(detail.locator(".uwi-post")).to_have_count(5 if arrival == "while-writing" else 4)
    assert _own(path) == ["日付順", "やはり名前順"]
    await page.keyboard.press("Escape")
    await _expect(detail).to_be_hidden()


@stale_screen
@pytest.mark.asyncio(loop_scope="session")
async def test_retraction_after_a_new_post_says_it_is_no_longer_possible(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    path = _write(harness.root, 1, "日付順")
    detail = await _open(harness, path)
    await detail.get_by_role("button", name="この回答を編集").click()
    await detail.locator("#answer-input").fill("")
    _agent_posts(path, "日付順にしました。")
    await detail.locator("#save-answer-button").click()
    await _expect(detail.locator("#detail-alert")).to_contain_text("続きは新しい投稿で書いてください")
    await _expect(detail.locator(".uwi-post")).to_have_count(3)
    assert _own(path) == ["日付順"]


@pytest.mark.parametrize("mode", ["adopt", "edit"])
@pytest.mark.parametrize("posted", [False, True], ids=["started", "posted"])
@pytest.mark.asyncio(loop_scope="session")
async def test_draft_can_be_sent_after_leaving_another_mode(browser_harness: _BrowserHarness, mode: str, posted: bool) -> None:
    harness = browser_harness
    path = _write(harness.root, 1, "日付順")
    detail = await _open(harness, path, waiting=False)
    answer, posts = detail.locator("#answer-input"), detail.locator(".uwi-post")
    await answer.fill("書きかけ")
    await detail.locator("#detail-more > summary").click()
    await detail.locator(f"#{mode}-button").click()
    if posted:
        _agent_posts(path, "採否の欄を開いている間の返事。")
    else:
        _set_entry_state(path, "processing")
    harness.current_state.publish()
    await _expect(detail.locator("#detail-alert")).to_contain_text("外部で項目が更新されました")
    await detail.locator("#cancel-decision-button" if mode == "adopt" else "#cancel-detail-edit-button").click()
    await _expect(posts).to_have_count(3 if posted else 2)
    await _expect(detail.locator("#detail-alert")).to_be_hidden()
    await _expect(answer).to_have_value("書きかけ")
    await detail.locator("#save-answer-button").click()
    await _expect(posts).to_have_count(4 if posted else 3)
    assert _own(path) == ["日付順", "書きかけ"]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_reply_during_sending_is_shown(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness.root, 1)
    detail = await _open(harness, path)

    async def reply_first(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        _agent_posts(path, "すぐの返事。")
        harness.current_state.publish()
        await _wait_for_detail_reload_deferred(page)
        await route.fulfill(response=response)

    await page.route("**/api/entries/answer", reply_first)
    await detail.locator("#answer-input").fill("日付順")
    await detail.locator("#save-answer-button").click()
    await _expect(detail.locator(".uwi-post")).to_have_count(3)
    await _expect(detail.locator(".uwi-post").last).to_contain_text("すぐの返事。")


@routed_responses
@pytest.mark.parametrize("size", [(1280, 800), (320, 640)], ids=["wide", "narrow"])
@pytest.mark.asyncio(loop_scope="session")
async def test_moving_keeps_buttons_in_place_and_drops_old_notice(
    browser_harness: _BrowserHarness, size: tuple[int, int]
) -> None:
    harness, page = browser_harness, browser_harness.page
    first, second = _write(harness.root, 1), _write(harness.root, 2, "日付順")
    await page.set_viewport_size({"width": size[0], "height": size[1]})
    detail = await _open(harness, first)
    following = detail.locator("#waiting-next-button")

    async def place() -> float:
        box = await measured_box(following)
        assert box is not None
        return box["y"]

    before = await place()
    await detail.locator("#answer-choices button").first.click()
    await detail.locator("#save-answer-button").click()
    await _expect(detail.locator("#answer-choices")).to_be_hidden()
    assert abs(await place() - before) < 1, "選択肢が消えても、移動のボタンの位置は変わらない"
    await detail.locator("#answer-input").fill("書きかけ")
    _agent_posts(first, "返事。")
    harness.current_state.publish()
    await _expect(detail.locator("#detail-status")).to_contain_text("届きました")

    started, release = asyncio.Event(), asyncio.Event()

    async def hold(route: playwright.async_api.Route) -> None:
        started.set()
        await release.wait()
        await route.continue_()

    await page.route(f"**/api/entries/{second.name}", hold)
    await following.press("Enter")
    await started.wait()
    await _expect(following).to_be_focused()
    await _expect(following).to_have_attribute("aria-busy", "true")
    await _screenshot(page, "7-moving")
    release.set()
    await _expect(detail.locator("#detail-filename")).to_have_text(second.name)
    await _expect(following).not_to_have_attribute("aria-busy", "true")
    await _expect(detail.locator("#detail-status")).to_be_hidden()
    assert abs(await place() - before) < 1


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_saved_but_unsynced_post_is_shown_without_leaving_the_draft(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness.root, 1)
    detail = await _open(harness, path)

    async def unsynced(route: playwright.async_api.Route) -> None:
        await route.fetch()
        await route.fulfill(status=500, json={"code": "sync_incomplete", "error": "保存済みだが同期していない"})

    await page.route("**/api/entries/answer", unsynced)
    await detail.locator("#answer-input").fill("日付順")
    await detail.locator("#save-answer-button").click()
    await _expect(detail.locator("#detail-alert")).to_contain_text("同期していない")
    await _expect(detail.locator(".uwi-post")).to_have_count(2)
    await _expect(detail.locator("#answer-input")).to_have_value("")
    assert _own(path) == ["日付順"]


@pytest.mark.asyncio(loop_scope="session")
async def test_closed_thread_folds_choices_and_moves_on(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    first, second, third = (_write(harness.root, number) for number in (1, 2, 3))
    second.write_text(
        second.read_text(encoding="utf-8").replace("question_type: choice", "question_type: post-approval"), encoding="utf-8"
    )
    thread = uwi_thread.new_report_thread(
        "# 報告: 並びを日付順にした\n\n本文",
        question=uwi_thread.question_input_from_json(
            json.dumps({"question": uwi_thread.POST_APPROVAL_QUESTION, "choices": ["その対応で問題無い", "問題がある"]})
        )[0],
    )
    head = second.read_text(encoding="utf-8").split("---\n\n", 1)[0]
    second.write_text(head + "---\n\n" + thread.render(), encoding="utf-8")
    detail = await _open(harness, second)
    await detail.get_by_role("button", name="その対応で問題無い", exact=True).click()
    await detail.locator("#save-answer-button").click()
    await _expect(detail.locator("#detail-state")).to_have_attribute("data-state", "adopted")
    await _expect(detail.locator(".uwi-post-user")).to_have_count(1)
    assert wi_entries.entry_state_of(second) == "adopted"
    await _expect(detail.locator("#answer-choices")).to_be_hidden()
    await _screenshot(page, "6-adopted")
    await detail.locator("#waiting-next-button").click()
    await _expect(detail.locator("#detail-filename")).to_have_text(third.name)
    await detail.locator("#waiting-previous-button").click()
    await _expect(detail.locator("#detail-filename")).to_have_text(first.name)
    await _expect(detail.locator("#waiting-previous-button")).to_be_disabled()
    assert _own(first) == [] and _own(third) == []

    _set_entry_state(first, "rejected")
    harness.current_state.publish()
    await _expect(detail.locator("#detail-state")).to_have_attribute("data-state", "rejected")
    await _expect(detail.locator("#answer-choices")).to_be_hidden()
    await _expect(detail.locator(".uwi-post-past-choices")).to_have_count(1)
    await _expect(detail.locator("#save-answer-button")).to_be_enabled()
