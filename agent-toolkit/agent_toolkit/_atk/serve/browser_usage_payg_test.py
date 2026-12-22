import asyncio
import datetime
import json
import re
import time
from collections.abc import Callable
from typing import Any

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen, usage_refresh
from agent_toolkit._atk.serve import settings_routes, usage_exchange, usage_routes
from agent_toolkit._common import payg_budget, session_registry, usage_settings
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401

pytestmark = [pytest.mark.browser]


@pytest.mark.parametrize("has_rate", [True, False])
@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_budget_display_and_local_save(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, has_rate: bool
) -> None:
    claude = "claude_payg_weekly_budget_usd"
    config_screen.update_settings({"action": "set", "key": "gemini_payg_api_key", "value": "dummy-browser"})
    codex = "codex_payg_weekly_budget_usd"
    config_screen.update_settings({"action": "set", "key": claude, "value": "20"})
    config_screen.update_settings({"action": "set", "key": codex, "value": "unlimited"})
    monkeypatch.setattr(
        payg_budget, "weekly_payg_spend_usd", lambda engine, **_: {"claude": 7.5, "codex": 3.25, "gemini": 1.75}[engine]
    )
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {"refresh_context": usage_settings.context_id()})
    rate = {"jpy_per_usd": 150, "reference_date": "2026-12-02"} if has_rate else None
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: rate)

    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": 1440 if has_rate else 390, "height": 900})
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    section = page.get_by_role("region", name="従量課金", exact=True)
    claude_card = section.get_by_role("region", name="Claude", exact=True)
    codex_card = section.get_by_role("region", name="Codex", exact=True)
    # pyfltr: allow-comment 使用額と予算の2つの値と使用率で示し、残額は示さない。
    await expect(claude_card).to_contain_text(re.compile(r"使用率\s*38%\s*USD\s+8\s*/\s*20"))
    await expect(claude_card.get_by_role("progressbar", name="browser-testの週予算の使用率")).to_have_attribute("value", "37.5")
    await expect(claude_card).not_to_contain_text(re.compile(r"USD\s+12\.50"))
    await expect(section).not_to_contain_text("残額")
    await expect(section).not_to_contain_text("実効予算")
    await expect(codex_card).to_contain_text("無制限")
    gemini_card = section.get_by_role("region", name="Antigravity（Gemini API）", exact=True)
    await expect(gemini_card).to_have_count(0)
    tooltip = claude_card.locator(".metric-reading")
    if has_rate:
        await expect(tooltip).to_have_attribute("data-tooltip", re.compile("1,125"))
    else:
        await expect(tooltip).not_to_have_attribute("data-tooltip", re.compile("約"))
    await expect(section).not_to_contain_text("円換算")
    await expect(section).not_to_contain_text("欧州中央銀行")
    await expect(section.get_by_text("起動元端末の週次計上。", exact=False)).to_have_count(0)
    await expect(section.get_by_text("円換算の参考値は未取得です。", exact=True)).to_have_count(0)
    await expect(section.get_by_role("button", name=re.compile("週予算"))).to_have_count(0)
    assert await section.evaluate("(node) => node.scrollWidth <= node.clientWidth")
    await _settings(page, screen_harness.base_url)
    for key, initial, final in (("gemini_payg_weekly_budget_usd", "0", "10"), (claude, "20", "0")):
        row = page.locator(f'[data-setting="{key}"]')
        await row.locator("summary").click()
        field = row.get_by_label("browser-test", exact=True)
        await expect(field).to_have_value(initial)
        if key == claude:
            await field.fill("-1")
            await row.get_by_role("button", name="保存", exact=True).click()
            await expect(row.get_by_role("alert")).to_contain_text("0以上")
            assert config_screen.saved_setting_value(key) == initial
        await field.fill(final)
        await row.get_by_role("button", name="保存", exact=True).click()
        await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
        assert config_screen.saved_setting_value(key) == final
    assert config_screen.saved_setting_value(codex) == "unlimited"
    await page.goto(screen_harness.base_url + "/usage")
    await expect(claude_card).to_have_count(0)
    await expect(gemini_card).to_contain_text("USD 2 / 10")


async def _settings(page, base_url):
    await page.goto(base_url + "/settings")
    if await page.evaluate('matchMedia("(width <= 48rem)").matches'):
        await page.locator("#settings-group-picker").select_option("usage")
    else:
        await page.get_by_role("navigation", name="設定の分類").get_by_role("button", name="利用枠", exact=True).click()


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_editor_keeps_effective_overrides_and_remote_scope(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "claude_payg_weekly_budget_usd"
    host = "fixture-remote"
    config_screen.update_settings({"action": "set", "key": key, "value": "20"})
    config_screen.update_settings({"action": "temporary", "key": key, "value": "unlimited"})
    config_screen.update_settings({"action": "set", "key": "remote_hosts", "value": json.dumps([host])})
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {})
    monkeypatch.setattr(settings_routes, "_remote_hosts", lambda: (host,))
    remote_value = "40"

    def snapshot(target, **_):
        assert target == host
        period = payg_budget.week_start_jst().isoformat()
        return {
            "settings": {key: {"saved": remote_value, "effective": remote_value, "source": "保存値"}},
            "payg_budget": {
                "claude": {"week_start": period, "used_usd": 5.5, "budget_usd": int(remote_value), "remaining_usd": 34.5},
                "codex": {"week_start": period, "used_usd": 0 if remote_value == "40" else 8.5, "unlimited": True},
            },
        }, None

    def update(target, payload, expected):
        nonlocal remote_value
        assert target == host
        assert (
            payload["action"] == "set"
            and payload["key"] == key
            and expected == remote_value
            and payload["confirm_saved"] is True
        )
        remote_value = payload["value"]

    monkeypatch.setattr(settings_routes, "_remote_snapshot", snapshot)
    monkeypatch.setattr(settings_routes, "_remote_update", update)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    card = page.locator('[data-payg-engine="claude"]')
    await expect(card).to_contain_text("無制限")
    remote = card.locator(f'.payg-host-row[data-payg-host="{host}"]')
    await expect(remote).to_contain_text(re.compile(r"/\s*40"))
    await _settings(page, screen_harness.base_url)
    row = page.locator(f'[data-setting="{key}"]')
    await row.locator("summary").click()
    local_value = row.get_by_label("browser-test", exact=True)
    peer_value = row.get_by_label(host, exact=True)
    await expect(local_value).to_have_value("20")
    await expect(peer_value).to_have_value("40")
    await local_value.fill("0")
    await peer_value.fill("60")
    await row.get_by_role("button", name="保存", exact=True).click()
    await expect(row.locator(".settings-item-result").last).to_contain_text("保存")
    await page.goto(screen_harness.base_url + "/usage")
    await expect(card).to_contain_text("無制限")
    await expect(remote).to_contain_text(re.compile(r"/\s*60"))
    codex_remote = page.locator(f'[data-payg-engine="codex"] .payg-host-row[data-payg-host="{host}"]')
    await expect(codex_remote).to_contain_text("無制限")
    # pyfltr: allow-comment 保存後にホスト全体を再取得するので、同じ取得で更新された別製品の使用額も反映する。
    await expect(codex_remote).to_contain_text(re.compile(r"USD\s+9"))
    assert remote_value == "60"
    assert config_screen.saved_setting_value(key) == "0"
    await page.locator(".app-nav:visible").get_by_role("link", name="設定", exact=True).click()
    await page.get_by_role("navigation", name="設定の分類").get_by_role("button", name="一時指定", exact=True).click()
    temporary = page.locator('[data-temporary-host=""]')
    await temporary.locator(":scope > summary").click()
    for provider in payg_budget.ENGINES:
        await expect(temporary.locator(f'option[value="{provider}_payg_weekly_budget_usd"]')).to_have_count(1)


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.02)


@pytest.mark.asyncio(loop_scope="session")
async def test_transient_usage_failures_stay_quiet_while_values_are_recent(screen_harness: _ScreenHarness) -> None:
    """2026-12-10、回線の弱い環境で、一時的な取得の失敗のたびに「利用枠を取得できません。」を出した。  pyfltr: allow-comment"""
    page = screen_harness.page
    expect = playwright.async_api.expect
    start = datetime.datetime(2026, 12, 10, tzinfo=datetime.UTC)
    healthy = True
    observed = start.timestamp()

    def usage(engine_failures: list[str]) -> dict[str, object]:
        window = {
            "engine": "codex",
            "window_id": "codex:primary",
            "scope": "all",
            "used_percent": 40,
            "duration_seconds": 604800,
            "observed_at": observed,
            "resets_at": observed + 400_000,
        }
        return {
            "windows": [window],
            "metadata": {},
            "accounts": {"codex": {"key": "shared"}},
            "refresh_failures": engine_failures,
            "last_refresh_at": observed,
            "refresh_due": True,
            "payg_remote_hosts": ["peer"],
            "remote_usage": {},
        }

    remote_calls: list[bool] = []

    async def observation(route: playwright.async_api.Route) -> None:
        remote_calls.append(healthy)
        error = {} if healthy else {"error": "SSH先が時間内に応答しませんでした。"}
        payload = usage([] if healthy else ["Codex: 接続できない"])
        payload["remote_usage"] = {"peer": {"usage": usage([]), **error}}
        await route.fulfill(json=payload)

    await page.clock.install(time=start)
    await page.route("**/api/usage", observation)
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    content = page.locator("#usage-content")
    await expect(content).to_contain_text(re.compile(r"Codex\s*週使用率\s*40%"))

    healthy = False
    await page.clock.run_for(301_000)
    await _until(lambda: False in remote_calls)
    for _ in range(4):
        await page.clock.run_for(3_000)
        await asyncio.sleep(0.05)
    await expect(content).not_to_contain_text("取得できません")
    await expect(page.locator("#update-status")).to_be_hidden()

    for _ in range(7):
        await page.clock.run_for(300_000)
        await asyncio.sleep(0.05)
    for _ in range(4):
        await page.clock.run_for(3_000)
        await asyncio.sleep(0.05)
    await expect(page.locator("#update-status")).to_contain_text("利用枠を取得できません。")
    await expect(content).to_contain_text("peerの利用枠を取得できません。SSH先が時間内に応答しませんでした。")


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_is_prepared_in_the_background_and_keeps_small_values(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    healthy = False
    calls = []

    def budget():
        calls.append(healthy)
        if not healthy:
            return {}
        return {
            "claude": {
                "budget_usd": 0.008,
                "remaining_usd": 0.0068,
                "used_usd": 0.0012,
                "resets_at": "2026-12-06T00:00:00+09:00",
            },
            "codex": {"unlimited": True, "used_usd": 0, "resets_at": "2026-12-06T00:00:00+09:00"},
            "gemini": {"budget_usd": 0, "used_usd": 0, "resets_at": "2026-12-06T00:00:00+09:00"},
        }

    monkeypatch.setattr(usage_routes, "_payg_budgets", budget)
    await page.clock.install(time=datetime.datetime(2026, 12, 4, tzinfo=datetime.UTC))
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/")
    section = page.get_by_role("region", name="従量課金", exact=True)
    message = page.locator("#usage-payg-budget-status")
    await expect(message).to_contain_text("browser-testの従量課金の額を取得できません")
    await page.locator(".app-nav:visible").get_by_role("link", name="利用枠", exact=True).click()
    await page.go_back()
    await page.go_forward()
    assert calls == [False]
    refresh = page.locator("#usage-refresh")
    healthy = True
    await refresh.click()
    await expect(section).to_contain_text(re.compile(r"使用率\s*15%\s*USD\s+1未満\s*/\s*1未満"))
    await expect(section.get_by_text("次回リセット", exact=True)).to_have_count(2)
    await expect(section.locator('[data-payg-engine="gemini"] .payg-host-row')).to_have_count(0)
    healthy = False
    await refresh.click()
    await expect(message).to_contain_text("browser-testの従量課金の額を取得できません")
    await expect(section).not_to_contain_text("前回")
    await expect(section).to_contain_text("USD 1未満")
    assert calls == [False, True, False]
    healthy = True
    await refresh.click()
    await expect(message).to_be_empty()
    assert not any(url.endswith("/api/usage/exchange-rate") for url in screen_harness.requests)


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_uses_passive_snapshot_without_waiting_to_switch(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    config_screen.update_settings({"action": "set", "key": "claude_payg_weekly_budget_usd", "value": "20"})
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_: 7.5)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: {"jpy_per_usd": 150, "reference_date": "2026-12-02"})
    root = screen_harness.base_url
    await screen_harness.prepare_values()
    release = asyncio.Event()

    async def hold_usage(route: playwright.async_api.Route) -> None:
        await release.wait()
        await route.continue_()

    await page.set_viewport_size({"width": width, "height": 900})
    await page.route("**/api/usage", hold_usage)
    try:
        await page.goto(root + "/")
        if width == 390:
            await page.get_by_label("画面を切り替える").locator("visible=true").select_option("usage")
        else:
            await page.locator(".app-nav:visible").get_by_role("link", name="利用枠", exact=True).click()
        section = page.get_by_role("region", name="従量課金", exact=True)
        await expect(section).to_be_visible()
        await expect(section.get_by_role("button", name=re.compile("週予算"))).to_have_count(0)
        release.set()
        await expect(section).to_contain_text(re.compile(r"USD\s+8"))
        await expect(section).not_to_contain_text("の値を表示しています。")
        await expect(section.locator(".metric-reading[data-tooltip]").first).to_have_attribute("data-tooltip", re.compile("約"))
        for path in ("/api/usage/payg-budget", "/api/usage/exchange-rate"):
            assert sum(url.endswith(path) for url in screen_harness.requests) <= 1, "裏の準備の1回だけで、切替では取得しない"
    finally:
        release.set()


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_editor_keeps_focused_input_visible_in_a_short_viewport(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": 360, "height": 225})
    await screen_harness.prepare_values()
    await _settings(page, screen_harness.base_url)
    row = page.locator('[data-setting="claude_payg_weekly_budget_usd"]')
    await row.locator("summary").click()
    value = row.get_by_label("browser-test", exact=True)
    await value.fill("25")
    await expect(value).to_be_focused()
    await expect(value).to_be_in_viewport(ratio=1)


@pytest.mark.parametrize("passive", [True, False])
@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_rate_expires_without_fetching_on_navigation(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, passive: bool
) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    config_screen.update_settings({"action": "set", "key": "claude_payg_weekly_budget_usd", "value": "20"})
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_: 7.5)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    rate = {"jpy_per_usd": 150, "reference_date": "2026-12-02"}
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: rate)
    root = screen_harness.base_url
    await page.clock.install()
    exchange_requests = 0
    release = asyncio.Event()

    issued: list[dict[str, Any]] = []

    async def exchange(_host: str):
        nonlocal exchange_requests
        exchange_requests += 1
        if exchange_requests == 2:
            await release.wait()
        issued.append({"rate": rate, "expires": time.monotonic() + 8})
        return issued[-1]

    screen_harness.observations.register("rate", exchange, 1800)
    await screen_harness.prepare_values()
    await page.goto(root + ("/" if passive else "/usage"))
    if passive:
        await page.locator(".app-nav:visible").get_by_role("link", name="利用枠", exact=True).click()
    section = page.get_by_role("region", name="従量課金", exact=True)
    try:
        await expect(section.locator(".metric-reading[data-tooltip]").first).to_have_attribute("data-tooltip", re.compile("約"))
        before = exchange_requests
        # 画面の時計だけを進めると取得し直しで期限が延びるため、サーバーの期限も過ぎたことにする。  pyfltr: allow-comment
        issued[-1]["expires"] = time.monotonic()
        await page.clock.fast_forward(8_001)
        assert exchange_requests == before
        await page.locator(".app-nav:visible").get_by_role("link", name="ワークアイテム", exact=True).click()
        await page.go_back()
        # 観測の通知が期限の後に届いて画面が取得し直しても、期限の切れた換算を戻さない。  pyfltr: allow-comment
        async with page.expect_response(re.compile("/api/usage$")):
            await page.evaluate("document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'usage'}}))")
        await expect(section.locator(".metric-reading[data-tooltip]")).to_have_count(0)
        assert exchange_requests == before
        refresh = page.locator("#usage-refresh")
        await refresh.click()
        await _until(lambda: exchange_requests == before + 1)
        release.set()
        await expect(section.locator(".metric-reading[data-tooltip]").first).to_have_attribute("data-tooltip", re.compile("約"))
        await expect(refresh).to_be_enabled()
        assert exchange_requests == before + 1
    finally:
        release.set()


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_keeps_the_failed_engines_last_value(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    stage = 0

    def budgets():
        amounts = [(7.5, 3.25), (None, 4.25), (8.5, 4.25)][stage]
        return {
            engine: {"used_usd": amount} if amount is not None else {}
            for engine, amount in zip(("claude", "codex", "gemini"), (*amounts, 0), strict=True)
        }

    monkeypatch.setattr(usage_routes, "_payg_budgets", budgets)
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    claude = page.locator('[data-payg-engine="claude"]')
    codex = page.locator('[data-payg-engine="codex"]')
    status = page.locator("#usage-payg-budget-status")
    refresh = page.locator("#usage-refresh")
    await expect(claude).to_contain_text(re.compile(r"USD\s+8"))
    await expect(codex).to_contain_text(re.compile(r"USD\s+3"))
    stage = 1
    await refresh.click()
    await expect(codex).to_contain_text(re.compile(r"USD\s+4"))
    await expect(claude).to_contain_text(re.compile(r"USD\s+8"))
    await expect(status).to_have_text("browser-testの従量課金の額を取得できません（Claude）。再取得を試してください。")
    stage = 2
    await refresh.click()
    await expect(claude).to_contain_text(re.compile(r"USD\s+9"))
    await expect(status).to_be_empty()


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_zero_sessions_is_measured_and_merged_with_peers(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_registry.publish(
        "subscription-only-session",
        state=session_registry.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd=".",
        claude_connection="subscription",
    )
    config_screen.update_settings({"action": "set", "key": "claude_payg_weekly_budget_usd", "value": "20"})
    config_screen.update_settings({"action": "set", "key": "claude_payg_account", "value": "team"})
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {"refresh_context": usage_settings.context_id()})
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: {"jpy_per_usd": 150, "reference_date": "2026-12-02"})

    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    response = await page.request.get(screen_harness.base_url + "/api/usage/payg-budget")
    assert response.status == 200
    payload = await response.json()
    assert payload["claude"]["used_usd"] == 0.0
    assert payload["claude"]["usage_state"] == "zero"

    week = payg_budget.week_start_jst().isoformat()
    fetched = datetime.datetime.now(datetime.UTC).isoformat()

    async def route_with_peer(route: playwright.async_api.Route) -> None:
        upstream = await route.fetch()
        snapshot = await upstream.json()
        snapshot["payg_remote_hosts"] = ["peer-a"]
        snapshot["remote_budgets"] = {
            "peer-a": {
                "payg_budget": {
                    "claude": {
                        "week_start": week,
                        "used_usd": 13.5,
                        "own_used_usd": 13.5,
                        "budget_usd": 20,
                        "account": "team",
                        "usage_state": "positive",
                    }
                },
                "fetched_at": fetched,
            }
        }
        await route.fulfill(json=snapshot)

    await page.route("**/api/usage", route_with_peer)
    await page.goto(screen_harness.base_url + "/usage")
    shared = page.locator('[data-payg-engine="claude"] .payg-host-row[data-payg-account="team"]')
    await expect(shared.locator("h6")).to_have_text("team（browser-test・peer-a）")
    await expect(shared.locator(".metric-reading")).to_have_text("USD 14 / 20")
    await expect(shared.locator(".metric-percent")).to_have_text("使用率 68%")

    corrupt = session_registry.registry_directory() / "corrupt-entry.json"
    corrupt.write_text("{bad}\n", encoding="utf-8")
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    await screen_harness.prepare_values()
    broken_response = await page.request.get(screen_harness.base_url + "/api/usage/payg-budget")
    broken_payload = await broken_response.json()
    assert broken_payload["claude"]["usage_state"] == "unknown"
