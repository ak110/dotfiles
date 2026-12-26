import json
import os
import pathlib
import re

import playwright.async_api
import pytest

from agent_toolkit._atk import config, config_settings, usage_refresh
from agent_toolkit._atk.serve.browser_settings_test import _open_setting
from agent_toolkit._common import env_values
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401

pytestmark = [pytest.mark.browser]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(
    1.0, reason="ホストのenvの伏せ字表示・保持・上書き・削除を実サーバーとブラウザーで確かめる（CIのCPU実測0.58秒）。"
)
async def test_host_env_editor_masks_preserves_overwrites_and_deletes(screen_harness: _ScreenHarness, tmp_path, monkeypatch):
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: usage_refresh.RefreshResult([]))
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "shared"))
    config.save_mutable_settings(
        {
            "claude_payg_env": "ANTHROPIC_API_KEY=fixture-private\nANTHROPIC_BASE_URL=https://example.invalid\nAWS_REGION=us-east-1"
        }
    )
    page = screen_harness.page
    responses = []

    async def record(response):
        if "/api/settings" in response.url:
            responses.append(await response.text())

    page.on("response", record)
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_role("button", name="接続・資格情報", exact=True).click()
    row = page.locator('[data-setting="claude_payg_env"]')
    expect = playwright.async_api.expect
    await expect(row.locator(":scope > summary strong")).to_have_text("claude_payg_env")
    await _open_setting(row)
    field = row.get_by_label("browser-test", exact=True)
    await expect(field).to_have_value(
        "ANTHROPIC_API_KEY=[REDACTED]\nANTHROPIC_BASE_URL=https://example.invalid\nAWS_REGION=us-east-1"
    )
    await expect(field).to_have_accessible_description(re.compile("このホストだけで使う"))
    await expect(row.locator('[data-host=""] .settings-row-note')).not_to_contain_text("保存先")
    await expect(row.locator('[data-host]:not([data-host=""]) .settings-row-note')).to_have_count(0)
    redaction = await measure(
        row,
        """item => [...item.querySelectorAll(".settings-row-body p")]
            .filter(node => node.checkVisibility() && node.textContent.includes("[REDACTED]")).length""",
    )
    assert redaction == 1
    if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
        for width in (1280, 390):
            await page.set_viewport_size({"width": width, "height": 900})
            await row.locator(":scope > summary").scroll_into_view_if_needed()
            await page.screenshot(path=pathlib.Path(directory) / f"settings-claude-payg-env-{width}.png")
        await page.set_viewport_size({"width": 1280, "height": 720})
    await field.fill((await field.input_value()).replace("us-east-1", "eu-west-1"))
    await row.get_by_role("button", name="保存", exact=True).click()
    await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    assert env_values.parse(config.resolve_mutable_setting("claude_payg_env"))["ANTHROPIC_API_KEY"] == "fixture-private"
    await page.reload()
    await page.get_by_role("navigation", name="設定の分類").get_by_role("button", name="接続・資格情報", exact=True).click()
    await _open_setting(row)
    await expect(field).to_have_value(
        "ANTHROPIC_API_KEY=[REDACTED]\nANTHROPIC_BASE_URL=https://example.invalid\nAWS_REGION=eu-west-1"
    )
    await field.fill("ANTHROPIC_API_KEY=fixture-replaced\nAWS_REGION=eu-west-1")
    await row.get_by_role("button", name="保存", exact=True).click()
    await expect(field).to_have_value("ANTHROPIC_API_KEY=[REDACTED]\nAWS_REGION=eu-west-1")
    assert env_values.parse(config.resolve_mutable_setting("claude_payg_env"))["ANTHROPIC_API_KEY"] == "fixture-replaced"
    await field.fill("AWS_REGION=eu-west-1")
    await row.get_by_role("button", name="保存", exact=True).click()
    await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    assert env_values.parse(config.resolve_mutable_setting("claude_payg_env")) == {"AWS_REGION": "eu-west-1"}
    assert env_values.parse(config_settings.load_config()["claude_payg_env"]) == {"AWS_REGION": "eu-west-1"}
    assert "fixture-private" not in json.dumps(responses) and "fixture-replaced" not in json.dumps(responses)
