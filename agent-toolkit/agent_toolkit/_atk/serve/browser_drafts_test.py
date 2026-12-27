import asyncio
import pathlib
import re
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import config_usage
from agent_toolkit._atk.serve.browser_settings_test import _open_setting, _remotes, isolate_observation_refresh  # noqa: F401
from agent_toolkit._atk.serve.browser_wi_creation_test import registered_create_targets  # noqa: F401
from agent_toolkit._atk.wi import attachments, uwi_thread
from agent_toolkit._testing.screen_order import lost_answer
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import _browser_fixture, _BrowserHarness  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import SEND_ATTEMPTS, lose_answers, routed_responses, wait_out_resends
from agent_toolkit._testing.serve_browser_wi_support import (
    _entry_path,
    _hold_asking,
    _open_detail_more_if_needed,
    _restore_draft,
    _wait_create_candidates,
)
from agent_toolkit._testing.serve_layout_guard import GROUP_GAPS_SCRIPT

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect
_OFFER = "前回の書きかけを戻す"
_AWI = "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\nsource: session-review\n---\n\n# 対象\n\n本文\n"

_LABEL_GAP = "node => node.getBoundingClientRect().top - node.labels[0].getBoundingClientRect().bottom"


def _prompts(page: playwright.async_api.Page) -> list[str]:
    found: list[str] = []

    async def record(dialog: playwright.async_api.Dialog) -> None:
        found.append(dialog.message or dialog.type)
        await dialog.accept()

    page.on("dialog", record)
    return found


def _offer(scope: playwright.async_api.Locator) -> playwright.async_api.Locator:
    return scope.get_by_role("button", name=_OFFER)


def _notice(scope: playwright.async_api.Locator) -> playwright.async_api.Locator:
    return scope.locator("[data-draft-notice]:visible")


async def _open_target(harness: _BrowserHarness, name: str = "target.md") -> playwright.async_api.Locator:
    await harness.page.goto(f"{harness.base_url}/?filename={name}")
    detail = harness.page.locator("#detail-dialog")
    await _expect(detail.locator("#detail-filename")).to_have_text(name)
    return detail


def _thread(path: pathlib.Path, *posts: uwi_thread.Post) -> None:
    question, _extra, _type = uwi_thread.question_input_from_json(
        '{"question": "どちらにしますか？", "choices": [{"label": "A"}, {"label": "B"}], "body": "背景"}'
    )
    thread = uwi_thread.new_question_thread(question)
    path.write_text(
        "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nsource: agent\nquestion_type: choice\n---\n\n"
        + thread.with_posts([*thread.posts, *posts]).render(),
        encoding="utf-8",
    )


@pytest.mark.cpu_limit(2.0, reason="新規追加の書きかけと添付を、再読み込みと登録の前後で実ブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.usefixtures("registered_create_targets")
async def test_creation_comes_back_after_reload_until_it_is_added(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    prompts = _prompts(page)
    await page.goto(browser_harness.base_url + "/")
    opener = page.get_by_role("button", name="新規追加")
    dialog = page.locator("#create-dialog")
    content = dialog.locator("#create-content")
    await opener.click()
    await dialog.locator("#create-kind").select_option("uwi")
    await dialog.locator("#create-question-type").select_option("choice")
    await dialog.locator("#create-choices").fill("A\nB")
    await dialog.locator("#create-target").select_option("github.com/example/repo")
    await content.press_sequentially("続きは後で ")
    await dialog.locator("#create-attachment-input").set_input_files(
        {"name": "note.txt", "mimeType": "text/plain", "buffer": b"note"}
    )
    await _expect(content).to_have_value("続きは後で attachment:note.txt")
    await _expect(content).to_have_attribute("data-draft-kept", "")
    await page.reload()
    await _wait_create_candidates(page)
    for _ in range(2):
        await opener.click()
        await _expect(content).to_have_value("")
        await _expect(dialog.locator("#create-kind")).to_have_value("awi")
        await _expect(_offer(dialog)).to_be_visible()
        await dialog.locator("#create-confirm-plan").check()
        await dialog.locator("#create-close-button").click()
    await opener.click()
    await _restore_draft(dialog)
    await _expect(content).to_be_focused()
    await _expect(content).to_have_value("続きは後で attachment:note.txt")
    await _expect(dialog.locator("#create-kind")).to_have_value("uwi")
    await _expect(dialog.locator("#create-choices")).to_have_value("A\nB")
    await _expect(dialog.locator("#create-attachment-list .attachment-name")).to_have_text(["note.txt"])
    await dialog.get_by_role("button", name="追加", exact=True).click()
    await _expect(dialog).to_be_hidden()
    assert [path.read_bytes() for path in browser_harness.root.glob("attachments/*/note.txt")] == [b"note"]
    await opener.click()
    await _expect(content).to_have_value("")
    await _expect(_notice(dialog)).to_have_count(0)
    assert not prompts


@pytest.mark.cpu_limit(4.0, reason="詳細の3つの欄を、閉じる・再読み込み・保存の前後で実ブラウザーで確かめる。")
@pytest.mark.parametrize(
    ("opener", "field", "submit"),
    [
        ("#edit-button", "#edit-content", "#save-entry-button"),
        ("#user-comment-button", "#user-comment-input", "#save-user-comment-button"),
        ("#adopt-button", "#decision-note", "#confirm-adopt-button"),
    ],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_detail_field_starts_clean_until_the_draft_is_restored(
    browser_harness: _BrowserHarness, opener: str, field: str, submit: str
) -> None:
    page = browser_harness.page
    prompts = _prompts(page)
    for name in ("target.md", "other.md"):
        _entry_path(browser_harness.root, name).write_text(_AWI, encoding="utf-8")
    detail = await _open_target(browser_harness)
    control = detail.locator(field)

    async def start() -> None:
        await _expect(detail.locator("#detail-filename")).not_to_be_empty()
        await detail.locator("#detail-more").evaluate("node => node.open = true")
        await detail.locator(opener).click()

    await start()
    saved = await control.input_value()
    await control.fill(saved + "書きかけ")
    await detail.locator("#detail-close-button").click()
    await _expect(detail).to_be_hidden()
    await _open_target(browser_harness, "other.md")
    await start()
    await _expect(control).to_have_value(saved)
    await _expect(_offer(detail)).to_have_count(0)
    for _ in range(2):
        await _open_target(browser_harness)
        await start()
        await _expect(control).to_have_value(saved)
        await _expect(_offer(detail)).to_be_visible()
    await _restore_draft(detail)
    await _expect(control).to_have_value(saved + "書きかけ")
    await _expect(control).to_be_focused()
    await page.reload()
    await start()
    top = await measure(control, "node => node.offsetTop")
    offered = await page.evaluate(GROUP_GAPS_SCRIPT)
    await control.fill(saved + "別の文")
    await _expect(_offer(detail)).to_have_count(0)
    assert await measure(control, "node => node.offsetTop") == top
    assert not offered + await page.evaluate(GROUP_GAPS_SCRIPT)
    assert await measure(control, _LABEL_GAP) < 40, "ラベルと欄の間に、書きかけの案内の場所が入っている"
    await page.reload()
    await start()
    await _restore_draft(detail)
    await _expect(control).to_have_value(saved + "別の文")
    await page.reload()
    await start()
    top = await measure(control, "node => node.offsetTop")
    await control.fill(saved + "消す文")
    await control.fill(saved)
    assert await measure(control, "node => node.offsetTop") == top
    await page.reload()
    await _expect(detail.locator("#detail-filename")).to_have_text("target.md")
    await start()
    await _expect(control).to_have_value(saved)
    await _expect(_offer(detail)).to_have_count(0)

    await control.fill(saved + "送る内容")
    await detail.locator(submit).click()
    await _expect(detail).to_be_hidden()
    keys = await page.evaluate("Object.keys(localStorage).filter(key => key.includes(':draft:'))")
    assert keys == []
    assert not prompts


@pytest.mark.asyncio(loop_scope="session")
async def test_reply_draft_reports_new_posts_and_keeps_a_lost_edit(browser_harness: _BrowserHarness) -> None:
    path = _entry_path(browser_harness.root, "target.md")
    mine = uwi_thread.user_post("元の回答")
    _thread(path, mine)
    detail = await _open_target(browser_harness)
    answer = detail.locator("#answer-input")
    await answer.fill("続けて送る文")
    await detail.locator("#edit-answer-button").click()
    await _expect(answer).to_have_value("元の回答")
    await answer.fill("直しかけ")
    await detail.locator("#cancel-answer-edit-button").click()
    await _expect(answer).to_have_value("")
    await _expect(_offer(detail)).to_be_visible()

    _thread(path, mine, uwi_thread.agent_post("返事です。", kind="reply"))
    detail = await _open_target(browser_harness)
    await _expect(answer).to_have_value("")
    await _restore_draft(detail)
    await _expect(answer).to_have_value("直しかけ")
    await _expect(_notice(detail)).to_contain_text("直していた投稿はもう直せないため、新しい投稿として送れます。")
    await answer.press("Control+Enter")
    await _expect(detail.locator(".uwi-post-user").last).to_contain_text("直しかけ")
    await _expect(answer).to_have_value("")
    await _restore_draft(detail)
    await _expect(answer).to_have_value("続けて送る文")
    await _expect(_notice(detail)).to_contain_text("エージェントの新しい投稿が届いています。")
    await answer.press("Control+Enter")
    await _expect(detail.locator(".uwi-post-user").last).to_contain_text("続けて送る文")
    await _expect(answer).to_have_value("")
    await _expect(_notice(detail)).to_have_count(0)


@pytest.mark.parametrize("reply", [True, False], ids=["answer", "edit"])
@pytest.mark.asyncio(loop_scope="session")
async def test_unsent_file_survives_matching_external_text_and_masked_name(
    browser_harness: _BrowserHarness, reply: bool
) -> None:
    page, root = browser_harness.page, browser_harness.root
    path = _entry_path(root, "target.md")
    if reply:
        _thread(path)
    else:
        path.write_text(_AWI, encoding="utf-8")
    detail = await _open_target(browser_harness)
    if not reply:
        await detail.locator("#edit-button").click()
    control = detail.locator("#answer-input" if reply else "#edit-content")
    await control.press("Control+End")
    await detail.locator("#answer-attachment-input" if reply else "#edit-attachment-input").set_input_files(
        {"name": "server.log", "mimeType": "", "buffer": b"mine"}
    )
    await _expect(control).to_have_attribute("data-draft-kept", "")
    text = await control.input_value()
    changes = attachments.Changes(added=[("server.log", b"password=k7Qzk7Qzk7Qzk7Qzk7Qz")])
    with changes.applied(root, path.name):
        if reply:
            _thread(path, uwi_thread.user_post(text))
        else:
            path.write_text(text + "\n", encoding="utf-8")
    assert changes.masked == ["server.log"]
    folder = root / "attachments/target"
    other = (folder / "server.log").read_bytes()
    await page.reload()
    if not reply:
        await detail.locator("#edit-button").click()
    await _expect(_offer(detail)).to_be_visible()
    await _restore_draft(detail)
    await _expect(control).to_have_value(re.compile(r"attachment:server-2\.log"))
    if not reply:
        await detail.locator("#reload-edit-button").click()
        await page.locator("#confirm-dialog").get_by_role("button", name="本文を置き換える").click()
    await detail.locator("#save-answer-button" if reply else "#save-entry-button").click()
    if reply:
        await _expect(detail.locator(".uwi-post-user")).to_have_count(2)
    else:
        await _expect(detail).to_be_hidden()
    assert (folder / "server.log").read_bytes() == other
    assert (folder / "server-2.log").read_bytes() == b"mine"
    saved = path.read_text(encoding="utf-8")
    assert "attachment:server.log" in saved and "attachment:server-2.log" in saved


@lost_answer
@routed_responses
@pytest.mark.parametrize("reply", [True, False], ids=["answer", "edit"])
@pytest.mark.asyncio(loop_scope="session")
async def test_unanswered_masked_attachment_is_saved_once_after_reload(browser_harness: _BrowserHarness, reply: bool) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "target.md")
    if reply:
        _thread(path)
    else:
        path.write_text(_AWI, encoding="utf-8")
    await page.clock.install()
    detail = await _open_target(browser_harness)
    if reply:
        control = detail.locator("#answer-input")
        await control.fill("これで進めて ")
    else:
        await detail.locator("#edit-button").click()
        control = detail.locator("#edit-content")
        await control.press("Control+End")
    prefix = "answer" if reply else "edit"
    secret = b"password=k7Qzk7Qzk7Qzk7Qzk7Qz"
    await detail.locator(f"#{prefix}-attachment-input").set_input_files(
        {"name": "server.log", "mimeType": "", "buffer": secret}
    )
    await _expect(control).to_have_attribute("data-draft-kept", "")
    sent = await lose_answers(page, "**/api/entries/" + ("answer" if reply else "target.md"), SEND_ATTEMPTS)
    await _hold_asking(page)
    submit = detail.locator("#save-answer-button" if reply else "#save-entry-button")
    await submit.click()
    await wait_out_resends(page, detail.locator("#detail-alert"), "未確認")
    saved = (browser_harness.root / "attachments/target/server.log").read_bytes()
    assert secret not in saved and len(saved) != len(secret)
    text = path.read_text(encoding="utf-8")
    await page.reload()
    if not reply:
        await detail.locator("#edit-button").click()
    await _restore_draft(detail)
    await submit.click()
    if reply:
        await _expect(detail.locator("#detail-announcement")).to_contain_text("回答しました")
        await _expect(detail.locator(".uwi-post-user")).to_have_count(1)
    else:
        await _expect(detail).to_be_hidden()
    assert len(sent) == SEND_ATTEMPTS + 1 and len(set(sent)) == 1
    assert path.read_text(encoding="utf-8") == text
    keys = "Object.keys(localStorage).filter(key => key.includes(':draft:'))"
    assert await page.evaluate(keys) == []


@pytest.mark.cpu_limit(3.0, reason="直しかけを置き換えた返信を、開き直すたびに実ブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_new_reply_replaces_a_lost_edit_without_being_taken_for_it(browser_harness: _BrowserHarness) -> None:
    path = _entry_path(browser_harness.root, "target.md")
    mine = uwi_thread.user_post("元の回答")
    _thread(path, mine)
    detail = await _open_target(browser_harness)
    answer = detail.locator("#answer-input")
    await detail.locator("#edit-answer-button").click()
    await answer.fill("直しかけ")
    _thread(path, mine, uwi_thread.agent_post("返事です。", kind="reply"))
    detail = await _open_target(browser_harness)
    await _expect(_offer(detail)).to_be_visible()
    await answer.fill("新しい返信")
    detail = await _open_target(browser_harness)
    await _restore_draft(detail)
    await _expect(answer).to_have_value("新しい返信")
    await _expect(_notice(detail)).to_have_count(0)


@pytest.mark.cpu_limit(3.0, reason="外部の更新と確認の前後で、戻す前の書きかけを実ブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_offered_reply_survives_an_update_and_does_not_block_confirming(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "target.md")
    thread = uwi_thread.new_report_thread("# 報告: 一覧を日付順にした\n\n本文")

    def write(*posts: uwi_thread.Post) -> None:
        path.write_text(
            "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nsource: agent\nquestion_type: report\n---\n\n"
            + thread.with_posts([*thread.posts, *posts]).render(),
            encoding="utf-8",
        )

    write()
    detail = await _open_target(browser_harness)
    answer = detail.locator("#answer-input")
    await answer.fill("書きかけの返信")
    detail = await _open_target(browser_harness)
    await _expect(_offer(detail)).to_be_visible()
    write(uwi_thread.agent_post("追加の報告です。", kind="reply"))
    await page.evaluate("async () => (await import('./static/wi.js')).reloadFromExternalChange()")
    await _expect(detail.locator(".uwi-post")).to_have_count(2)
    await _expect(answer).to_have_value("")
    await _restore_draft(detail)
    await _expect(_notice(detail)).to_contain_text("エージェントの新しい投稿が届いています。")
    await detail.locator("#confirm-report-button").click()
    await _expect(detail.locator("#answer-input-error")).to_contain_text("入力を消してから確認してください。")

    detail = await _open_target(browser_harness)
    await _expect(_offer(detail)).to_be_visible()
    await detail.locator("#confirm-report-button").click()
    await _expect(page.get_by_role("status").filter(has_text="確認済みにしました")).to_be_visible()


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="更新の応答を止めた間の操作を、応答の前後で実ブラウザーで確かめる。")
@pytest.mark.parametrize("action", ["restore", "write", "ignore"])
@pytest.mark.asyncio(loop_scope="session")
async def test_reply_draft_handled_while_an_update_is_being_read(browser_harness: _BrowserHarness, action: str) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "target.md")
    _thread(path)
    detail = await _open_target(browser_harness)
    answer = detail.locator("#answer-input")
    await answer.fill("前の文")
    detail = await _open_target(browser_harness)
    await _expect(_offer(detail)).to_be_visible()
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(route: playwright.async_api.Route) -> None:
        started.set()
        await release.wait()
        await route.continue_()

    _thread(path, uwi_thread.agent_post("補足です。", kind="reply"))
    await page.route("**/api/entries/target.md", hold)
    await page.evaluate("async () => { void (await import('./static/wi.js')).reloadFromExternalChange(); }")
    await asyncio.wait_for(started.wait(), 20)
    if action == "restore":
        await _restore_draft(detail)
    elif action == "write":
        await answer.fill("新しい文")
    release.set()
    await _expect(detail.locator(".uwi-post")).to_have_count(2)
    await _expect(answer).to_have_value({"restore": "前の文", "write": "新しい文", "ignore": ""}[action])
    await _expect(_offer(detail)).to_have_count(1 if action == "ignore" else 0)
    detail = await _open_target(browser_harness)
    await _restore_draft(detail)
    await _expect(answer).to_have_value("新しい文" if action == "write" else "前の文")


async def _fail_at_proxy(route: playwright.async_api.Route) -> None:
    await route.fulfill(status=502, content_type="text/html", body="<!DOCTYPE html><h1>Bad Gateway</h1>")


@routed_responses
@pytest.mark.parametrize("lost", ["connection", "proxy"])
@pytest.mark.asyncio(loop_scope="session")
async def test_unanswered_creation_does_not_claim_a_failure(browser_harness: _BrowserHarness, lost: str) -> None:
    page = browser_harness.page

    async def lose(route: playwright.async_api.Route) -> None:
        await route.fetch()
        await (_fail_at_proxy(route) if lost == "proxy" else route.abort())

    await page.clock.install()
    await page.goto(browser_harness.base_url + "/")
    await page.get_by_role("button", name="新規追加").click()
    dialog = page.locator("#create-dialog")
    await dialog.locator("#create-content").fill("---\ntarget_repo: example/repo\n---\n\n本文")
    await page.route(lambda url: url.endswith("/api/entries"), lose)
    await dialog.get_by_role("button", name="追加", exact=True).click()
    alert = dialog.locator("#create-alert")
    await wait_out_resends(page, alert, "確かめられません。")
    await _expect(alert).to_contain_text("項目を追加できたか確かめられません。")
    await _expect(alert).to_contain_text("もう一度押すと、結果を確かめられます。")
    await _expect(alert).not_to_contain_text("できませんでした")
    await _expect(dialog.locator("#create-content")).to_have_value("---\ntarget_repo: example/repo\n---\n\n本文")
    await page.reload()
    await page.get_by_role("button", name="新規追加").click()
    await _expect(dialog.locator("#create-content")).to_have_value("")
    await _expect(_notice(dialog)).to_contain_text("追加できたか確かめられていません。")
    await _restore_draft(dialog)
    await _expect(_notice(dialog)).to_contain_text("追加できたか確かめられていません。")


@routed_responses
@pytest.mark.parametrize("recovers", [True, False])
@pytest.mark.asyncio(loop_scope="session")
async def test_creation_on_a_stalled_line_is_resent_or_gives_up(browser_harness: _BrowserHarness, recovers: bool) -> None:
    page = browser_harness.page
    sent: list[str] = []
    stalled = asyncio.Event()

    async def stall(route: playwright.async_api.Route) -> None:
        if route.request.method != "POST":
            await route.fallback()
            return
        sent.append(route.request.headers["x-atk-write-id"])
        if recovers and len(sent) == 1:
            await route.fetch()
        if recovers and len(sent) > 1:
            await route.continue_()
        else:
            stalled.set()

    content = "---\ntarget_repo: github.com/example/repo\n---\n\n弱い回線からの本文"
    await page.clock.install()
    await page.goto(browser_harness.base_url + "/")
    await page.get_by_role("button", name="新規追加").click()
    dialog = page.locator("#create-dialog")
    await dialog.locator("#create-content").fill(content)
    await page.route(lambda url: url.endswith("/api/entries"), stall)
    await dialog.get_by_role("button", name="追加", exact=True).click()
    await asyncio.wait_for(stalled.wait(), 20)
    await page.clock.run_for(30_000)
    await _expect(dialog.locator("#create-retry")).to_contain_text("自動で送り直しています")
    if recovers:
        await page.clock.run_for(2_000)
        await _expect(dialog).to_be_hidden()
        marker = "弱い回線からの本文".encode()
        saved = [path for path in browser_harness.root.rglob("*.md") if marker in path.read_bytes()]
        assert len(saved) == 1
    else:
        alert = dialog.locator("#create-alert")
        await wait_out_resends(page, alert, "確かめられません。")
        await _expect(alert).to_contain_text("項目を追加できたか確かめられません。")
        await _expect(dialog.locator("#create-retry")).to_be_hidden()
        await _expect(dialog.locator("#create-content")).to_have_value(content)
        assert len(sent) == 4
    assert len(set(sent)) == 1


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_proxy_error_leaves_adoption_unconfirmed(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    _entry_path(browser_harness.root, "target.md").write_text(_AWI, encoding="utf-8")
    await page.clock.install()
    detail = await _open_target(browser_harness)
    await page.route("**/api/entries/adopt", _fail_at_proxy)
    await detail.locator("#detail-more").evaluate("node => node.open = true")
    await detail.locator("#adopt-button").click()
    await detail.locator("#confirm-adopt-button").click()
    await wait_out_resends(page, detail.locator("#detail-alert"), "採用できたか確かめられません。")
    await _expect(detail.locator("#detail-alert")).to_contain_text("もう一度押すと、結果を確かめられます。")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.usefixtures("registered_create_targets")
async def test_attachment_kept_after_adding_does_not_revive_the_draft(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    await _wait_create_candidates(page)
    opener = page.get_by_role("button", name="新規追加")
    dialog = page.locator("#create-dialog")
    await opener.click()
    await dialog.locator("#create-target").select_option("github.com/example/repo")
    await dialog.locator("#create-content").fill("本文 ")
    await page.evaluate(
        """() => {
          const input = document.querySelector('#create-attachment-input');
          const files = new DataTransfer();
          files.items.add(new File(['x'], 'a.txt'));
          input.files = files.files;
          input.dispatchEvent(new Event('change', {bubbles: true}));
          document.querySelector('#create-submit-button').click();
        }"""
    )
    await _expect(dialog).to_be_hidden()
    assert [path.read_bytes() for path in browser_harness.root.glob("attachments/*/a.txt")] == [b"x"]
    await opener.click()
    await _expect(dialog.locator("#create-content")).to_have_value("")
    await _expect(_notice(dialog)).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_lost_attachment_asks_to_attach_again(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    _thread(_entry_path(browser_harness.root, "target.md"))
    detail = await _open_target(browser_harness)
    answer = detail.locator("#answer-input")
    await answer.fill("画像を見て ")
    await detail.locator("#answer-attachment-input").set_input_files(
        {"name": "shot.txt", "mimeType": "text/plain", "buffer": b"x"}
    )
    await _expect(answer).to_have_attribute("data-draft-kept", "")
    await page.evaluate(
        """async () => {
          const {writeDraftFiles, draftKeys} = await import('./static/drafts.js');
          await writeDraftFiles(draftKeys('answer:')[0], []);
        }"""
    )
    detail = await _open_target(browser_harness)
    await _restore_draft(detail)
    await _expect(detail.locator("#answer-attachment-error")).to_have_text(
        "shot.txtは残っていないため、戻せませんでした。もう一度添付してください。"
    )
    await _expect(answer).to_have_value("画像を見て ")
    await _expect(detail.locator("#answer-attachment-list")).to_be_hidden()


@pytest.mark.cpu_limit(3.0, reason="設定の通常の値と秘密の値を、再読み込みと保存の前後で実ブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_setting_draft_comes_back_but_secret_is_never_stored(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    prompts = _prompts(page)
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings?group=serve")
    port = page.locator('[data-setting="serve_port"]')
    await _open_setting(port)
    field = port.locator("input").first
    saved = await field.input_value()
    await field.press_sequentially("9")
    changed = await field.input_value()
    await page.reload()
    await _open_setting(port)
    await _expect(field).to_have_value(saved)
    await _expect(port.locator(".settings-draft-state")).to_be_hidden()
    await _restore_draft(port)
    await _expect(field).to_have_value(changed)
    await _expect(field).to_be_focused()
    await _expect(port.locator(".settings-draft-state")).to_be_visible()
    await field.fill("54003")
    await port.get_by_role("button", name="保存", exact=True).click()
    await _expect(port.locator(".settings-item-result")).to_have_text("保存しました。")
    assert not prompts

    await page.goto(screen_harness.base_url + "/settings?group=connections")
    secret = page.locator('[data-setting="gemini_payg_api_key"]')
    await _open_setting(secret)
    await secret.locator("input").first.press_sequentially("fake-secret")
    assert "fake-secret" not in typing.cast(str, await page.evaluate("JSON.stringify(localStorage)"))
    await page.reload()
    assert prompts == ["beforeunload"]


@pytest.mark.cpu_limit(3.0, reason="一時指定の値と期限を、外での変更の前後で実ブラウザーで開き直して確かめる。")
@pytest.mark.parametrize("changed", ["", "value", "until"])
@pytest.mark.asyncio(loop_scope="session")
async def test_temporary_draft_reports_values_changed_elsewhere(screen_harness: _ScreenHarness, changed: str) -> None:
    page = screen_harness.page
    key = "codex_payg_weekly_budget_usd"
    before, after = "2099-01-02T03:04:05+00:00", "2099-02-03T04:05:06+00:00"
    config_usage.update_temporary(key, "5", before)
    await screen_harness.prepare_values()
    row = page.locator('[data-temporary-host=""]')
    until = row.locator("input[type=datetime-local]")
    value = row.get_by_label(key, exact=True)

    async def show() -> None:
        await page.goto(screen_harness.base_url + "/settings?group=temporary")
        await row.locator(":scope > summary").click()
        await _expect(value).to_be_visible()

    await show()
    await (until.fill("2099-03-04T05:06:07") if changed == "until" else value.fill("7"))
    await page.goto(screen_harness.base_url + "/usage")
    if changed:
        config_usage.update_temporary(key, "20" if changed == "value" else "5", after if changed == "until" else before)
        await screen_harness.prepare_values()
    await show()
    await _expect(until if changed == "until" else value).not_to_have_value(
        "2099-03-04T05:06:07" if changed == "until" else "7"
    )
    await _restore_draft(row)
    await _expect(until if changed == "until" else value).to_have_value("2099-03-04T05:06:07" if changed == "until" else "7")
    if changed:
        latest = "20" if changed == "value" else "2099-02-03 "
        await _expect(row.locator(".settings-row-result:visible")).to_contain_text(f"保存値が変わりました（最新: {latest}")
        await _expect(row.locator(".settings-row-result:visible")).to_contain_text("保存すると入力した値で上書きします。")
    else:
        await _expect(_notice(row)).to_have_count(0)
        await row.locator(":scope > summary").focus()
        config_usage.update_temporary(key, "20", before)
        await screen_harness.prepare_values()
        await page.evaluate("() => document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'resync'}}))")
        await _expect(row.locator(".settings-row-result:visible")).to_contain_text("保存値が変わりました（最新: 20）")
        await _expect(value).to_have_value("7")


@pytest.mark.cpu_limit(3.0, reason="3ホストの設定を実ブラウザーで開き直して確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_writing_one_host_keeps_the_draft_of_another(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remotes(tmp_path, monkeypatch, ("alpha", "beta"))
    page = screen_harness.page
    await screen_harness.prepare_values()
    item = page.locator('[data-setting="serve_host"]')
    alpha, beta = item.get_by_label("alpha"), item.get_by_label("beta")

    async def show() -> None:
        await page.goto(screen_harness.base_url + "/settings?group=serve")
        await _open_setting(item)
        await _expect(alpha).to_have_value("alpha-host")
        await _expect(beta).to_have_value("beta-host")

    await show()
    await alpha.fill("alpha-draft")
    await beta.fill("beta-draft")
    await page.goto(screen_harness.base_url + "/usage")
    await show()
    await alpha.fill("alpha-new")
    await _restore_draft(item)
    await _expect(alpha).to_have_value("alpha-new")
    await _expect(beta).to_have_value("beta-draft")


@pytest.mark.cpu_limit(3.0, reason="リポジトリの追加欄を実ブラウザーで開き直して確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_new_repository_starts_empty_until_the_draft_is_restored(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()
    editor = page.locator("[data-repository-add]")
    repo = editor.get_by_label("repo", exact=True)

    async def show() -> None:
        await page.goto(screen_harness.base_url + "/settings?group=repos")
        await editor.locator(":scope > summary").click()
        await _expect(repo).to_be_visible()

    await show()
    await repo.fill("github.com/example/draft")
    await page.goto(screen_harness.base_url + "/usage")
    await show()
    await _expect(repo).to_have_value("")
    await editor.get_by_label("edit", exact=True).select_option("allow")
    await _restore_draft(editor)
    await _expect(repo).to_have_value("github.com/example/draft")
    await _expect(editor.get_by_label("edit", exact=True)).to_have_value("deny")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_settings_explain_a_proxy_error(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.clock.install()
    await page.goto(screen_harness.base_url + "/settings?group=serve")
    port = page.locator('[data-setting="serve_port"]')
    await _open_setting(port)
    await port.locator("input").first.fill("54003")
    await page.route("**/api/settings*", _fail_at_proxy)
    await port.get_by_role("button", name="保存", exact=True).click()
    await wait_out_resends(page, port.locator(".settings-row-result"), "保存できたか確かめられません。")
    await page.reload()
    await _expect(page.locator("#update-status")).to_contain_text("設定を取得できません。")
    await _expect(page.locator("body")).not_to_contain_text("Unexpected token")


@pytest.mark.cpu_limit(2.0, reason="新規追加と詳細の編集で、本物のファイル選択の取り消しを実ブラウザーで起こす。")
@pytest.mark.asyncio(loop_scope="session")
async def test_cancelling_the_file_picker_keeps_the_dialog_and_the_draft(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    _entry_path(browser_harness.root, "target.md").write_text(_AWI, encoding="utf-8")
    cdp = await page.context.new_cdp_session(page)
    await page.goto(browser_harness.base_url + "/")
    for opener, dialog, field, picker in (
        (page.get_by_role("button", name="新規追加"), "#create-dialog", "#create-content", "#create-attachment-input"),
        (page.locator("#edit-button"), "#detail-dialog", "#edit-content", "#edit-attachment-input"),
    ):
        shown = page.locator(dialog)
        if dialog == "#detail-dialog":
            await page.locator("#entry-list .entry-row", has_text="target.md").click()
            await _open_detail_more_if_needed(page, "#edit-button")
        await opener.click()
        await shown.locator(field).fill("書きかけ ")
        await shown.locator(picker).set_input_files({"name": "note.txt", "mimeType": "text/plain", "buffer": b"note"})
        await _expect(shown.locator(field)).to_have_value(re.compile("書きかけ .*attachment:note.txt"))
        await cdp.send("Page.setInterceptFileChooserDialog", {"enabled": True, "cancel": True})
        assert await shown.locator(picker).evaluate(
            """input => new Promise(resolve => {
              input.addEventListener('cancel', event => setTimeout(() => resolve(event.isTrusted)), {once: true});
              input.click();
            })"""
        )
        await cdp.send("Page.setInterceptFileChooserDialog", {"enabled": False})
        await _expect(shown).to_be_visible()
        await _expect(shown.locator(field)).to_have_value(re.compile("書きかけ .*attachment:note.txt"))
        await _expect(shown.locator(".attachment-name")).to_have_text(["note.txt"])
        await shown.locator(field).press("Escape")
        await _expect(shown).to_be_hidden()
