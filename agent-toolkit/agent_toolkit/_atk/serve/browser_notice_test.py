from __future__ import annotations

import asyncio
import pathlib
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen, config_settings
from agent_toolkit._atk.serve import process_loop_remote
from agent_toolkit._atk.serve.browser_process_loop_intervene_test import _steady_status
from agent_toolkit._atk.serve.browser_process_loop_test import _app, _write_orchestrators
from agent_toolkit._atk.serve.browser_settings_test import _open_setting, isolate_observation_refresh  # noqa: F401
from agent_toolkit._atk.serve.process_loop_remote import RunningPlace
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _pause_clock,
    _serve,
    _wait_connected,
    expect_saved,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _AGENT_AWI, _Held, _open, _submit, _write

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect
_URL = "https://tasks.example.com"
_RECEIVED = "未着手のタスク5件をオーケストレーターへ渡した。ターンの区切りなどで受け取ると、取り込みが始まる"

_REACHABLE = """button => {
  button.scrollIntoView({block: 'end'});
  const place = button.closest('[data-notice-area]');
  const notice = document.getElementById('operation-notice');
  place.scrollTop += Math.max(0, button.getBoundingClientRect().bottom - notice.getBoundingClientRect().top + 1);
  const box = button.getBoundingClientRect();
  return button.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
}"""


async def _show(page: playwright.async_api.Page, path: str) -> None:
    link = page.locator(f'nav a[href$="{path}"]:visible').first
    if await link.count():
        await link.click()
    else:
        await page.evaluate("path => document.querySelector(`nav a[href$='${path}']`).click()", path)


async def _hide_tab(page: playwright.async_api.Page, hidden: bool) -> None:
    await page.evaluate(
        """hidden => {
          Object.defineProperty(document, 'hidden', {configurable: true, get: () => hidden});
          document.dispatchEvent(new Event('visibilitychange'));
        }""",
        hidden,
    )


@routed_responses
@pytest.mark.cpu_limit(3.0, reason="結果が届く前後に画面を移り、時計を進めて表示時間を実ブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_received_count_is_read_on_any_screen_and_then_disappears(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    held = _Held("POST", {"json": {"message": _RECEIVED}})
    glatasks = {"url": _URL, "list_name": "AI依頼", "connected": True, "url_matches": True, "auth_url": _URL}
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.route("**/api/glatasks/status", lambda route: route.fulfill(json=glatasks))
        await page.route("**/api/process-loop/glatasks", held)
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-intervene-button").click()
        await page.locator("#process-loop-glatasks-button").click()
        await held.started.wait()
        await _show(page, "/settings")
        await _pause_clock(page)
        held.release.set()
        notice = page.locator("#operation-notice")
        await _expect(notice).to_have_text(f"GLATasks連携: {_RECEIVED}。")
        await _expect(notice).to_be_in_viewport(ratio=1)
        await _show(page, "/process-loop")
        await page.locator("#process-loop-drain-button").click()
        dialog, cancel = page.locator("#process-loop-drain-dialog"), page.locator("#process-loop-drain-cancel")
        await _expect(dialog).to_be_visible()
        before = await measured_box(cancel)
        await page.clock.run_for(60_000)
        assert await measured_box(cancel) == before
        await _expect(dialog.locator(".ui-toast")).to_be_hidden()
        await cancel.click()
        await _expect(notice).to_be_visible()
        await _hide_tab(page, True)
        await page.clock.run_for(60_000)
        await _expect(notice).to_be_visible()
        await _hide_tab(page, False)
        await page.clock.run_for(6_500)
        await _expect(notice).to_be_visible()
        await _show(page, "/process-loop")
        await _expect(notice).to_contain_text("5件")
        await page.clock.run_for(6_000)
        await _expect(notice).to_be_hidden()
        await _expect(page.get_by_text("未着手のタスク")).to_have_count(0)


@routed_responses
@pytest.mark.cpu_limit(3.0, reason="離れた画面で失敗を読み、戻って閉じて保存し直すまでを狭い画面の実ブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_failure_missed_on_another_screen_stays_near_its_button(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": 320, "height": 640})
    await screen_harness.prepare_values()
    held = _Held("POST", {"status": 400, "json": {"error": "合成の拒否。"}})
    sent: list[str] = []
    page.on("request", lambda request: sent.append(request.url) if request.method == "POST" else None)
    await page.route("**/api/settings", held)
    await page.goto(screen_harness.base_url + "/settings?group=serve")
    row = page.locator('[data-setting="serve_port"]')
    await _open_setting(row)
    field, save = row.locator("input").first, row.get_by_role("button", name="保存", exact=True)
    await field.fill("54003")
    await save.click()
    await held.started.wait()
    await _show(page, "/usage")
    held.release.set()
    notice, near = page.locator("#operation-notice"), row.locator("[data-row-result]").first
    # 結果は、保存した値を読み直してから出る。 pyfltr: allow-comment(判断の理由)
    await _expect(notice).to_have_text("serve_port: 合成の拒否。", timeout=20_000)
    await _expect(notice).to_have_attribute("role", "alert")
    await _show(page, "/")
    await _expect(notice).to_contain_text("合成の拒否。")
    await _show(page, "/settings")
    await near.scroll_into_view_if_needed()
    await _expect(near).to_have_text("合成の拒否。")
    await _expect(notice).to_be_hidden()

    before = len([url for url in sent if url.endswith("/api/settings")])
    await field.focus()
    await near.get_by_role("button", name="操作通知を閉じる").press("Enter")
    await _expect(near).to_be_hidden()
    assert await row.evaluate("row => row.contains(document.activeElement)")
    assert len([url for url in sent if url.endswith("/api/settings")]) == before
    await field.fill("54004")
    await save.press("Enter")
    await expect_saved(row)
    assert await measure(save, _REACHABLE)
    assert config_settings.load_config()["serve_port"] == "54004"
    await field.evaluate("input => input.scrollIntoView({block: 'end'})")
    await save.press("Shift+Tab")
    await _expect(field).to_be_focused()
    assert await measure(
        field,
        """input => {
          const box = input.getBoundingClientRect();
          return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2) === input;
        }""",
    )


@routed_responses
@pytest.mark.cpu_limit(3.0, reason="成功と失敗の届く順を入れ替え、狭い画面の実ブラウザーで失敗を読めるか確かめる。")
@pytest.mark.parametrize("success", ["before", "after"])
@pytest.mark.asyncio(loop_scope="session")
async def test_failure_covered_by_another_notice_is_read_in_the_corner(browser_harness: _BrowserHarness, success: str) -> None:
    page = browser_harness.page
    created = asyncio.Event()

    async def create(route: playwright.async_api.Route) -> None:
        await created.wait()
        await route.continue_()

    await page.set_viewport_size({"width": 320, "height": 640})
    await page.goto(browser_harness.base_url + "/")
    await _wait_connected(page)
    await page.locator("#create-button").click()
    await page.locator("#create-content").fill("---\ntarget_repo: github.com/example/repo\n---\n\n合成の本文")
    await page.route("**/api/entries", create)
    async with page.expect_request("**/api/entries"):
        await page.locator("#create-submit-button").click()
    notice = page.locator("#operation-notice")
    link = notice.get_by_role("link")
    if success == "before":
        created.set()
        await _expect(link).to_have_count(1)
    else:
        await page.locator("#create-close-button").click()
    held = _Held("POST", {"status": 400, "json": {"error": "合成の拒否。"}})
    await page.route("**/api/settings", held)
    await _show(page, "/settings")
    await page.get_by_label("分類", exact=True).select_option(label="atk serve")
    row = page.locator('[data-setting="serve_port"]')
    await _open_setting(row)
    await row.locator("input").first.fill("54003")
    save, near = row.get_by_role("button", name="保存", exact=True), row.locator("[data-row-result]").first
    await save.press("Enter")
    try:
        await held.started.wait()
        # 拒否時に保存ボタンから入力へ戻ると通知を避けてスクロールする。応答前に入力へ戻し、拒否が通知の裏に出る位置へ送る。 pyfltr: allow-comment(判断の理由)
        await row.locator("input").first.focus()
        await save.evaluate("save => save.scrollIntoView({block: 'end'})")
    finally:
        held.release.set()
    await _expect(near).to_contain_text("合成の拒否。")
    failure = notice.locator(".ui-toast-item").filter(has_text="serve_port: 合成の拒否。")
    if success == "after":
        await near.evaluate("near => near.scrollIntoView({block: 'end'})")
        await _expect(near).to_be_in_viewport(ratio=1)
        await _expect(notice).to_be_hidden()
        shown = await measured_box(near)
        # 成功は、他の画面の先読みと一覧の読み直しの後に出る。 pyfltr: allow-comment(判断の理由)
        async with page.expect_response(lambda response: "/api/entries?" in response.url):
            created.set()
        await _expect(link).to_have_count(1)
        assert await measured_box(near) == shown
    await _expect(failure).to_be_in_viewport(ratio=1)
    covered = await measured_box(near)
    if success == "before":
        await near.evaluate("near => near.scrollIntoView({block: 'start'})")
        await _expect(failure).to_have_count(0)
        await _expect(link).to_be_visible()
    else:
        # 成功が消えた後は、右下の失敗だけが残って元の欄を隠し続けない。 pyfltr: allow-comment(判断の理由)
        await notice.locator(".ui-toast-result").get_by_role("button", name="操作通知を閉じる").click()
        await _expect(notice).to_be_hidden()
        assert await measured_box(near) == covered
    await _expect(near).to_contain_text("合成の拒否。")


@pytest.mark.asyncio(loop_scope="session")
async def test_partly_saved_setting_names_only_the_saved_field(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    repo = "github.com/example/project"
    config_screen.update_settings({"action": "repo", "operation": "add", "repo": repo, "edit": "awi"})
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings?group=repos")
    row = page.locator(f'[data-repository="{repo}"]')
    await _open_setting(row)
    save, notice = row.get_by_role("button", name="保存", exact=True), page.locator("#operation-notice")
    await row.get_by_label("browser-test path").fill("/nope")
    for name in ("略称", "別名"):
        await row.get_by_label("short_name", exact=True).fill(name)
        await save.click()
        await _expect(notice.locator(".ui-toast-result")).to_have_text(f"{repo}（short_name）を保存しました。")
        await _expect(row.get_by_role("alert")).to_contain_text("/nope")
        assert config_settings.repository_settings(check_paths=False)[repo]["short_name"] == name


@routed_responses
@pytest.mark.cpu_limit(3.0, reason="リンク・複数の失敗・ダイアログの中の通知を実ブラウザーで順に開き閉じする。")
@pytest.mark.asyncio(loop_scope="session")
async def test_link_and_failures_stay_until_each_is_closed(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    for name in ("first.md", "second.md", "third.md"):
        _write(harness, name, _AGENT_AWI)
    await page.clock.install()
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    notice, detail = page.locator("#operation-notice"), page.locator("#detail-dialog")
    closes = notice.get_by_role("button", name="操作通知を閉じる")
    await page.locator("#create-button").click()
    await page.locator("#create-content").fill("---\ntarget_repo: github.com/example/repo\n---\n\n合成の本文")
    await page.locator("#create-submit-button").click()
    await _expect(notice.get_by_role("link")).to_have_count(1)
    await page.clock.run_for(60_000)
    created = notice.locator(".ui-toast-result").filter(has_text="を追加しました。")
    await _expect(created).to_be_visible()

    refused = {"status": 409, "json": {"error": "保存先の失敗"}}
    for name in ("first.md", "second.md"):
        held = _Held("POST", refused)
        await page.route("**/api/entries/hold", held)
        await _open(page, name)
        await _submit(page, "hold")
        await held.started.wait()
        await detail.locator("#detail-close-button").click()
        held.release.set()
        await _expect(notice).to_contain_text(name)
        await page.unroute("**/api/entries/hold", held)
    await _expect(notice).to_contain_text("失敗が2件あります。")
    await _open(page, "third.md")
    await _submit(page, "hold")
    await _expect(notice).to_contain_text("third.mdを保留しました。")
    await page.clock.run_for(60_000)
    await _expect(notice).not_to_contain_text("third.md")
    await _expect(created).to_be_visible()
    await _expect(closes).to_have_count(3)

    await page.locator("#refresh-button").focus()
    await closes.nth(1).press("Enter")
    await _expect(notice).not_to_contain_text("second.md")
    await _expect(notice).to_contain_text("first.md")
    await _expect(closes.nth(1)).to_be_focused()
    await page.keyboard.press("Enter")
    await _expect(closes).to_have_count(1)
    await page.keyboard.press("Enter")
    await _expect(notice).to_be_hidden()
    await _expect(page.locator("#refresh-button")).to_be_focused()


@routed_responses
@pytest.mark.cpu_limit(3.0, reason="送信中に停止の場所を替え、前の場所の失敗の出る位置を実ブラウザーで確かめる。")
@pytest.mark.parametrize("arrives", ["switching", "switched"])
@pytest.mark.asyncio(loop_scope="session")
async def test_failure_of_the_previous_place_is_not_shown_as_the_current_one(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, arrives: str
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    opened = asyncio.Event()
    drain = {"at": 1_796_562_000, "workers": None, "waiting": []}

    async def running_places(*_args: object) -> tuple[RunningPlace, ...]:
        return RunningPlace("far", "eco@far"), RunningPlace("near", "eco@near")

    async def read(_context: object, host: str, op: str, _args: object) -> dict[str, typing.Any]:
        if host == "near":
            await opened.wait()
        if op == process_loop_remote.STATUS:
            status = {"at": 1_796_562_000, "windows": [{}], "actions": {"スーパーバイザーの停止": False}, "drain": drain}
            return {"status": status}
        return {"events": [], "before": None, "reports": [], "policies": [], "lane_reason_state": "none"}

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    held = _Held("POST", {"status": 409, "json": {"error": "別の保存中"}})
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.route("**/api/process-loop/drain", held)
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-intervene-button").click()
        button, result = page.locator("#process-loop-drain-button"), page.locator("#process-loop-drain-result")
        await _expect(button).to_have_text("受け付けを再開")
        await button.click()
        await held.started.wait()
        await page.locator("#process-loop-place").select_option("near")
        if arrives == "switching":
            await _expect(page.locator("#process-loop-switching")).to_contain_text("near")
        else:
            opened.set()
            await _expect(page.locator("#process-loop-drain-place")).to_have_text("near")
        held.release.set()
        await _expect(page.locator("#operation-notice")).to_contain_text("farの受け付けを再開できませんでした: 別の保存中")
        opened.set()
        await _expect(page.locator("#process-loop-drain-place")).to_have_text("near")
        await _expect(page.locator("#operation-notice")).to_contain_text("farの受け付けを再開できませんでした")
        await _expect(result).to_be_hidden()
        await _expect(button).not_to_have_attribute("aria-busy", "true")
