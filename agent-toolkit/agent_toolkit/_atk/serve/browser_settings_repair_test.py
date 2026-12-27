import json

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen, config_settings
from agent_toolkit._atk.serve.browser_settings_test import _FakeRemotes, _screenshot, isolate_observation_refresh  # noqa: F401
from agent_toolkit._common import usage_settings
from agent_toolkit._testing.serve_browser_harness_support import _screen_harness_fixture, _ScreenHarness  # noqa: F401
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401

pytestmark = [pytest.mark.browser, pytest.mark.asyncio(loop_scope="session")]


async def test_repair_settings(screen_harness: _ScreenHarness):
    budget = "claude_payg_weekly_budget_usd"
    config_settings.save_config({budget: "1,000", "codex_payg_account": "team", "account_settings": "{"})
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings?group=usage")
    await expect(page.locator("#settings-loading")).to_be_hidden()
    await _screenshot(page, "opening")
    for key, old, new in (
        (budget, "1,000", "100"),
        ("account_settings", "{", '{"codex-payg:team":{"codex_payg_weekly_budget_usd":"12"}}'),
    ):
        row = page.locator(f'[data-setting="{key}"]')
        await row.locator("summary").press("Enter")
        field = row.get_by_label("browser-test", exact=True)
        await expect(field).to_have_value(old)
        await expect(row.locator(".settings-row-note")).to_contain_text(key)
        await field.focus()
        await _screenshot(page, key)
        await field.fill(new)
        await row.get_by_role("button", name="保存").press("Enter")
        await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    assert config_settings.load_config()[budget] == "100"
    assert config_settings.account_row("codex-payg:team") == {"codex_payg_weekly_budget_usd": "12"}


async def test_repair_deadline(screen_harness: _ScreenHarness):
    usage_settings.settings_path().parent.mkdir(parents=True, exist_ok=True)
    usage_settings.settings_path().write_text(
        json.dumps(
            {
                "values": {"gemini_payg_weekly_budget_usd": "5"},
                "until": "bad",
                "reserve_account": "test",
                "claude_weekly_reserve_until": "invalid",
            }
        ),
        encoding="utf-8",
    )
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    row = page.locator('[data-temporary-host=""]')
    await row.locator("summary").press("Enter")
    await expect(row).to_contain_text("bad")
    await _screenshot(page, "deadline")
    await page.set_viewport_size({"width": 320, "height": 640})
    await page.emulate_media(color_scheme="dark")
    await expect(row).to_contain_text("bad")
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    await _screenshot(page, "deadline-small")
    await row.get_by_role("button", name="claude_weekly_reserveを解除").press("Enter")
    await expect(row).not_to_contain_text("invalid")
    await row.get_by_label("until", exact=True).fill("2099-01-01T12:00")
    await row.get_by_role("button", name="一時指定を保存").press("Enter")
    await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    assert usage_settings.temporary_settings() == {"gemini_payg_weekly_budget_usd": "5"}
    assert usage_settings.deadline(usage_settings.read_settings()["until"]) > usage_settings.deadline("2098-12-30T00:00:00Z")


async def test_remote_repair_uses_the_peer_value(screen_harness: _ScreenHarness, tmp_path, monkeypatch):
    key = "codex_payg_weekly_budget_usd"
    config_settings.save_config({key: "1,000", "account_settings": "{"})
    peer = _FakeRemotes(config_screen.settings_snapshot(tmp_path), {"peer": {}})
    peer.install(monkeypatch)
    config_settings.save_config({key: "40", "remote_hosts": '["peer"]'})
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings?group=usage")
    row = page.locator(f'[data-setting="{key}"]')
    await row.locator("summary").press("Enter")
    await expect(row.get_by_label("browser-test", exact=True)).to_have_value("40")
    await expect(row.get_by_label("peer", exact=True)).to_have_value("1,000")
    await expect(row.locator('[data-host="peer"] .settings-row-note')).to_contain_text(key)
    await row.get_by_label("peer", exact=True).fill("80")
    await row.get_by_role("button", name="保存").press("Enter")
    await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    assert peer.values["peer"][key] == "80"
    assert config_settings.load_config()[key] == "40"
    table = page.locator('[data-setting="account_settings"]')
    await table.locator("summary").press("Enter")
    await expect(table.get_by_label("peer", exact=True)).to_have_value("{")
    await expect(table.get_by_label("browser-test", exact=True)).to_have_count(0)
