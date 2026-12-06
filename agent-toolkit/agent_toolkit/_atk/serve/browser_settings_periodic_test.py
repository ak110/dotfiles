import copy
import pathlib
import urllib.parse

import playwright.async_api
import pytest

from agent_toolkit._atk import config
from agent_toolkit._atk.serve.browser_settings_test import _open_setting
from agent_toolkit._atk.serve.browser_support_test import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)

pytestmark = [pytest.mark.browser]


@pytest.mark.asyncio(loop_scope="session")
async def test_periodic_settings_reads_neither_refresh_usage_nor_replace_a_draft(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path
) -> None:
    snapshot = config.settings_snapshot(tmp_path)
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


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("shared", [False, True])
async def test_codex_auto_start_observations_belong_to_each_host(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, shared: bool
) -> None:
    snapshot = config.settings_snapshot(tmp_path)

    async def settings(route: playwright.async_api.Route) -> None:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query)
        host = query.get("host", [""])[0]
        data = copy.deepcopy(snapshot)
        data.update(
            hosts=["previous-host", "explicit-host", "unavailable-host", "legacy-host", "empty-host"],
            settings_state="ready",
            shared_identity="test-identity" if shared else None,
        )
        data["settings"]["codex_fast_mode"].update(effective="auto", saved="auto", shared=shared, shared_sync=shared)
        data["codex_fast_start"] = {
            "": {"at": "2026-12-03T00:01:00+09:00", "source": "今回確認", "speed": "高速"},
            "previous-host": {"at": "2026-12-03T00:02:00+09:00", "source": "直前の成功判定", "speed": "通常"},
            "explicit-host": {"at": "2026-12-03T00:03:00+09:00", "source": "明示指定"},
            "unavailable-host": {"at": "2026-12-03T00:04:00+09:00", "source": "確認不能"},
        }.get(host)
        if host == "legacy-host":
            del data["codex_fast_start"]
        await route.fulfill(json=data)

    page = screen_harness.page
    await page.route("**/api/settings**", settings)
    await page.goto(screen_harness.base_url + "/settings")
    await page.locator("#settings-search").fill("codex_fast_mode")
    block = page.locator('[data-setting="codex_fast_mode"]')
    await _open_setting(block)
    expect = playwright.async_api.expect
    for host, expected in (
        ("", "最後の起動時判定: 高速（今回確認）"),
        ("previous-host", "最後の起動時判定: 通常（直前の成功判定）"),
        ("explicit-host", "最後の起動時判定: 明示指定"),
        ("unavailable-host", "最後の起動時判定: 確認不能"),
        ("legacy-host", ""),
        ("empty-host", ""),
    ):
        if shared and not expected:
            await expect(block.locator(".settings-setting-details")).not_to_contain_text(f"{host}:")
            continue
        if shared:
            await expect(
                block.locator(".settings-setting-details").get_by_text(f"{host or 'browser-test'}: {expected}", exact=True)
            ).to_be_visible()
            continue
        row = block.locator(f'[data-host="{host}"]')
        await expect(row.locator("select")).to_have_value("auto")
        await expect(row.locator(".settings-row-note")).to_have_text(expected)
    await expect(block.locator("select")).to_have_count(1 if shared else 6)
    if shared:
        await expect(block.locator(".settings-row-note").get_by_text("最後の起動時判定", exact=False)).to_have_count(0)
