import playwright.async_api
import pytest

from agent_toolkit._atk.serve import assets
from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _at_viewport, _browser_fixture  # noqa: F401
from agent_toolkit._testing.serve_layout_guard import ICON_BUTTONS_SCRIPT
from agent_toolkit._testing.wi_entry_files import entry_path

pytestmark = [pytest.mark.browser]


@pytest.mark.asyncio(loop_scope="session")
async def test_the_check_reports_icon_buttons_outside_the_shared_part(browser: playwright.async_api.Browser) -> None:
    page = await browser.new_page()
    icon = '<svg class="app-icon"></svg>'
    await page.set_content(f"""<style>{assets.CSS}</style>
      <button class="button-icon" aria-label="部品">{icon}</button>
      <button aria-label="部品なし">{icon}</button>
      <button aria-label="隠した名前">{icon}<span class="visually-hidden" style="clip-path: inset(50%)">名前</span></button>
      <button>{icon}<span>名前つき</span></button>
      <a href="/" aria-label="リンク">{icon}</a>""")
    found = await page.evaluate(ICON_BUTTONS_SCRIPT)
    assert [line.split(":")[0] for line in found] == ["部品なし", "隠した名前", "リンク"], found
    await page.close()


@pytest.mark.cpu_limit(5.0, reason="アイコンだけのボタンがある全画面を、マウスとスマホの端末で開いて測る")
@pytest.mark.parametrize("phone", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_icon_buttons_have_one_size_on_every_screen(
    screen_harness: _ScreenHarness, browser: playwright.async_api.Browser, phone: bool
) -> None:
    await screen_harness.prepare_values()
    entries = screen_harness.root.parent
    head = "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nsource: agent\nquestion_type: report\ndepends_on: [adopted.md]\n---"
    report = uwi_thread.new_report_thread("# 報告: 一覧の並びを変えた").render()
    entry_path(entries, "report.md").write_text(f"{head}\n\n{report}", encoding="utf-8")
    base = screen_harness.base_url
    context = await browser.new_context(has_touch=True, is_mobile=True) if phone else None
    expect = playwright.async_api.expect
    page = await context.new_page() if context is not None else screen_harness.page

    async def assert_sizes(place: str, *names: str) -> None:
        for name in names:
            await expect(page.get_by_label(name, exact=True).filter(visible=True).first).to_be_visible()
        found = await page.evaluate(ICON_BUTTONS_SCRIPT)
        assert not found, f"{place}（{'スマホ' if phone else 'マウス'}）: {found}"

    try:
        await page.set_viewport_size({"width": 1280, "height": 800})
        await page.goto(base + "/")
        for width, height in ((1280, 800), (320, 640)):
            async with _at_viewport(page, width, height):
                await assert_sizes("WIの一覧", "awi.mdのファイル名をコピー")
                await page.locator("#create-button").click()
                await assert_sizes("新規追加", "閉じる")
                await page.locator("#create-dialog").get_by_role("button", name="閉じる", exact=True).click()

        await page.set_viewport_size({"width": 1280, "height": 800})
        await page.goto(base + "/?filename=report.md")
        for width, height in ((1280, 800), (320, 640)):
            async with _at_viewport(page, width, height):
                await assert_sizes("WIの詳細", "ファイル名をコピー", "先頭へ", "末尾へ", "閉じる", "ファイルを選ぶ")
                await page.locator("#detail-metadata").get_by_role("link", name="adopted.md").click()
                ref_close = page.locator(".wi-reference-dialog").get_by_role("button", name="閉じる")
                await expect(ref_close).to_be_visible()
                await assert_sizes("参照先のWI")
                await ref_close.click()

        for width, height in ((1280, 800), (320, 640)):
            async with _at_viewport(page, width, height):
                await page.goto(base + "/plans")
                if width == 320:
                    await page.locator("#files .file").first.click()
                await assert_sizes("レビューの記録", "本文をコピー", "先頭へ")

        await page.set_viewport_size({"width": 1280, "height": 800})
        await page.goto(base + "/sessions")
        for width, height in ((1280, 800), (320, 640)):
            async with _at_viewport(page, width, height):
                if width == 320:
                    await page.goto(base + "/sessions")
                await assert_sizes("セッションの一覧", *(["子セッションを展開する: aki/proj"] if width == 320 else []))
                await page.locator("#sessions .session-item").filter(has_text="proj").first.click()
                await assert_sizes("セッション", "前のユーザー発話", "先頭へ", *([] if phone else ["この発話を開く"]))
                await page.get_by_role("searchbox", name="記録内検索").fill("Claude")
                await assert_sizes("記録内検索", "前の一致", "次の一致")

        await page.set_viewport_size({"width": 1280, "height": 800})
        await page.goto(base + "/settings")
        for width, height in ((1280, 800), (320, 640)):
            async with _at_viewport(page, width, height):
                await expect(page.locator(".settings-guide").filter(visible=True)).to_have_count(1)
                await assert_sizes("設定")
    finally:
        if context is not None:
            await context.close()
