"""同じ働きの操作（戻る・閉じる・コピー・URL・確認・離脱の警告）が、どの画面でも同じ動きをする。  pyfltr: allow-comment"""

import json
import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk.loop import supervisor_lines
from agent_toolkit._atk.serve.browser_process_loop_test import _SESSIONS, _app, _write_orchestrators
from agent_toolkit._common.message_format import auto_message
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
    _write_session_records,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _browser_fixture,
    _BrowserHarness,
    _serve,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [pytest.mark.browser]

_MARK_DOCUMENT = "() => { window.__sameDocument = true; }"


async def _is_same_document(page: playwright.async_api.Page) -> bool:
    return bool(await page.evaluate("window.__sameDocument === true"))


@pytest.mark.cpu_limit(1.5, reason="新規追加の戻る・キャンセル・破棄の確認を実ブラウザーで続けて操作する")
@pytest.mark.asyncio(loop_scope="session")
async def test_back_and_cancel_treat_the_create_dialog_like_escape(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    accept = True
    messages: list[str] = []

    async def answer(dialog: playwright.async_api.Dialog) -> None:
        messages.append(dialog.message)
        await (dialog.accept() if accept else dialog.dismiss())

    page.on("dialog", answer)
    await page.goto(screen_harness.base_url + "/settings")
    navigation = page.locator("nav.app-nav")
    await navigation.get_by_role("link", name="ワークアイテム").click()
    dialog = page.locator("#create-dialog")
    opener = page.get_by_role("button", name="新規追加")
    await opener.click()
    await expect(dialog).to_be_visible()

    # pyfltr: allow-comment 入力がなければ、戻ると閉じて前の画面を操作できる。
    await page.go_back()
    await expect(page.locator("#screen-settings")).to_be_visible()
    await expect(dialog).to_be_hidden()
    await navigation.get_by_role("link", name="ワークアイテム").click()
    await expect(page.locator("#screen-wi")).to_be_visible()

    # pyfltr: allow-comment 書きかけを残すと答えたら、画面もURLも変えない。
    await opener.click()
    await dialog.locator("#create-content").fill("書きかけ")
    accept = False
    url = page.url
    await page.go_back()
    await expect(dialog).to_be_visible()
    await expect(page.locator("#screen-wi")).to_be_visible()
    await expect(page).to_have_url(url)
    await dialog.get_by_role("button", name="キャンセル").click()
    await expect(dialog.locator("#create-content")).to_have_value("書きかけ")
    accept = True
    await dialog.get_by_role("button", name="キャンセル").click()
    await expect(dialog).to_be_hidden()
    assert messages == ["変更した入力を破棄しますか？"] * 3


@pytest.mark.asyncio(loop_scope="session")
async def test_unsaved_input_is_confirmed_before_leaving_the_page(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    types: list[str] = []

    async def stay(dialog: playwright.async_api.Dialog) -> None:
        types.append(dialog.type)
        await dialog.dismiss()

    await page.goto(browser_harness.base_url + "/")
    await page.get_by_role("button", name="新規追加").click()
    content = page.locator("#create-content")
    await content.press_sequentially("書きかけ")
    page.on("dialog", stay)
    await page.close(run_before_unload=True)
    await expect(content).to_have_value("書きかけ")
    assert types == ["beforeunload"]
    await content.fill("")
    assert await page.evaluate("dispatchEvent(new Event('beforeunload', {cancelable: true}))"), "書きかけがなければ確かめない"


@pytest.mark.asyncio(loop_scope="session")
async def test_selected_tab_and_group_survive_reload(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/settings")
    group = page.locator("#settings-group-links").get_by_role("button", name="リポジトリ")
    await group.click()
    await expect(page).to_have_url(screen_harness.base_url + "/settings?group=repos")
    await page.reload()
    await expect(group).to_have_attribute("aria-current", "page")
    await expect(page.locator("#settings-group-repos")).to_be_visible()

    await page.goto(screen_harness.base_url + "/process-loop")
    log = page.locator("#process-loop-log-button")
    await log.click()
    await expect(page).to_have_url(screen_harness.base_url + "/process-loop?tab=log")
    await page.reload()
    await expect(log).to_have_attribute("aria-selected", "true")


@pytest.mark.asyncio(loop_scope="session")
async def test_agent_name_opens_the_session_without_reloading(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path
) -> None:
    session_id = "11111111-2222-3333-4444-555555555555"
    _write_session_records(tmp_path)
    plans = tmp_path / "plans"
    plans.mkdir()
    listing = [{"id": session_id, "status": "稼働中", "engine": "claude", "children": []}]
    async with _serve(_browser_app(tmp_path, plans, agent_listing=lambda _terminated: listing), browser) as (_, page, port):
        expect = playwright.async_api.expect
        await page.goto(f"http://127.0.0.1:{port}/agents")
        await page.evaluate(_MARK_DOCUMENT)
        await page.locator("#agents-hosts").get_by_role("link", name="claude", exact=True).click()
        await expect(page.locator("#screen-sessions").get_by_text("Claudeの発話", exact=True).first).to_be_visible()
        assert await _is_same_document(page)
        # pyfltr: allow-comment 一覧の項目はリンクなので、新しいタブでも同じ会話を開ける。
        item = page.locator('#sessions .session-item[aria-current="true"]')
        async with page.context.expect_page() as opened:
            await item.click(modifiers=["ControlOrMeta"])
        other = await opened.value
        await expect(other.locator("#screen-sessions").get_by_text("Claudeの発話", exact=True).first).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_group_heading_text_is_vertically_centered(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    _entry_path(browser_harness.root, "low.md").write_text(
        "---\ntype: awi\nstate: inbox\npriority: low\ntarget_repo: github.com/example/repo\n---\n\n# 後回し\n", encoding="utf-8"
    )
    await page.goto(browser_harness.base_url + "/")
    heading = page.get_by_text("priority: low（このページ 1件）")
    await playwright.async_api.expect(heading).to_be_visible()
    gaps = await heading.evaluate(
        """element => {
          const range = document.createRange();
          range.selectNodeContents(element);
          const text = range.getBoundingClientRect();
          const row = element.closest('.ui-table-row').getBoundingClientRect();
          return [text.top - row.top, row.bottom - text.bottom];
        }"""
    )
    assert abs(gaps[0] - gaps[1]) <= 2, gaps


@pytest.mark.asyncio(loop_scope="session")
async def test_user_instructions_appear_as_user_utterances_in_the_log(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """伝言に埋もれたユーザーの指示を、注記を除いた本文だけの発話で、自動挿入の行の直前に出す。  pyfltr: allow-comment"""
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    record = tmp_path / "claude" / "projects" / "-orchestrator" / f"{_SESSIONS[-1]}.jsonl"
    lines = [
        supervisor_lines.item_line({"id": "msg-1", "text": "先に統合する\n  - lane-01の分\n  - lane-02の分", "said_at": 0.0}),
        supervisor_lines.item_line({"id": "msg-2", "note": "エージェントの依頼"}),
        supervisor_lines.item_line({"id": "msg-3", "text": "今夜は止める", "keep": True, "until": "明日"}),
    ]
    message = auto_message("[スーパーバイザーから 01:05]\n" + "\n".join(lines), source="agents-server", kind="delivery")
    with record.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "user", "message": {"content": message}}, ensure_ascii=False) + "\n")
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        expect = playwright.async_api.expect
        await page.goto(f"http://127.0.0.1:{port}/process-loop?tab=log")
        events = page.locator("#process-loop-transcript > .event")
        injected = events.filter(has_text="エージェントの依頼")
        await expect(injected).to_have_count(1)
        kinds = await events.evaluate_all("nodes => nodes.slice(-3).map(node => node.className)")
        assert ["kind-user" in kinds[0], "kind-user" in kinds[1], "kind-injected" in kinds[2]] == [True] * 3, kinds
        first, second = events.nth(-3), events.nth(-2)
        await expect(first).to_contain_text("先に統合する")
        await expect(first).to_contain_text("lane-02の分")
        await expect(second).to_contain_text("今夜は止める")
        upper, lower = await first.bounding_box(), await second.bounding_box()
        assert upper is not None and lower is not None and lower["y"] - (upper["y"] + upper["height"]) >= 8
        for shown in (first, second):
            await expect(shown).not_to_contain_text("受領時の操作")
            await expect(shown).not_to_contain_text("続けて守る指示")
