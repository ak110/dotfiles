import copy
import pathlib
import urllib.parse

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen
from agent_toolkit._atk.serve.browser_settings_test import _open_setting
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401  # pylint: disable=unused-import

pytestmark = [pytest.mark.browser]


@pytest.mark.asyncio(loop_scope="session")
async def test_periodic_settings_reads_neither_refresh_usage_nor_replace_a_draft(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path
) -> None:
    snapshot = config_screen.settings_snapshot(tmp_path)
    state = "initial"
    remote_reads: list[str] = []

    async def settings(route: playwright.async_api.Route) -> None:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query)
        host = query.get("host", [""])[0]
        data = copy.deepcopy(snapshot)
        data.update(hosts=["demo-host"], settings_state="ready")
        data["model_candidates"] = {"codex": ["sample-model"]}
        value = "local" if not host else "before" if state == "initial" else "after"
        data["settings"]["serve_host"].update(saved=value, effective=value)
        if host:
            remote_reads.append("usage" if query.get("observe_usage") == ["1"] else "settings")
        if host and state == "unavailable":
            await route.fulfill(status=403, json={"error": "隔離試験の読み取り失敗"})
        else:
            await route.fulfill(json=data)

    page = screen_harness.page
    await page.clock.install()
    await page.route("**/api/settings**", settings)
    await page.goto(screen_harness.base_url + "/settings")
    nav = page.get_by_role("navigation", name="設定の分類")
    await nav.get_by_text("atk serve", exact=True).click()
    editor = page.locator('[data-setting="serve_port"]')
    await _open_setting(editor)
    draft = editor.get_by_label("demo-host")
    await draft.fill("28777")
    search = page.locator("#settings-search")
    expect = playwright.async_api.expect
    await expect(page.locator("[data-engine-order]")).to_have_count(1)
    await expect(page.locator("[data-repository-add]")).to_have_count(1)
    await search.fill("serve_port")
    await expect(page.locator("[data-engine-order]")).to_be_hidden()
    await expect(page.locator("[data-repository-add]")).to_be_hidden()
    await expect(draft).to_have_value("28777")
    for label, selector in (
        ("engine-order", "[data-engine-order]"),
        ("リポジトリを追加", "[data-repository-add]"),
        ("ホストごとに取得したモデル候補", "[data-model-candidates]"),
        ("demo-host", '[data-temporary-host="demo-host"]'),
    ):
        await search.fill(label)
        match = page.locator(selector)
        await expect(match).to_be_visible()
        await expect(page.locator("#settings-no-matches")).to_be_hidden()
        await expect(editor).to_be_hidden()
        await match.locator(":scope > summary").press("Enter")
        await expect(match).to_have_attribute("open", "")
        await match.locator(":scope > summary").press("Enter")
    await search.fill("対象のない設定")
    await expect(page.locator("#settings-no-matches")).to_be_visible()
    await expect(editor).to_be_hidden()
    await search.fill("")
    await expect(editor).to_be_visible()
    await expect(draft).to_have_value("28777")
    host_setting = page.locator('[data-setting="serve_host"]').locator(":scope > summary")
    await expect(host_setting).to_contain_text("demo-host: before")
    reads_before = len(remote_reads)
    state = "changed"
    await page.clock.fast_forward(30_000)
    await expect(host_setting).to_contain_text("demo-host: after")
    await expect(draft).to_have_value("28777")
    assert remote_reads[reads_before:] == ["settings"]

    state = "unavailable"
    await page.clock.fast_forward(30_000)
    await expect(editor.locator('[data-host="demo-host"]')).not_to_contain_text("前回取得")
    await expect(draft).to_have_value("28777")
    await expect(host_setting).to_contain_text("demo-host: after")
