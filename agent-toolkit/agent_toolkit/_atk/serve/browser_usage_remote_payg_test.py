import asyncio
import datetime
import json
import os
import pathlib
import re

import playwright.async_api
import pytest

from agent_toolkit._atk import config, usage_refresh
from agent_toolkit._atk.serve import settings_routes, usage_exchange, usage_routes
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
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: None)

    def unavailable(_host: str, **_options: bool) -> None:
        raise ValueError("ブラウザー側で取得応答を制御します")

    monkeypatch.setattr(settings_routes, "_remote_snapshot", unavailable)
    release = asyncio.Event()
    release_ready = asyncio.Event()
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
            await release_ready.wait()
            await route.fulfill(status=503, json={"error": "接続できません"})
            return
        spent = 0 if host == ready_host else 2.25
        budgets = {"claude": {"week_start": period, "used_usd": spent, "budget_usd": 40, "remaining_usd": 40 - spent}}
        if not fail_ready:
            budgets["codex"] = {"week_start": period, "used_usd": 3.5, "unlimited": True}
        await route.fulfill(
            json={
                "settings_state": "ready",
                "fetched_at": fetched_at,
                "payg_budget": budgets,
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
        await expect(ready.locator(".metric-columns")).to_be_hidden()
        await expect(delayed.locator(".metric-columns")).to_be_hidden()
        assert contacted == []

        refresh = page.locator("#usage-refresh")
        await refresh.click()
        await expect(page.locator('[data-payg-engine="claude"]')).to_contain_text(re.compile(r"USD\s+12\.00"))
        await expect(ready).to_contain_text(re.compile(r"USD\s+0\.00"))
        await expect(ready).to_contain_text(re.compile(r"USD\s+3\.50"))
        await expect(ready).not_to_contain_text("取得時刻")
        await expect(delayed.get_by_role("status")).to_have_text("取得中")
        await expect(delayed.get_by_text("取得中", exact=True)).to_have_count(1)
        await expect(refresh).to_be_enabled()
        release.set()
        await expect(delayed.get_by_role("status")).to_contain_text("接続できません")
        await expect(delayed.locator(".metric-columns")).to_be_hidden()
        await expect(delayed.get_by_role("heading", name="Claude")).to_be_hidden()
        destination = os.environ.get("ATK_PAYG_SCREENSHOTS")
        if destination:
            await delayed.screenshot(path=pathlib.Path(destination) / f"{width}-failed.png")
        recover = True
        await refresh.click()
        await expect(delayed).to_contain_text(re.compile(r"USD\s+2\.25"))
        await expect(delayed).not_to_contain_text("取得時刻")
        await expect(ready).to_contain_text(re.compile(r"USD\s+0\.00"))
        await expect(page.locator('[data-payg-engine="claude"]')).to_contain_text(re.compile(r"USD\s+12\.00"))
        if destination:
            await ready.scroll_into_view_if_needed()
            await page.screenshot(path=pathlib.Path(destination) / f"{width}-usage.png")
            await ready.screenshot(path=pathlib.Path(destination) / f"{width}-ready.png")
            await delayed.screenshot(path=pathlib.Path(destination) / f"{width}-recovered.png")
        fail_ready = True
        await refresh.click()
        await expect(ready.get_by_role("status")).to_be_empty()
        await expect(ready).not_to_contain_text("前回")
        if destination:
            await ready.screenshot(path=pathlib.Path(destination) / f"{width}-refreshing.png")
        release_ready.set()
        await expect(ready.get_by_role("status")).to_contain_text("取得できません")
        await expect(ready.get_by_role("status")).to_contain_text("再取得を試してください。")
        await expect(ready).not_to_contain_text("前回")
        await expect(ready).to_contain_text(re.compile(r"USD\s+0\.00"))
        await expect(delayed).to_contain_text(re.compile(r"USD\s+2\.25"))
        await expect(delayed.get_by_role("status")).to_have_text(
            f"{delayed_host}の従量課金の額を取得できません（Codex）。再取得を試してください。"
        )
        await expect(delayed).to_contain_text(re.compile(r"USD\s+3\.50"))
    finally:
        release.set()
        release_ready.set()


@pytest.mark.asyncio(loop_scope="session")
async def test_remote_payg_explains_expired_week_while_idle_and_loading(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = "remote-expired"
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: [host])
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {})
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: None)
    page = screen_harness.page
    expect = playwright.async_api.expect
    release = asyncio.Event()
    fetches = 0
    old_budget = {"week_start": "2020-01-06T00:00:00+09:00", "budget_usd": 10, "used_usd": 0}

    async def expired_settings(route: playwright.async_api.Route) -> None:
        nonlocal fetches
        fetches += 1
        if fetches > 1:
            await release.wait()
        await route.fulfill(
            json={
                "settings_state": "ready",
                "fetched_at": "2020-01-07T00:00:00+09:00",
                "payg_budget": {"claude": old_budget, "codex": old_budget},
            }
        )

    await page.route("**/api/settings?host=remote-expired**", expired_settings)
    try:
        await page.goto(screen_harness.base_url + "/usage")
        card = page.get_by_role("article", name=host)
        status = card.get_by_role("status")
        await expect(status).to_have_text("今週の値がありません。")
        assert fetches == 1
        await page.locator("#usage-refresh").click()
        await expect(status).to_have_text("取得中")
        await expect(card.locator(".metric-columns")).to_be_hidden()
        release.set()
        await expect(status).to_have_text("今週の値がありません。")
        assert fetches == 2
    finally:
        release.set()


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_rereads_host_list_after_failure(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    saved_hosts = usage_routes._payg_remote_hosts
    fail = True
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: None if fail else saved_hosts())
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {})
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: None)

    period = payg_budget.week_start_jst().isoformat()

    def snapshot(host: str, **_options: bool):
        if host == "remote-legacy":
            raise settings_routes._ReadOnlyUnsupported
        return {
            "settings": {},
            "payg_budget": {"claude": {"week_start": period, "used_usd": 5, "budget_usd": 20, "remaining_usd": 15}},
        }, None

    monkeypatch.setattr(settings_routes, "_remote_snapshot", snapshot)
    await page.clock.install()
    await page.goto(screen_harness.base_url + "/")
    await page.locator(".app-nav:visible").get_by_role("link", name="利用枠", exact=True).click()
    notice = page.locator("#usage-payg-remote-host-status")
    await expect(notice).to_have_text("登録済み端末を取得できません。再取得を試してください。")
    fail = False
    config.update_settings({"action": "set", "key": "remote_hosts", "value": '["remote-old"]'})
    refresh = page.locator("#usage-refresh")
    await refresh.click()
    old = page.get_by_role("article", name="remote-old")
    await expect(old).to_contain_text(re.compile(r"USD\s+5\.00"))
    await expect(notice).to_be_empty()
    config.update_settings({"action": "set", "key": "remote_hosts", "value": '["remote-mid"]'})
    await refresh.click()
    middle = page.get_by_role("article", name="remote-mid")
    await expect(middle).to_contain_text(re.compile(r"USD\s+5\.00"))
    await expect(old).to_have_count(0)
    config.update_settings({"action": "set", "key": "remote_hosts", "value": '["remote-new", "remote-legacy"]'})
    await page.clock.fast_forward(300_000)
    await expect(page.get_by_role("article", name="remote-new")).to_contain_text(re.compile(r"USD\s+5\.00"))
    await expect(page.get_by_role("article", name="remote-legacy")).to_contain_text("SSH先のatkを更新してください。")
    await expect(middle).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_remote_save_readback_failure_keeps_previous_value(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = "remote-save"
    key = "claude_payg_weekly_budget_usd"
    period = payg_budget.week_start_jst().isoformat()
    saved = False
    config.update_settings({"action": "set", "key": "remote_hosts", "value": json.dumps([host])})
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {})
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: None)

    def snapshot(target: str, **_options: bool):
        assert target == host
        if saved:
            raise ValueError("試験用の読み戻し失敗")
        return {
            "settings": {key: {"saved": "40", "effective": "40"}},
            "payg_budget": {"claude": {"week_start": period, "used_usd": 5, "budget_usd": 40, "remaining_usd": 35}},
        }, None

    def update(target, payload, expected):
        nonlocal saved
        assert target == host and payload["key"] == key and payload["value"] == "60" and expected == "40"
        saved = True

    monkeypatch.setattr(settings_routes, "_remote_snapshot", snapshot)
    monkeypatch.setattr(settings_routes, "_remote_update", update)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/usage")
    card = page.get_by_role("article", name=host)
    await expect(card).to_contain_text(re.compile(r"USD\s+40\.00"))
    await page.get_by_role("button", name="Claudeの週予算を変更", exact=True).click()
    dialog = page.get_by_role("dialog")
    field = dialog.get_by_label(host, exact=True)
    await expect(field).to_have_value("40")
    await field.fill("60")
    await dialog.get_by_role("button", name="保存", exact=True).click()
    await expect(dialog).to_be_hidden()
    assert saved
    await expect(page.locator('[data-payg-engine="claude"]').get_by_role("status")).to_have_text(
        f"Claudeの週予算を保存しました（{host}）。"
    )
    await expect(card.get_by_role("status")).to_contain_text("再取得を試してください。")
    await expect(card).not_to_contain_text("前回")
    await expect(card).to_contain_text(re.compile(r"USD\s+40\.00"))
    await expect(card).not_to_contain_text(re.compile(r"USD\s+60\.00"))
