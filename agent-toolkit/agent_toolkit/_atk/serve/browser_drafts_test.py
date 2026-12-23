"""書きかけの入力が確認なしに残り、同じ所を開き直すと戻り、送信・保存が済むと出ないことを確かめる。  pyfltr: allow-comment"""

import asyncio
import json
import pathlib
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import config_settings, config_usage
from agent_toolkit._atk.serve.browser_settings_test import _open_setting, isolate_observation_refresh  # noqa: F401
from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture, _BrowserHarness  # noqa: F401
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect
_RESTORED = "前回の書きかけを戻しました。"
_AWI = "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\nsource: session-review\n---\n\n# 対象\n\n本文\n"


def _prompts(page: playwright.async_api.Page) -> list[str]:
    """出た確認と離脱の警告を集める。1件も出ないことを確かめるために使う。  pyfltr: allow-comment"""
    found: list[str] = []

    async def record(dialog: playwright.async_api.Dialog) -> None:
        found.append(dialog.message or dialog.type)
        await dialog.accept()

    page.on("dialog", record)
    return found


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
async def test_creation_comes_back_after_reload_until_it_is_added(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        config_settings.config_env_name("repositories"), json.dumps({"github.com/example/repo": {"edit": "awi"}})
    )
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
    # pyfltr: allow-comment 添付の中身を残し終えてから読み直す。
    await _expect(content).to_have_attribute("data-draft-kept", "")
    await page.reload()
    await opener.click()
    await _expect(content).to_have_value("続きは後で attachment:note.txt")
    await _expect(dialog.locator("#create-kind")).to_have_value("uwi")
    await _expect(dialog.locator("#create-choices")).to_have_value("A\nB")
    await _expect(dialog.locator("#create-attachment-list .attachment-name")).to_have_text(["note.txt"])
    await _expect(_notice(dialog)).to_contain_text(_RESTORED)
    await _notice(dialog).get_by_role("button", name="書きかけを捨てる").click()
    await _expect(content).to_have_value("")
    await _notice(dialog).get_by_role("button", name="元に戻す").click()
    await _expect(content).to_have_value("続きは後で attachment:note.txt")
    await _expect(dialog.locator("#create-attachment-list .attachment-name")).to_have_text(["note.txt"])
    await dialog.get_by_role("button", name="追加", exact=True).click()
    await _expect(dialog).to_be_hidden()
    assert [path.read_bytes() for path in browser_harness.root.glob("attachments/*/note.txt")] == [b"note"]
    await opener.click()
    await _expect(content).to_have_value("")
    await _expect(_notice(dialog)).to_have_count(0)
    assert not prompts


@pytest.mark.cpu_limit(2.0, reason="詳細の3つの欄を、閉じる・再読み込み・保存の前後で実ブラウザーで確かめる。")
@pytest.mark.parametrize(
    ("opener", "field", "submit"),
    [
        ("#edit-button", "#edit-content", "#save-entry-button"),
        ("#user-comment-button", "#user-comment-input", "#save-user-comment-button"),
        ("#adopt-button", "#decision-note", "#confirm-adopt-button"),
    ],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_detail_field_comes_back_and_can_be_discarded(
    browser_harness: _BrowserHarness, opener: str, field: str, submit: str
) -> None:
    page = browser_harness.page
    prompts = _prompts(page)
    for name in ("target.md", "other.md"):
        _entry_path(browser_harness.root, name).write_text(_AWI, encoding="utf-8")
    detail = await _open_target(browser_harness)
    control = detail.locator(field)

    async def start() -> None:
        await detail.locator("#detail-more").evaluate("node => node.open = true")
        await detail.locator(opener).click()

    await start()
    saved = await control.input_value()
    await control.fill(saved + "書きかけ")
    await detail.locator("#detail-close-button").click()
    await _expect(detail).to_be_hidden()
    # pyfltr: allow-comment ほかのWIの同じ欄には出さない。
    await _open_target(browser_harness, "other.md")
    await start()
    await _expect(control).to_have_value(saved)
    await _open_target(browser_harness)
    await start()
    await _expect(control).to_have_value(saved + "書きかけ")
    await _expect(_notice(detail)).to_contain_text(_RESTORED)
    await _notice(detail).get_by_role("button", name="書きかけを捨てる").click()
    await _expect(control).to_have_value(saved)
    await _expect(control).to_be_focused()
    # pyfltr: allow-comment 押し間違えても、書き始めるまでは元に戻せる。
    await _notice(detail).get_by_role("button", name="元に戻す").click()
    await _expect(control).to_have_value(saved + "書きかけ")
    await _notice(detail).get_by_role("button", name="書きかけを捨てる").click()
    await _expect(_notice(detail)).to_contain_text("書きかけを捨てました。")
    await control.press("End")
    await control.press_sequentially("a")
    await _expect(_notice(detail)).to_have_count(0)
    await control.fill(saved)
    await page.reload()
    await _expect(detail.locator("#detail-filename")).to_have_text("target.md")
    await start()
    await _expect(control).to_have_value(saved)

    await control.fill(saved + "送る内容")
    await detail.locator(submit).click()
    await _expect(detail).to_be_hidden()
    keys = await page.evaluate("Object.keys(localStorage).filter(key => key.includes(':draft:'))")
    assert keys == []
    assert not prompts


@pytest.mark.asyncio(loop_scope="session")
async def test_reply_draft_reports_new_posts_and_keeps_a_lost_edit(browser_harness: _BrowserHarness) -> None:
    """書いた後に届いた投稿を伝え、直せなくなった投稿の書きかけは、新しい投稿として先に出す。  pyfltr: allow-comment"""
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
    await _expect(answer).to_have_value("続けて送る文")

    _thread(path, mine, uwi_thread.agent_post("返事です。", kind="reply"))
    detail = await _open_target(browser_harness)
    await _expect(answer).to_have_value("直しかけ")
    await _expect(_notice(detail)).to_contain_text("直していた投稿はもう直せないため、新しい投稿として送れます。")
    await answer.press("Control+Enter")
    await _expect(detail.locator(".uwi-post-user").last).to_contain_text("直しかけ")
    await _expect(answer).to_have_value("続けて送る文")
    await _expect(_notice(detail)).to_contain_text("エージェントの新しい投稿が届いています。")
    await answer.press("Control+Enter")
    await _expect(detail.locator(".uwi-post-user").last).to_contain_text("続けて送る文")
    await _expect(answer).to_have_value("")
    await _expect(_notice(detail)).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_reply_already_posted_does_not_come_back(browser_harness: _BrowserHarness) -> None:
    """応答を受け取る前に画面を離れても、届いていた投稿を書きかけとして出さない。  pyfltr: allow-comment"""
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "target.md")
    _thread(path)
    detail = await _open_target(browser_harness)

    async def lose(route: playwright.async_api.Route) -> None:
        await route.fetch()
        await route.abort()

    await page.route("**/api/entries/answer", lose)
    await detail.locator("#answer-input").fill("これで進めて")
    await detail.locator("#save-answer-button").click()
    await _expect(detail.locator("#detail-alert")).to_be_visible()
    await page.goto(browser_harness.base_url + "/usage")
    detail = await _open_target(browser_harness)
    await _expect(detail.locator(".uwi-post-user")).to_have_count(1)
    await _expect(detail.locator("#answer-input")).to_have_value("")


async def _fail_at_proxy(route: playwright.async_api.Route) -> None:
    await route.fulfill(status=502, content_type="text/html", body="<!DOCTYPE html><h1>Bad Gateway</h1>")


@pytest.mark.parametrize("lost", ["connection", "proxy"])
@pytest.mark.asyncio(loop_scope="session")
async def test_unanswered_creation_does_not_claim_a_failure(browser_harness: _BrowserHarness, lost: str) -> None:
    """追加の応答だけを失った時に、追加できなかったと言い切らず、確かめ方を示す。  pyfltr: allow-comment"""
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
    await _wait_out_retries(page, alert)
    await _expect(alert).to_contain_text("項目を追加できたか確かめられません。")
    await _expect(alert).to_contain_text("一覧にないことを確かめてから")
    await _expect(alert).not_to_contain_text("できませんでした")
    await _expect(dialog.locator("#create-content")).to_have_value("---\ntarget_repo: example/repo\n---\n\n本文")
    await page.reload()
    await page.get_by_role("button", name="新規追加").click()
    await _expect(_notice(dialog)).to_contain_text("追加できたか確かめられていません。")


async def _wait_out_retries(page: playwright.async_api.Page, alert: playwright.async_api.Locator) -> None:
    """応答の届かない追加の送り直しが終わるまで、時計を進める。  pyfltr: allow-comment"""
    async with asyncio.timeout(20):
        while not await alert.is_visible():
            await page.clock.run_for(5_000)


@pytest.mark.parametrize("recovers", [True, False])
@pytest.mark.asyncio(loop_scope="session")
async def test_creation_on_a_stalled_line_is_resent_or_gives_up(browser_harness: _BrowserHarness, recovers: bool) -> None:
    """途絶えた接続の上で待ち続けず、回線が戻れば1件だけ追加し、戻らなければ入力を残して終える。  pyfltr: allow-comment"""
    page = browser_harness.page
    sent: list[str] = []
    stalled = asyncio.Event()

    async def stall(route: playwright.async_api.Route) -> None:
        if route.request.method != "POST":
            await route.fallback()
            return
        sent.append((route.request.post_data_json or {})["request_id"])
        if recovers and len(sent) == 1:
            # サーバーは追加を終えたが、応答は届かない。  # pyfltr: allow-comment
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
        await _wait_out_retries(page, alert)
        await _expect(alert).to_contain_text("項目を追加できたか確かめられません。")
        await _expect(dialog.locator("#create-retry")).to_be_hidden()
        await _expect(dialog.locator("#create-content")).to_have_value(content)
        assert len(sent) == 4
    assert len(set(sent)) == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_proxy_error_leaves_adoption_unconfirmed(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    _entry_path(browser_harness.root, "target.md").write_text(_AWI, encoding="utf-8")
    detail = await _open_target(browser_harness)
    await page.route("**/api/entries/adopt", _fail_at_proxy)
    await detail.locator("#detail-more").evaluate("node => node.open = true")
    await detail.locator("#adopt-button").click()
    await detail.locator("#confirm-adopt-button").click()
    await _expect(detail.locator("#detail-alert")).to_contain_text("処理できたか確かめられません。")
    await _expect(detail.locator("#detail-alert")).to_contain_text("一覧でいまの状態を確かめてから")


@pytest.mark.asyncio(loop_scope="session")
async def test_attachment_kept_after_adding_does_not_revive_the_draft(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """添付を残し終える前に追加しても、追加済みの文を書きかけとして出さない。  pyfltr: allow-comment"""
    monkeypatch.setenv(
        config_settings.config_env_name("repositories"), json.dumps({"github.com/example/repo": {"edit": "awi"}})
    )
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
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
    await _expect(detail.locator("#answer-attachment-error")).to_have_text(
        "shot.txtは残っていないため、戻せませんでした。もう一度添付してください。"
    )
    await _expect(answer).to_have_value("画像を見て ")
    await _expect(detail.locator("#answer-attachment-list")).to_be_hidden()


@pytest.mark.cpu_limit(2.0, reason="設定の通常の値と秘密の値を、再読み込みと保存の前後で実ブラウザーで確かめる。")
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
    await _expect(field).to_have_value(changed)
    await _expect(_notice(port)).to_contain_text(_RESTORED)
    await _notice(port).get_by_role("button", name="書きかけを捨てる").click()
    await _expect(field).to_have_value(saved)
    await _expect(port.locator(".settings-draft-state")).to_be_hidden()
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


@pytest.mark.cpu_limit(2.0, reason="一時指定の値と期限を、外での変更の前後で実ブラウザーで開き直して確かめる。")
@pytest.mark.parametrize("changed", ["", "value", "until"])
@pytest.mark.asyncio(loop_scope="session")
async def test_temporary_draft_reports_values_changed_elsewhere(screen_harness: _ScreenHarness, changed: str) -> None:
    """一時指定の書きかけを戻した時に、書いた欄の保存値が外で変わっていれば、上書きする前に知らせる。  pyfltr: allow-comment"""
    page = screen_harness.page
    key = "codex_payg_weekly_budget_usd"
    before, after = "2099-01-02T03:04:05+00:00", "2099-02-03T04:05:06+00:00"
    config_usage.update_temporary(key, "5", before)
    await screen_harness.prepare_values()
    row = page.locator('[data-temporary-host=""]')
    until = row.locator("input[type=datetime-local]")
    value = row.locator(".settings-temporary-form input:not([type=datetime-local])").first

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
    await _expect(_notice(row)).to_contain_text(_RESTORED)
    if changed:
        latest = "value: 20" if changed == "value" else "until: 2099-02-03 "
        await _expect(_notice(row)).to_contain_text(f"保存値が変わりました（最新: {latest}")
        await _expect(_notice(row)).to_contain_text("保存すると入力した値で上書きします。")
    else:
        await _expect(_notice(row)).not_to_contain_text("保存値が変わりました")


@pytest.mark.asyncio(loop_scope="session")
async def test_settings_explain_a_proxy_error(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings?group=serve")
    port = page.locator('[data-setting="serve_port"]')
    await _open_setting(port)
    await port.locator("input").first.fill("54003")
    await page.route("**/api/settings*", _fail_at_proxy)
    await port.get_by_role("button", name="保存", exact=True).click()
    await _expect(port.locator(".settings-row-result")).to_contain_text("保存できたか確かめられません。")
    await page.reload()
    await _expect(page.locator("#update-status")).to_contain_text("設定を取得できません。")
    await _expect(page.locator("body")).not_to_contain_text("Unexpected token")
