"""利用枠画面で、リセット権の在庫によらず`codex_auto_reset`をONにできる。  pyfltr: allow-comment"""

import json
import os
import pathlib
import time

import playwright.async_api
import pytest

from agent_toolkit._atk import config, usage_refresh
from agent_toolkit._atk.serve import usage_routes
from agent_toolkit._common import usage_observation, usage_settings
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401  # pylint: disable=unused-import

pytestmark = [pytest.mark.browser, pytest.mark.asyncio(loop_scope="session")]

_DAY = 86400


def _observe_codex(now: float, stock: int | None) -> None:
    metadata: dict[str, object] = {"account": "codex-shared", "contract": "pro"}
    if stock is not None:
        metadata["reset_available_count"] = stock
    usage_settings.record_metadata("codex", metadata)
    window = usage_observation.QuotaWindow
    usage_observation.observe(
        [window("codex", "codex-shared", "codex:primary", 96, now + 4 * _DAY, now - 600, duration_seconds=7 * _DAY)],
        setting_signature="auto-reset",
        active_seconds=0,
    )


def _serve_local_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        usage_refresh,
        "refresh_for_display",
        lambda **_: {**usage_settings.read_settings(), "refresh_context": usage_settings.context_id()},
    )
    monkeypatch.setattr(usage_refresh, "read_antigravity_usage", lambda: [])
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ())


async def _loaded_codex(page: playwright.async_api.Page, base_url: str) -> playwright.async_api.Locator:
    await page.goto(base_url + "/usage")
    await playwright.async_api.expect(page.locator("#usage-refresh")).to_have_attribute("aria-busy", "false", timeout=15_000)
    return page.locator("#usage-content .metric-section").filter(has_text="Codex（browser-test")


def _row(section: playwright.async_api.Locator, key: str) -> playwright.async_api.Locator:
    return section.locator(f'.account-settings details.settings-row[data-setting="{key}"]')


async def _shot(page: playwright.async_api.Page, name: str) -> None:
    if destination := os.environ.get("ATK_USAGE_SCREENSHOTS"):
        await page.screenshot(path=pathlib.Path(destination) / f"{name}.png")


@pytest.mark.parametrize(("stock", "width"), [(0, 1440), (None, 390)])
async def test_codex_auto_reset_can_be_turned_on_without_reset_stock(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, stock: int | None, width: int
) -> None:
    _observe_codex(time.time(), stock)
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": width, "height": 900})
    codex = await _loaded_codex(page, screen_harness.base_url)
    if stock is not None:
        await expect(codex.locator(".metric-recovery")).to_contain_text("0回")
    row = _row(codex, "codex_auto_reset")
    await expect(row).to_have_count(1)
    guard = _row(codex, "codex_worker_quota_guard")
    await expect(guard.locator("summary")).not_to_contain_text("無効扱い")
    await row.locator("summary").click()
    await row.get_by_label("codex_auto_reset", exact=True).select_option("true")
    await row.get_by_role("button", name="保存").click()
    await expect(row.locator('[id$="-status"]')).to_have_text("保存しました。")
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {
        "codex:codex-shared": {"codex_auto_reset": "true"}
    }

    codex = await _loaded_codex(page, screen_harness.base_url)
    row = _row(codex, "codex_auto_reset")
    await expect(row.locator("summary .settings-current-values")).to_have_text("true")
    await expect(row.locator("summary")).not_to_contain_text("アカウント別の値")
    for key in ("codex_worker_quota_guard", "codex_worker_quota_margin_percent"):
        overridden = _row(codex, key)
        await expect(overridden.locator("summary")).to_contain_text("自動リセットで無効扱い")
        await overridden.locator("summary").click()
        await expect(overridden).to_contain_text("利用上限に届いた時にリセット権を使います")
        await overridden.locator("summary").click()
    await codex.locator(".account-settings").scroll_into_view_if_needed()
    await _shot(page, f"usage-codex-auto-reset-{width}")
    overflow = await codex.locator(".account-settings").evaluate(
        """node => {
          const edge = node.getBoundingClientRect().right;
          return [...node.querySelectorAll("label, input, select, button, span, p")]
            .filter(item => item.getBoundingClientRect().right > edge + 0.5).map(item => item.textContent);
        }"""
    )
    assert overflow == []
