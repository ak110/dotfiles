from __future__ import annotations

import pathlib

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
)
from agent_toolkit._testing.wi_entry_files import entry_path

pytestmark = [pytest.mark.browser]


@pytest.mark.cpu_limit(1.5, reason="実ブラウザーでWI・設定・利用枠の3画面の外部リンク動作を確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_external_links_open_in_new_window_across_screens(tmp_path: pathlib.Path, screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    path = entry_path(tmp_path, "awi.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/repo\n---\n\n"
        "# 外部リンクの確認\n\n"
        "[外部サイト](https://example.org/ext) と [設定画面](/settings)\n",
        encoding="utf-8",
    )

    async def fulfill_external(route: playwright.async_api.Route) -> None:
        await route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<title>External</title>")

    await page.context.route("https://example.org/**", fulfill_external)
    try:
        await page.goto(f"{screen_harness.base_url}/?filename=awi.md")
        external = page.get_by_role("link", name="外部サイト")
        await expect(external).to_be_visible()
        await expect(external).to_have_attribute("target", "_blank")
        await expect(external).to_have_attribute("rel", "noopener noreferrer")

        internal = page.get_by_role("link", name="設定画面")
        await expect(internal).to_be_visible()
        assert await internal.get_attribute("target") is None

        before_url = page.url
        async with page.expect_popup() as popup_info:
            await external.click()
        popup = await popup_info.value
        await popup.wait_for_load_state("domcontentloaded")
        assert popup.url == "https://example.org/ext"
        assert page.url == before_url
        await popup.close()

        await page.locator("#detail-dialog").get_by_role("button", name="閉じる").click()
        async with _at_viewport(page, 1280, 720):
            await page.locator('#screen-wi .app-nav a[href$="/settings"]').click()
            guide = page.locator("#screen-settings .settings-group:not([hidden]) .settings-guide")
            await expect(guide).to_be_visible()
            await expect(guide).to_have_attribute("target", "_blank")
            await expect(guide).to_have_attribute("rel", "noopener noreferrer")

            async with _at_viewport(page, 390, 844):
                compact_guide = page.locator("#settings-group-guide")
                await expect(compact_guide).to_be_visible()
                await expect(compact_guide).to_have_attribute("target", "_blank")
                await expect(compact_guide).to_have_attribute("rel", "noopener noreferrer")

            await page.goto(screen_harness.base_url + "/usage")
            for label in ("Claude公式", "Codex公式"):
                official = page.get_by_role("link", name=label)
                await expect(official).to_be_visible()
                await expect(official).to_have_attribute("target", "_blank")
                await expect(official).to_have_attribute("rel", "noopener noreferrer")
    finally:
        await page.context.unroute("https://example.org/**", fulfill_external)
