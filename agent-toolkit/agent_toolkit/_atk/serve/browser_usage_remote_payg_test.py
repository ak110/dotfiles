import asyncio
import datetime
import json
import os
import pathlib
import re

import playwright.async_api
import pytest

from agent_toolkit._atk import config, usage_refresh
from agent_toolkit._atk.serve import settings_routes, usage_exchange
from agent_toolkit._atk.serve.browser_support_test import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._common import payg_budget

pytestmark = [pytest.mark.browser]


@pytest.mark.parametrize("width", [1440, 320])
@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_remote_observation_states(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    ready_host, delayed_host = "remote-ready", "remote-delayed"
    config.update_settings({"action": "set", "key": "remote_hosts", "value": json.dumps([ready_host, delayed_host])})
    config.update_settings({"action": "set", "key": "claude_payg_weekly_budget_usd", "value": "12"})
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {})
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_: 1)
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: None)

    def unavailable(_host: str, **_options: bool) -> None:
        raise ValueError("ブラウザー側で取得応答を制御します")

    monkeypatch.setattr(settings_routes, "_remote_snapshot", unavailable)
    release = asyncio.Event()
    contacted: list[str] = []
    recover = False
    fail_ready = False
    period = payg_budget.week_start_jst().isoformat()
    fetched_at = datetime.datetime.now(datetime.UTC).isoformat()

    async def remote_settings(route: playwright.async_api.Route) -> None:
        if "retry=1" not in route.request.url:
            await route.continue_()
            return
        host = delayed_host if f"host={delayed_host}" in route.request.url else ready_host
        contacted.append(host)
        if host == delayed_host and not recover:
            await release.wait()
            await route.fulfill(status=503, json={"error": "接続できません"})
            return
        if host == ready_host and fail_ready:
            await route.fulfill(status=503, json={"error": "接続できません"})
            return
        spent = 0 if host == ready_host else 2.25
        await route.fulfill(
            json={
                "settings_state": "ready",
                "fetched_at": fetched_at,
                "payg_budget": {
                    "claude": {"week_start": period, "used_usd": spent, "budget_usd": 40, "remaining_usd": 40 - spent},
                    "codex": {"week_start": period, "used_usd": 3.5, "unlimited": True},
                },
            }
        )

    root = screen_harness.base_url
    await page.set_viewport_size({"width": width, "height": 900})
    await page.route("**/api/settings?host=*", remote_settings)
    try:
        await page.goto(root + "/")
        if width == 320:
            await page.get_by_label("画面を切り替える").locator("visible=true").select_option("usage")
        else:
            await page.locator(".app-nav:visible").get_by_role("link", name="利用枠", exact=True).click()
        ready = page.get_by_role("article", name=ready_host)
        delayed = page.get_by_role("article", name=delayed_host)
        await expect(ready).to_contain_text("未取得")
        await expect(delayed).to_contain_text("未取得")
        assert contacted == []

        refresh = page.locator("#usage-refresh")
        await refresh.click()
        await expect(page.locator('[data-payg-engine="claude"]')).to_contain_text(re.compile(r"USD\s+12\.00"))
        await expect(ready).to_contain_text(re.compile(r"USD\s+0\.00"))
        await expect(ready).to_contain_text(re.compile(r"USD\s+3\.50"))
        await expect(ready).to_contain_text("取得時刻")
        await expect(delayed).to_contain_text("取得中")
        await expect(refresh).to_be_enabled()
        release.set()
        await expect(delayed.get_by_role("status")).to_contain_text("取得できません")
        destination = os.environ.get("ATK_PAYG_SCREENSHOTS")
        if destination:
            await delayed.screenshot(path=pathlib.Path(destination) / f"{width}-failed.png")
        recover = True
        await refresh.click()
        await expect(delayed).to_contain_text(re.compile(r"USD\s+2\.25"))
        await expect(delayed).to_contain_text("取得時刻")
        await expect(ready).to_contain_text(re.compile(r"USD\s+0\.00"))
        await expect(page.locator('[data-payg-engine="claude"]')).to_contain_text(re.compile(r"USD\s+12\.00"))
        if destination:
            await ready.scroll_into_view_if_needed()
            await page.screenshot(path=pathlib.Path(destination) / f"{width}-usage.png")
            await ready.screenshot(path=pathlib.Path(destination) / f"{width}-ready.png")
            await delayed.screenshot(path=pathlib.Path(destination) / f"{width}-recovered.png")
        fail_ready = True
        await refresh.click()
        await expect(ready.get_by_role("status")).to_contain_text("取得できません")
        await expect(ready).to_contain_text("前回の取得時刻")
        await expect(ready).to_contain_text(re.compile(r"USD\s+0\.00"))
        await expect(delayed).to_contain_text(re.compile(r"USD\s+2\.25"))
    finally:
        release.set()
