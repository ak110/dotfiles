import asyncio
import datetime
import json
import re
from collections.abc import Callable

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen, usage_refresh
from agent_toolkit._atk.serve import settings_routes, usage_exchange
from agent_toolkit._common import payg_budget, usage_settings
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401  # pylint: disable=unused-import

pytestmark = [pytest.mark.browser]


@pytest.mark.parametrize("has_rate", [True, False])
@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_budget_display_and_local_save(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, has_rate: bool
) -> None:
    claude = "claude_payg_weekly_budget_usd"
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
    await page.goto(screen_harness.base_url + "/usage")
    section = page.get_by_role("region", name="従量課金", exact=True)
    claude_card = section.get_by_role("region", name="Claude", exact=True)
    codex_card = section.get_by_role("region", name="Codex", exact=True)
    # pyfltr: allow-comment 使用額と予算の2つの値と使用率で示し、残額は示さない。
    await expect(claude_card).to_contain_text(re.compile(r"使用率\s*38%\s*USD\s+7\.50\s*/\s*USD\s+20\.00"))
    await expect(claude_card.get_by_role("progressbar", name="browser-testの週予算の使用率")).to_have_attribute("value", "37.5")
    await expect(claude_card).not_to_contain_text(re.compile(r"USD\s+12\.50"))
    await expect(section).not_to_contain_text("残額")
    await expect(section).not_to_contain_text("実効予算")
    await expect(codex_card).to_contain_text("無制限")
    gemini_card = section.get_by_role("region", name="Gemini", exact=True)
    await expect(gemini_card).to_contain_text(re.compile(r"USD\s+1\.75"))
    await expect(gemini_card).to_contain_text("モデル単価")
    await gemini_card.get_by_role("button", name="Geminiの週予算を変更").click()
    gemini_editor = page.get_by_role("dialog", name="Geminiの週予算", exact=True)
    await gemini_editor.get_by_label("browser-test", exact=True).fill("10")
    await gemini_editor.get_by_role("button", name="保存", exact=True).click()
    await expect(gemini_editor).to_be_hidden()
    assert config_screen.saved_setting_value("gemini_payg_weekly_budget_usd") == "10"
    if has_rate:
        await expect(claude_card).to_contain_text("1,125")
    else:
        await expect(claude_card).not_to_contain_text("約")
    await expect(section).not_to_contain_text("円換算")
    await expect(section).not_to_contain_text("欧州中央銀行")
    await expect(section.get_by_text("起動元端末の週次計上。", exact=False)).to_have_count(0)
    await expect(section.get_by_text("円換算の参考値は未取得です。", exact=True)).to_have_count(0)
    change = claude_card.get_by_role("button", name="Claudeの週予算を変更", exact=True)
    codex_change = codex_card.get_by_role("button", name="Codexの週予算を変更", exact=True)
    await expect(codex_change).to_be_visible()
    await expect(
        page.get_by_role("region", name="利用枠の操作").get_by_role("button", name=re.compile("週予算"))
    ).to_have_count(0)
    await change.click()
    editor = page.get_by_role("dialog", name="Claudeの週予算", exact=True)
    value = editor.get_by_label("browser-test", exact=True)
    await expect(value).to_have_value("20")
    await value.fill("-1")
    await editor.get_by_role("button", name="保存", exact=True).click()
    await expect(editor.get_by_role("alert")).to_contain_text("0以上")
    assert config_screen.saved_setting_value(claude) == "20"
    await editor.get_by_role("button", name="キャンセル").click()
    await expect(change).to_be_focused()
    assert config_screen.saved_setting_value(claude) == "20"

    await change.click()
    await expect(value).to_have_value("20")
    await value.fill("0")
    await editor.get_by_role("button", name="保存", exact=True).click()
    await expect(editor).to_be_hidden()
    await expect(claude_card).to_contain_text("無効")
    await expect(claude_card).to_contain_text(re.compile(r"USD\s+7\.50"))
    assert config_screen.saved_setting_value(codex) == "unlimited"
    await codex_change.click()
    codex_editor = page.get_by_role("dialog", name="Codexの週予算", exact=True)
    await expect(codex_editor.get_by_label("browser-test", exact=True)).to_have_value("unlimited")
    await codex_editor.get_by_role("button", name="キャンセル").click()
    await expect(codex_change).to_be_focused()
    await page.reload()
    await expect(claude_card).to_contain_text("無効")
    await expect(change).to_be_visible()
    assert await section.evaluate("(node) => node.scrollWidth <= node.clientWidth")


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
    await page.goto(screen_harness.base_url + "/usage")
    card = page.locator('[data-payg-engine="claude"]')
    await expect(card).to_contain_text("無制限")
    remote = card.locator(f'.payg-host-row[data-payg-host="{host}"]')
    await expect(remote).to_contain_text(re.compile(r"USD\s+40\.00"))
    change = page.get_by_role("button", name="Claudeの週予算を変更", exact=True)
    failed_once = False

    async def settings_request(route: playwright.async_api.Route) -> None:
        nonlocal failed_once
        # 裏の更新（`retry=1`）でなく、編集画面の最初の取得だけを失敗させる。  # pyfltr: allow-comment
        url = route.request.url
        if route.request.method == "GET" and f"host={host}" in url and "retry=1" not in url and not failed_once:
            failed_once = True
            await route.fulfill(status=503, json={"error": "端末に接続できません。"})
        else:
            await route.continue_()

    await page.route("**/api/settings?*", settings_request)
    await change.click()
    dialog = page.get_by_role("dialog", name="Claudeの週予算", exact=True)
    local_value = dialog.get_by_label("browser-test", exact=True)
    peer_value = dialog.get_by_label(host, exact=True)
    await expect(local_value).to_have_value("20")
    await expect(dialog.get_by_text("無制限（一時指定）", exact=False)).to_be_visible()
    await expect(dialog.get_by_role("combobox")).to_have_count(0)
    await expect(dialog.get_by_text("保存値", exact=True)).to_have_count(0)
    await expect(dialog.get_by_role("alert")).to_have_text(f"{host}: 端末に接続できません。")
    await expect(peer_value).to_be_hidden()
    await local_value.fill("0")
    async with page.expect_request(lambda request: f"host={host}" in request.url and "retry=1" in request.url):
        await dialog.get_by_role("button", name="再取得", exact=True).press("Enter")
    await expect(peer_value).to_have_value("40")
    await expect(peer_value).to_be_focused()
    await expect(local_value).to_have_value("0")
    await peer_value.fill("60")
    await dialog.get_by_role("button", name="保存", exact=True).click()
    await expect(dialog).to_be_hidden()
    await expect(card).to_contain_text("無制限")
    await expect(remote).to_contain_text(re.compile(r"USD\s+60\.00"))
    codex_remote = page.locator(f'[data-payg-engine="codex"] .payg-host-row[data-payg-host="{host}"]')
    await expect(codex_remote).to_contain_text("無制限")
    await expect(codex_remote).not_to_contain_text(re.compile(r"USD\s+8\.50"))
    await expect(change).to_be_focused()
    await expect(card.locator(".payg-save-status")).to_contain_text(f"browser-test、{host}")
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

    async def remote(route: playwright.async_api.Route) -> None:
        remote_calls.append(healthy)
        error = {} if healthy else {"error": "SSH先が時間内に応答しませんでした。"}
        await route.fulfill(json={"host": "peer", "usage": usage([]), **error})

    async def refresh(route: playwright.async_api.Route) -> None:
        await route.fulfill(json=usage([] if healthy else ["Codex: 接続できない"]))

    await page.clock.install(time=start)
    await page.route("**/api/usage", lambda route: route.fulfill(json=usage([])))
    await page.route("**/api/usage/refresh", refresh)
    await page.route("**/api/usage/remote", remote)
    await page.goto(screen_harness.base_url + "/usage")
    content = page.locator("#usage-content")
    await expect(content).to_contain_text("Codex（browser-test・peer）")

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
async def test_weekly_payg_is_prepared_in_the_background_and_keeps_small_values(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    healthy = False
    calls = []

    async def budget(route: playwright.async_api.Route) -> None:
        calls.append(healthy)
        if not healthy:
            await route.fulfill(status=503)
            return
        await route.fulfill(
            json={
                "claude": {
                    "budget_usd": 0.008,
                    "remaining_usd": 0.0068,
                    "used_usd": 0.0012,
                    "resets_at": "2026-12-07T00:00:00+09:00",
                },
                "codex": {"unlimited": True, "used_usd": 0, "resets_at": "2026-12-07T00:00:00+09:00"},
                "gemini": {"budget_usd": 0, "used_usd": 0, "resets_at": "2026-12-07T00:00:00+09:00"},
            }
        )

    await page.clock.install(time=datetime.datetime(2026, 12, 4, tzinfo=datetime.UTC))
    await page.route("**/api/usage/payg-budget", budget)
    await page.route("**/api/usage/exchange-rate", lambda route: route.fulfill(json={"rate": None}))
    async with page.expect_response("**/api/usage/exchange-rate"):
        await page.goto(screen_harness.base_url + "/")
    section = page.get_by_role("region", name="従量課金", exact=True)
    message = page.locator("#usage-payg-budget-status")
    for attempts, delay in ((1, 1_500), (2, 3_000)):
        await _until(lambda expected=attempts: len(calls) == expected)
        await expect(message).to_be_empty()
        await page.clock.run_for(delay)
    await expect(message).to_contain_text("browser-testの従量課金の額を取得できません")
    assert calls == [False] * 3, "失敗と示す前に間隔を空けて読み直す"

    await page.locator(".app-nav:visible").get_by_role("link", name="利用枠", exact=True).click()
    await page.go_back()
    await page.go_forward()
    await expect(section).to_contain_text("browser-testの従量課金の額を取得できません")
    assert len(calls) == 3, "画面の切替では取得しない"
    calls.clear()
    refresh = page.locator("#usage-refresh")
    healthy = True
    async with page.expect_response("**/api/usage/exchange-rate"):
        await refresh.click()
    await expect(section).to_contain_text(re.compile(r"USD\s+0\.0012"))
    await expect(section).to_contain_text(re.compile(r"使用率\s*15%\s*USD\s+0\.0012\s*/\s*USD\s+0\.008"))
    await expect(section.get_by_text("次回リセット", exact=True)).to_have_count(3)
    healthy = False
    async with page.expect_response("**/api/usage/exchange-rate"):
        await refresh.click()
    await expect(section).to_contain_text("browser-testの従量課金の額を取得できません")
    await expect(section).not_to_contain_text("前回")
    await expect(section).to_contain_text(re.compile(r"USD\s+0\.0012"))
    assert calls == [True, False]
    assert sum(url.endswith("/api/usage/exchange-rate") for url in screen_harness.requests) == 3
    healthy = True
    async with page.expect_response("**/api/usage/exchange-rate"):
        await refresh.click()
    await expect(message).to_be_empty()
    healthy = False
    calls.clear()
    await page.locator(".app-nav:visible").get_by_role("link", name="ワークアイテム", exact=True).click()
    await page.clock.run_for(301_000)
    for attempts, delay in ((1, 1_500), (2, 3_000), (3, 1_000)):
        await _until(lambda expected=attempts: len(calls) >= expected)
        await page.clock.run_for(delay)
    await expect(message).to_be_empty()
    await expect(section.locator("visible=true")).to_have_count(0)


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_uses_passive_snapshot_without_waiting_to_switch(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_: 7.5)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: {"jpy_per_usd": 150, "reference_date": "2026-12-02"})
    root = screen_harness.base_url
    assert (await page.request.get(root + "/api/usage/payg-budget")).ok
    assert (await page.request.get(root + "/api/usage/exchange-rate")).ok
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
        change = page.get_by_role("region", name="Claude", exact=True).get_by_role("button", name="Claudeの週予算を変更")
        await expect(change).to_be_enabled()
        await expect(section.get_by_text("円換算の参考値は未取得です。", exact=True)).to_have_count(0)
        await change.click()
        editor = page.get_by_role("dialog", name="Claudeの週予算", exact=True)
        await expect(editor).to_be_visible()
        release.set()
        await expect(section).to_contain_text(re.compile(r"USD\s+7\.50"))
        await expect(section).not_to_contain_text("の値を表示しています。")
        await expect(section).to_contain_text("約")
        await expect(editor.get_by_role("heading", name="Claudeの週予算")).to_be_focused()
        await editor.get_by_role("button", name="キャンセル").click()
        await expect(change).to_be_focused()
        for path in ("/api/usage/payg-budget", "/api/usage/exchange-rate"):
            assert sum(url.endswith(path) for url in screen_harness.requests) <= 1, "裏の準備の1回だけで、切替では取得しない"
    finally:
        release.set()


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_editor_keeps_focused_input_visible_in_a_short_viewport(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": 360, "height": 225})
    await page.goto(screen_harness.base_url + "/usage")
    await page.get_by_role("button", name="Claudeの週予算を変更", exact=True).click()
    dialog = page.get_by_role("dialog", name="Claudeの週予算", exact=True)
    value = dialog.get_by_label("browser-test", exact=True)
    await expect(value).to_be_enabled()
    await expect(dialog.get_by_role("heading", name="Claudeの週予算")).to_be_focused()
    await page.keyboard.press("Tab")
    await expect(value).to_be_focused()
    await expect(value).to_be_in_viewport(ratio=1)
    await page.keyboard.press("Escape")
    await expect(dialog).to_be_hidden()


@pytest.mark.parametrize("passive", [True, False])
@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_rate_expires_without_fetching_on_navigation(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, passive: bool
) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_: 7.5)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    rate = {"jpy_per_usd": 150, "reference_date": "2026-12-02"}
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: rate)
    root = screen_harness.base_url
    await page.clock.install()
    exchange_requests = 0
    release = asyncio.Event()

    async def exchange(route: playwright.async_api.Route) -> None:
        nonlocal exchange_requests
        exchange_requests += 1
        if exchange_requests == 2:
            await release.wait()
        await route.fulfill(headers={"X-Atk-Rate-Ttl": "8"}, json={"rate": rate})

    async def usage(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        payload = await response.json()
        payload["payg_snapshot"]["rate_ttl"] = 8
        await route.fulfill(response=response, json=payload)

    await page.route("**/api/usage/exchange-rate", exchange)
    if passive:
        assert (await page.request.get(root + "/api/usage/payg-budget")).ok
        assert (await page.request.get(root + "/api/usage/exchange-rate")).ok
        await page.route("**/api/usage", usage)
    await page.goto(root + ("/" if passive else "/usage"))
    if passive:
        await page.locator(".app-nav:visible").get_by_role("link", name="利用枠", exact=True).click()
    section = page.get_by_role("region", name="従量課金", exact=True)
    try:
        await expect(section).to_contain_text("約")
        before = exchange_requests
        change = page.get_by_role("button", name="Claudeの週予算を変更", exact=True)
        await change.click()
        editor = page.get_by_role("dialog", name="Claudeの週予算", exact=True)
        value = editor.get_by_label("browser-test", exact=True)
        await expect(value).to_be_enabled()
        await value.fill("21")
        await expect(editor.get_by_text("保存値", exact=True)).to_have_count(0)
        await page.clock.fast_forward(8_001)
        await expect(value).to_have_value("21")
        await expect(value).to_be_focused()
        await expect(value).to_have_value("21")
        assert exchange_requests == before
        await editor.get_by_role("button", name="キャンセル").click()
        await page.locator(".app-nav:visible").get_by_role("link", name="ワークアイテム", exact=True).click()
        await page.go_back()
        await expect(section).not_to_contain_text("約")
        assert exchange_requests == before
        await change.click()
        await expect(editor.get_by_label("browser-test", exact=True)).to_be_enabled()
        await editor.get_by_role("button", name="キャンセル").click()
        refresh = page.locator("#usage-refresh")
        await refresh.click()
        await expect(refresh).to_have_attribute("aria-busy", "true")
        await expect(refresh).to_be_disabled()
        release.set()
        await expect(section).to_contain_text("約")
        await expect(refresh).to_be_enabled()
        assert exchange_requests == before + 1
    finally:
        release.set()


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_keeps_the_failed_engines_last_value(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    stage = 0

    async def budgets(route: playwright.async_api.Route) -> None:
        amounts = [(7.5, 3.25), (None, 4.25), (8.5, 4.25)][stage]
        await route.fulfill(
            json={
                engine: {"used_usd": amount} if amount is not None else {}
                for engine, amount in zip(("claude", "codex", "gemini"), (*amounts, 0), strict=True)
            }
        )

    await page.route("**/api/usage/payg-budget", budgets)
    await page.route("**/api/usage/exchange-rate", lambda route: route.fulfill(json={"rate": None}))
    await page.goto(screen_harness.base_url + "/usage")
    claude = page.locator('[data-payg-engine="claude"]')
    codex = page.locator('[data-payg-engine="codex"]')
    status = page.locator("#usage-payg-budget-status")
    refresh = page.locator("#usage-refresh")
    await expect(claude).to_contain_text(re.compile(r"USD\s+7\.50"))
    await expect(codex).to_contain_text(re.compile(r"USD\s+3\.25"))
    stage = 1
    await refresh.click()
    await expect(codex).to_contain_text(re.compile(r"USD\s+4\.25"))
    await expect(claude).to_contain_text(re.compile(r"USD\s+7\.50"))
    await expect(status).to_have_text("browser-testの従量課金の額を取得できません（Claude）。再取得を試してください。")
    stage = 2
    await refresh.click()
    await expect(claude).to_contain_text(re.compile(r"USD\s+8\.50"))
    await expect(status).to_be_empty()
