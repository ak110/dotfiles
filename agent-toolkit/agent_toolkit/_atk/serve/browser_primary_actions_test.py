"""画面ごとの主な操作が、PCとスマートフォンの幅で、実際に見えて押せることを確かめる。

ほかの試験の`click`と`to_be_visible`は、透明になったボタンも見えて押せるとみなすため、ここで1つの検査を各画面へ当てる。
画面か主な操作を足した時は、ここへ足す。 pyfltr: allow-comment(判断の理由)
"""

import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop_state import drain
from agent_toolkit._atk.serve.browser_auth_test import _open_settings, _register, _require_login, _screen
from agent_toolkit._atk.serve.browser_process_loop_intervene_test import _steady_status
from agent_toolkit._atk.serve.browser_process_loop_test import _app, _write_orchestrators
from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
    _write_session_records,
)
from agent_toolkit._testing.serve_browser_pressable import PHONE, assert_shown_and_pressable
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _browser_fixture,
    _BrowserHarness,
    _serve,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [pytest.mark.browser]


@pytest.mark.asyncio(loop_scope="session")
async def test_the_check_reports_each_way_an_action_becomes_unusable(browser: playwright.async_api.Browser) -> None:
    page = await browser.new_page(viewport={"width": 390, "height": 400})
    action = page.locator("#target")

    async def show(style: str = "", *, around: str = "", after: str = "") -> None:
        await page.set_content(
            f'<main style="overflow: hidden auto; height: 300px; {around}"><p style="height: 600px">説明</p>'
            f'<button id="target" style="{style}">保存</button>{after}</main>'
        )

    for style, around in (("", ""), ("opacity: 0.55", ""), ("", "padding: 40px")):
        await show(style, around=around)
        await assert_shown_and_pressable(action, "保存")
    cover = '<div id="cover" style="position: fixed; inset: 0; background: white"></div>'
    for style, around, after, problem in (
        ("opacity: 0", "", "", "透明"),
        ("", "opacity: 0", "", "透明"),
        ("display: none", "", "", "消えている"),
        ("visibility: hidden", "", "", "消えている"),
        ("", "", cover, "隠れている（cover）"),
        ("position: relative; left: -200vw", "", "", "画面の外"),
        ("position: relative; left: 200vw", "", "", "画面の外"),
        ("", "overflow: hidden", "", "画面の外"),
    ):
        await show(style, around=around, after=after)
        with pytest.raises(AssertionError, match=problem):
            await assert_shown_and_pressable(action, "保存", timeout=0.2)
    await page.close()


def _write_uwi(harness: _BrowserHarness, filename: str, question_type: str, body: str) -> None:
    head = f"---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nsource: agent\nquestion_type: {question_type}\n---"
    _entry_path(harness.root, filename).write_text(f"{head}\n\n{body}", encoding="utf-8")


@pytest.mark.cpu_limit(4.0, reason="各画面を開き、主な操作が出る状態まで進めて2つの幅で確かめる")
@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_actions(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    _write_uwi(harness, "report.md", "report", uwi_thread.new_report_thread("# 報告: 一覧の並びを変えた").render())
    page = harness.page
    detail = page.locator("#detail-dialog")
    await page.goto(harness.base_url + "/")
    await assert_shown_and_pressable(page.locator('.entry-select[data-key="awi.md"]'), "WIを開く")
    create = page.locator("#create-button")
    await assert_shown_and_pressable(create, "新規追加")
    await create.click()
    await page.locator("#create-content").fill("追加する本文")
    await assert_shown_and_pressable(page.locator("#create-submit-button"), "追加")

    await page.goto(harness.base_url + "/?filename=question.md")
    await detail.locator("#answer-input").fill("回答")
    await assert_shown_and_pressable(detail.locator("#save-answer-button"), "送信")

    await page.goto(harness.base_url + "/?filename=report.md")
    await assert_shown_and_pressable(detail.locator("#confirm-report-button"), "確認した")

    await page.goto(harness.base_url + "/?filename=awi.md")
    edit = detail.locator("#edit-button")
    await assert_shown_and_pressable(edit, "編集")
    await edit.click()
    await assert_shown_and_pressable(detail.locator("#save-entry-button"), "保存")

    await page.goto(harness.base_url + "/?filename=awi.md")
    more = detail.locator("#detail-more")
    await edit.wait_for(state="visible")
    if await more.get_attribute("open") is None:
        await more.locator("summary").click()
    await detail.locator("#user-comment-button").click()
    await detail.get_by_role("textbox", name="ユーザーコメント").fill("コメント")
    await assert_shown_and_pressable(detail.locator("#save-user-comment-button"), "コメントを保存")

    await page.goto(harness.base_url + "/?filename=awi.md")
    await edit.wait_for(state="visible")
    if await more.get_attribute("open") is None:
        await more.locator("summary").click()
    await detail.locator("#delete-button").click()
    await assert_shown_and_pressable(page.locator("#delete-submit-button"), "削除する")


@pytest.mark.cpu_limit(3.5, reason="各画面を開き、主な操作が出る状態まで進めて2つの幅で確かめる")
@pytest.mark.asyncio(loop_scope="session")
async def test_record_usage_and_settings_actions(screen_harness: _ScreenHarness) -> None:
    await screen_harness.prepare_values()
    page = screen_harness.page
    # 広い幅で開くと先頭の記録も開き、狭めた時に一覧が隠れるため、一覧の操作は狭い幅で開いてから見る。
    # pyfltr: allow-comment(判断の理由)
    await page.set_viewport_size(PHONE)
    await page.goto(screen_harness.base_url + "/plans")
    await assert_shown_and_pressable(page.locator("#files .file").first, "レビューの記録を開く")

    await page.set_viewport_size(PHONE)
    await page.goto(screen_harness.base_url + "/sessions")
    await assert_shown_and_pressable(page.locator("#sessions .session-item").first, "セッションを開く")

    await page.goto(screen_harness.base_url + "/usage")
    await assert_shown_and_pressable(page.locator("#usage-refresh"), "再取得")

    await page.goto(screen_harness.base_url + "/settings")
    await page.locator("#settings-search").fill("serve_port")
    port = page.locator('[data-setting="serve_port"]')
    await port.locator(":scope > summary").click()
    await port.get_by_label("browser-test", exact=True).fill("54001")
    await assert_shown_and_pressable(port.get_by_role("button", name="保存"), "保存")
    assert "serve_port" not in config_settings.load_config()


@pytest.mark.asyncio(loop_scope="session")
async def test_process_loop_actions(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    monkeypatch.setattr(drain, "published_here", list)
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        opener = page.locator("#process-loop-intervene-button")
        await assert_shown_and_pressable(opener, "介入・停止")
        await opener.click()
        await assert_shown_and_pressable(page.locator("#process-loop-tell-submit"), "伝言を送る")
        stop = page.locator("#process-loop-drain-button")
        await assert_shown_and_pressable(stop, "受け付けを止めて、終わったら停止")
        await stop.click()
        await assert_shown_and_pressable(page.locator("#process-loop-drain-submit"), "停止の確定")


@pytest.mark.asyncio(loop_scope="session")
async def test_agent_actions(browser: playwright.async_api.Browser, tmp_path: pathlib.Path) -> None:
    session_id = "11111111-2222-3333-4444-555555555555"
    _write_session_records(tmp_path)
    plans = tmp_path / "plans"
    plans.mkdir()
    listing = [{"id": session_id, "status": "稼働中", "engine": "claude", "children": []}]
    app = _browser_app(tmp_path, plans, agent_listing=lambda _terminated: listing)
    async with _serve(app, browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/agents")
        record = page.locator("#agents-hosts").get_by_role("link", name="claude", exact=True)
        await assert_shown_and_pressable(record, "記録を開く")


@pytest.mark.asyncio(loop_scope="session")
async def test_login_action(browser: playwright.async_api.Browser, tmp_path: pathlib.Path) -> None:
    async with _screen(tmp_path, browser) as (_context, page, port):
        await _register(await _open_settings(page, port), "端末")
        await _require_login(page)
        await page.goto(f"http://localhost:{port}/")
        await assert_shown_and_pressable(page.get_by_role("button", name="パスキーでログイン"), "パスキーでログイン")
