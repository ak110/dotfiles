import json
import os
import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk import config, secret_values, usage_refresh
from agent_toolkit._atk.serve.browser_settings_test import _open_setting
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401

pytestmark = [pytest.mark.browser]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(1.5, reason="2つの欄の拒否・保存・一覧への反映を、実サーバーとブラウザーで続けて確かめる。")
async def test_registered_names_and_values_are_listed_and_hidden(screen_harness: _ScreenHarness, tmp_path, monkeypatch):
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: usage_refresh.RefreshResult([]))
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "shared"))
    monkeypatch.setenv("MYCORP_API_KEY", "fx-corp-31")
    monkeypatch.setenv("MYCORP_ENV", "production")
    page = screen_harness.page
    responses = []

    async def record(response):
        if "/api/settings" in response.url:
            responses.append(await response.text())

    page.on("response", record)
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_role("button", name="接続・資格情報", exact=True).click()
    expect = playwright.async_api.expect
    names = page.locator('[data-setting="protected_env_names"]')
    await _open_setting(names)
    listed = names.locator('[data-protected-host=""] li')
    await expect(listed.filter(has_text="MYCORP_API_KEY")).to_have_text("MYCORP_API_KEY")
    await expect(listed.filter(has_text="MYCORP_ENV")).to_have_count(0)

    field = names.get_by_role("textbox")
    save = names.get_by_role("button", name="保存", exact=True)
    await page.set_viewport_size({"width": 320, "height": 844})
    await field.fill("MYCORP_(")
    await save.click()
    await expect(names).to_contain_text("1行目の環境変数名を直す")
    await expect(names).not_to_contain_text("次の操作")
    await expect(field).to_be_focused()
    await expect(field).to_be_in_viewport()
    await expect(field).to_have_value("MYCORP_(")
    await field.fill("MYCORP_.*\nOTHERCORP_AUTH")
    await save.click()
    await expect(listed.filter(has_text="MYCORP_ENV")).to_have_text("MYCORP_ENV（普通の語やパスのため伏せていない）")
    await expect(listed.filter(has_text="OTHERCORP_AUTH")).to_have_text("OTHERCORP_AUTH（この端末では未設定）")

    values = page.locator('[data-setting="protected_values"]')
    await _open_setting(values)
    field = values.get_by_label("browser-test", exact=True)
    save = values.get_by_role("button", name="保存", exact=True)
    await field.fill("社内キー=short-1")
    await save.click()
    await expect(values).to_contain_text("8文字に満たない")
    await expect(field).to_be_focused()
    await expect(field).to_be_in_viewport()
    await expect(field).to_have_value("社内キー=short-1")
    await field.fill("社内キー=fx+lit.91\n社内の形=/corp_[A-Za-z0-9]{8}/")
    await save.click()
    await expect(values.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(field).to_have_value("社内キー=[REDACTED]\n社内の形=/corp_[A-Za-z0-9]{8}/")
    await expect(listed.filter(has_text="社内キー")).to_have_text("社内キー")
    assert secret_values.redact("fx+lit.91", secret_values.collect()) == secret_values.marker("社内キー")
    assert "fx+lit.91" in config.resolve_mutable_setting("protected_values")
    assert not [value for value in ("fx-corp-31", "fx+lit.91") if value in json.dumps(responses)]
    if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
        for width in (1280, 390):
            await page.set_viewport_size({"width": width, "height": 900})
            for row, name in ((names, "names"), (values, "values")):
                await row.locator(":scope > summary").scroll_into_view_if_needed()
                await page.screenshot(path=pathlib.Path(directory) / f"settings-protected-{name}-{width}.png")
