import asyncio
import contextlib
import datetime
import json
import os
import pathlib
import re
import threading
import time
from collections.abc import Generator
from typing import Literal

import playwright.async_api
import pytest

from agent_toolkit._atk import config, usage_refresh
from agent_toolkit._atk.serve import settings_routes, usage_exchange
from agent_toolkit._atk.serve.browser_support_test import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._common import payg_budget, usage_observation, usage_settings
from agent_toolkit._testing.config_support import _main

pytestmark = [pytest.mark.browser]


@pytest.mark.parametrize("has_rate", [True, False])
@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_budget_display_and_local_save(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, has_rate: bool
) -> None:
    claude = "claude_payg_weekly_budget_usd"
    codex = "codex_payg_weekly_budget_usd"
    config.update_settings({"action": "set", "key": claude, "value": "20"})
    config.update_settings({"action": "set", "key": codex, "value": "unlimited"})
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda engine, **_: {"claude": 7.5, "codex": 3.25}[engine])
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
    await expect(claude_card).to_contain_text(re.compile(r"USD\s+7\.50"))
    await expect(claude_card).to_contain_text(re.compile(r"USD\s+12\.50"))
    await expect(codex_card).to_contain_text("無制限")
    await expect(codex_card.get_by_text("残額", exact=True)).to_have_count(0)
    if has_rate:
        await expect(claude_card).to_contain_text("1,125")
        await expect(section.get_by_role("link", name="欧州中央銀行")).to_be_visible()
        await expect(section).to_contain_text("2026-12-02基準")
    else:
        await expect(section).to_contain_text("円換算の参考値を取得できません。")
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
    value = editor.get_by_label("ローカル", exact=True)
    await expect(value).to_have_value("20")
    await value.fill("-1")
    await editor.get_by_role("button", name="保存", exact=True).click()
    await expect(editor.get_by_role("alert")).to_contain_text("0以上")
    assert config.saved_setting_value(claude) == "20"
    await editor.get_by_role("button", name="キャンセル").click()
    await expect(change).to_be_focused()
    assert config.saved_setting_value(claude) == "20"

    await change.click()
    await expect(value).to_have_value("20")
    await value.fill("0")
    await editor.get_by_role("button", name="保存", exact=True).click()
    await expect(editor).to_be_hidden()
    await expect(claude_card).to_contain_text("無効")
    await expect(claude_card).to_contain_text(re.compile(r"USD\s+7\.50"))
    assert config.saved_setting_value(codex) == "unlimited"
    await codex_change.click()
    codex_editor = page.get_by_role("dialog", name="Codexの週予算", exact=True)
    await expect(codex_editor.get_by_label("ローカル", exact=True)).to_have_value("unlimited")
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
    config.update_settings({"action": "set", "key": key, "value": "20"})
    config.update_settings({"action": "temporary", "key": key, "value": "unlimited"})
    config.update_settings({"action": "set", "key": "remote_hosts", "value": json.dumps([host])})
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
    remote = page.get_by_role("article", name=host)
    await expect(remote).to_contain_text(re.compile(r"USD\s+40\.00"))
    change = page.get_by_role("button", name="Claudeの週予算を変更", exact=True)
    failed_once = False

    async def settings_request(route: playwright.async_api.Route) -> None:
        nonlocal failed_once
        if route.request.method == "GET" and f"host={host}" in route.request.url and not failed_once:
            failed_once = True
            await route.fulfill(status=503, json={"error": "端末に接続できません。"})
        else:
            await route.continue_()

    await page.route("**/api/settings?*", settings_request)
    await change.click()
    dialog = page.get_by_role("dialog", name="Claudeの週予算", exact=True)
    local_value = dialog.get_by_label("ローカル", exact=True)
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
    await expect(remote).to_contain_text("無制限")
    await expect(remote).not_to_contain_text(re.compile(r"USD\s+8\.50"))
    await expect(change).to_be_focused()
    await expect(card.get_by_role("status")).to_contain_text(f"ローカル、{host}")
    assert remote_value == "60"
    assert config.saved_setting_value(key) == "0"
    await page.locator(".app-nav:visible").get_by_role("link", name="設定", exact=True).click()
    await page.get_by_role("navigation", name="設定の分類").get_by_role("button", name="一時指定", exact=True).click()
    temporary = page.locator('[data-temporary-host=""]')
    await temporary.locator(":scope > summary").click()
    for provider in ("claude", "codex"):
        await expect(temporary.locator(f'option[value="{provider}_payg_weekly_budget_usd"]')).to_have_count(1)


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_keeps_small_values_and_retries_only_on_the_usage_screen(screen_harness: _ScreenHarness) -> None:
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
            }
        )

    await page.clock.install(time=datetime.datetime(2026, 12, 4, tzinfo=datetime.UTC))
    await page.route("**/api/usage/payg-budget", budget)
    await page.route("**/api/usage/exchange-rate", lambda route: route.fulfill(json={"rate": None}))
    await page.goto(screen_harness.base_url + "/")
    await page.clock.fast_forward(300_000)
    assert calls == []
    assert not any(url.endswith("/api/usage/exchange-rate") for url in screen_harness.requests)

    await page.locator(".app-nav:visible").get_by_role("link", name="利用枠", exact=True).click()
    section = page.get_by_role("region", name="従量課金", exact=True)
    await expect(section).to_contain_text("未取得")
    assert calls == []
    assert not any(url.endswith("/api/usage/exchange-rate") for url in screen_harness.requests)
    await page.go_back()
    await page.go_forward()
    await expect(section).to_contain_text("未取得")
    assert calls == []
    assert not any(url.endswith("/api/usage/exchange-rate") for url in screen_harness.requests)
    async with page.expect_response("**/api/usage/exchange-rate"):
        await page.clock.fast_forward(300_000)
    await expect(section).to_contain_text("従量課金の計上額を取得できません。")
    refresh = page.locator("#usage-refresh")
    healthy = True
    async with page.expect_response("**/api/usage/exchange-rate"):
        await refresh.click()
    await expect(section).to_contain_text(re.compile(r"USD\s+0\.0012"))
    await expect(section).to_contain_text(re.compile(r"USD\s+0\.0068"))
    await expect(section.get_by_text("次の区切り", exact=False)).to_have_count(1)
    healthy = False
    async with page.expect_response("**/api/usage/exchange-rate"):
        await refresh.click()
    await expect(section).to_contain_text("前回（")
    await expect(section).to_contain_text(re.compile(r"USD\s+0\.0012"))
    assert calls == [False, True, False]
    assert sum(url.endswith("/api/usage/exchange-rate") for url in screen_harness.requests) == 3


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_uses_passive_snapshot_without_waiting_to_switch(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_: 7.5)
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
        await expect(section).to_contain_text("未取得")
        change = page.get_by_role("region", name="Claude", exact=True).get_by_role("button", name="Claudeの週予算を変更")
        await expect(change).to_be_enabled()
        await expect(section.get_by_text("円換算の参考値は未取得です。", exact=True)).to_have_count(0)
        await change.click()
        editor = page.get_by_role("dialog", name="Claudeの週予算", exact=True)
        await expect(editor).to_be_visible()
        release.set()
        await expect(section).to_contain_text(re.compile(r"USD\s+7\.50"))
        await expect(section).to_contain_text("の値を表示しています。")
        await expect(section).to_contain_text("欧州中央銀行")
        await expect(editor.get_by_role("heading", name="Claudeの週予算")).to_be_focused()
        await editor.get_by_role("button", name="キャンセル").click()
        await expect(change).to_be_focused()
        assert not any(url.endswith(("/api/usage/payg-budget", "/api/usage/exchange-rate")) for url in screen_harness.requests)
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
    value = dialog.get_by_label("ローカル", exact=True)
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
    rate = {"jpy_per_usd": 150, "reference_date": "2026-12-02"}
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: rate)
    root = screen_harness.base_url
    await page.clock.install()
    exchange_requests = 0
    release = asyncio.Event()

    async def exchange(route: playwright.async_api.Route) -> None:
        nonlocal exchange_requests
        exchange_requests += 1
        if exchange_requests == (1 if passive else 2):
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
        await expect(section.get_by_role("link", name="欧州中央銀行")).to_be_visible()
        before = exchange_requests
        change = page.get_by_role("button", name="Claudeの週予算を変更", exact=True)
        await change.click()
        editor = page.get_by_role("dialog", name="Claudeの週予算", exact=True)
        value = editor.get_by_label("ローカル", exact=True)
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
        await expect(section).to_contain_text("有効期限が過ぎたため、USDで表示しています。")
        assert exchange_requests == before
        await change.click()
        await expect(editor.get_by_label("ローカル", exact=True)).to_be_enabled()
        await editor.get_by_role("button", name="キャンセル").click()
        refresh = page.locator("#usage-refresh")
        await refresh.click()
        await expect(refresh).to_have_text("再取得中")
        await expect(refresh).to_be_disabled()
        release.set()
        await expect(section.get_by_role("link", name="欧州中央銀行")).to_be_visible()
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
                for engine, amount in zip(("claude", "codex"), amounts, strict=True)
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
    await expect(status).to_have_text(re.compile(r"^Claude: .*前回"))
    stage = 2
    await refresh.click()
    await expect(claude).to_contain_text(re.compile(r"USD\s+8\.50"))
    await expect(status).to_be_empty()


@pytest.mark.cpu_limit(
    0.7,
    reason="実ブラウザーで取得障害の前後に、キーボードで利用枠へ移動して観測値を保てるか確かめる",
)
@pytest.mark.asyncio(loop_scope="session")
async def test_usage_displays_observations_and_refresh_failure_without_losing_values(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    day = 86400
    usage_settings.record_metadata("codex", {"account": "fixture-account", "contract": "promax", "reset_available_count": 0})
    usage_observation.observe(
        [
            usage_observation.QuotaWindow(
                "codex",
                "fixture-account",
                "codex:primary",
                80,
                now + 3.5 * day,
                now,
                contract="promax",
                duration_seconds=7 * day,
            )
        ],
        setting_signature="fixture",
        active_seconds=0,
    )
    started = threading.Event()
    release = threading.Event()

    def refresh_for_display(*, force: bool = False):
        if force:
            started.set()
            if not release.wait(timeout=10):
                raise TimeoutError
        return {
            "refresh_context": usage_settings.context_id(),
            "last_refresh_at": time.time(),
            "refresh_failures": ["Codex: 接続できない"] if started.is_set() else [],
        }

    monkeypatch.setattr(usage_refresh, "refresh_for_display", refresh_for_display)
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    screen = page.locator("#screen-usage")
    await expect(page.locator("#update-status")).to_be_hidden()
    await expect(screen.get_by_role("progressbar", name="週 · 第1枠の使用率")).to_have_attribute("value", "80")
    await expect(screen.locator(".metric-tick")).to_have_count(6)
    await expect(screen.locator(".metric-warning")).to_contain_text("上限に達する見込み")
    await expect(screen).to_contain_text("0回")
    await expect(screen).not_to_contain_text("fixture-account")
    await expect(screen.locator("#usage-attention")).to_have_count(0)
    observation = screen.locator(".metric-row .metric-observation-toggle")
    await observation.press("Enter")
    await expect(screen.locator(".metric-row .metric-observation-detail")).to_contain_text("観測時刻:")
    try:
        await screen.get_by_role("button", name="再取得").click()
        button = screen.locator("#usage-refresh")
        await expect(button).to_have_text("再取得中")
        await expect(button).to_be_disabled()
        await expect(button).to_have_attribute("aria-busy", "true")
        assert await button.evaluate("node => getComputedStyle(node, '::before').content !== 'none'")
        await expect(screen.get_by_role("progressbar")).to_be_visible()
    finally:
        release.set()
    await expect(page.locator("#update-status")).to_contain_text("利用枠を取得できません。")
    await expect(screen.get_by_text("取得失敗: Codex:", exact=False)).to_have_count(0)
    await expect(screen.get_by_role("progressbar")).to_have_attribute("value", "80")
    await expect(screen.get_by_text("codex:primary", exact=True)).to_have_count(0)
    assert started.is_set()
    await expect(page).to_have_url(screen_harness.base_url + "/usage")


@contextlib.contextmanager
def _process_timezone(name: str) -> Generator[None]:
    previous = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


@pytest.mark.parametrize("failure_context", ["current", "other", "recovered"])
@pytest.mark.asyncio(loop_scope="session")
async def test_cli_and_web_quota_rows_show_the_same_observations(
    screen_harness: _ScreenHarness,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure_context: str,
) -> None:
    now = time.time()
    for engine in ("claude", "codex"):
        usage_settings.record_metadata(engine, {"account": f"fixture-{engine}", "contract": "plan"})
    count = {"current": 2, "other": 0, "recovered": None}[failure_context]
    usage_settings.record_metadata("codex", {"reset_available_count": count})
    window = usage_observation.QuotaWindow
    usage_observation.observe(
        [
            window(
                "codex", "fixture-codex", "codex:secondary", 80.5, now + 5000, now, contract="plan", duration_seconds=604800
            ),
            window("claude", "fixture-claude", "weekly_all", 32, now + 4000, now - 120, contract="plan"),
            window("codex", "fixture-codex", "codex:primary", 10, now + 3000, now, contract="plan", duration_seconds=18000),
        ],
        setting_signature="same-data",
        active_seconds=0,
    )
    usage_observation.observe(
        [window("claude", "fixture-claude", "weekly_all", None, now + 4000, now, contract="plan")],
        setting_signature="same-data",
        active_seconds=0,
    )
    context = usage_settings.context_id()
    settings = {
        **usage_settings.read_settings(),
        "refresh_context": "previous-context" if failure_context == "other" else context,
        "refresh_failures": [] if failure_context == "recovered" else ["Codex: 接続できない"],
    }
    usage_settings.settings_path().write_text(json.dumps(settings), encoding="utf-8")
    refreshed = (
        settings
        if failure_context == "current"
        else {
            **settings,
            "refresh_context": context,
            "refresh_failures": [],
            "last_refresh_at": now,
        }
    )
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_kwargs: refreshed)
    monkeypatch.setattr(usage_refresh, "read_antigravity_usage", lambda: [])
    # CLIはプロセスの、画面はブラウザーのローカル時刻で出す。  pyfltr: allow-comment
    # 同じ端末で見る比較になるよう、ブラウザーに固定した時間帯へCLIもそろえる。  pyfltr: allow-comment
    with _process_timezone("Asia/Tokyo"):
        assert _main(tmp_path, "config", "usage") == 0
    report = capsys.readouterr().out
    cli = re.findall(r"^(.+): 観測残量=([^、]+)、次回リセット=([^、]+)、", report, flags=re.MULTILINE)
    assert len(cli) == 3, report

    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/usage")
    rows = page.locator("#usage-content .metric-row")
    await playwright.async_api.expect(rows).to_have_count(3)
    browser_rows = await rows.evaluate_all(
        """rows => rows.map(row => {
            const provider = row.closest(".metric-section").querySelector(".metric-provider h3").textContent;
            const name = row.querySelector("h5").getAttribute("aria-label");
            const used = row.querySelector("progress").value;
            const recovery = row.querySelector("dd").textContent.split("（")[0];
            return [provider + " · " + name, used, recovery];
        })"""
    )
    assert [tuple(row) for row in browser_rows] == [
        (name, 100 - float(remaining.rstrip("%")), recovery) for name, remaining, recovery in cli
    ]
    await playwright.async_api.expect(rows.first).not_to_contain_text("観測残量")
    codex_recovery = page.locator("#usage-codex-recovery").locator("..")
    inventory = codex_recovery.locator("dt").filter(has_text=re.compile(r"^在庫$")).locator("..").locator("dd")
    if count is None:
        await playwright.async_api.expect(inventory).to_have_text("未取得")
        assert "Codex リセット権 在庫: 未取得" in report
    else:
        await playwright.async_api.expect(inventory).to_have_text(f"{count}回")
        assert f"Codex リセット権 在庫: {await inventory.inner_text()}" in report
    assert ("取得失敗: Codex: 接続できない" in report) is (failure_context == "current")
    codex_report = next(line for line in report.splitlines() if line.startswith("Codex · 5時間"))
    assert ("前回の使用率の観測" in codex_report) is (failure_context == "current")
    assert ("枠の観測=" in codex_report) is (failure_context != "current")
    codex = rows.filter(has=page.get_by_role("heading", name="5時間 · 第1枠", exact=True))
    name = "5時間 · 第1枠の前回の使用率" if failure_context == "current" else "5時間 · 第1枠の使用率"
    await playwright.async_api.expect(codex.get_by_role("progressbar", name=name, exact=True)).to_have_attribute("value", "10")
    previous = re.search(r"前回の使用率の観測=([^\n]+)", report)
    assert previous is not None
    await playwright.async_api.expect(rows.first.locator("summary[data-warning]")).to_have_attribute(
        "title", re.compile(re.escape(f"観測時刻: {previous[1]}"))
    )
    if failure_context == "current":
        await playwright.async_api.expect(codex.locator("summary[data-warning]")).to_have_attribute(
            "title", re.compile(r"最新の使用率を取得できません。観測時刻: ")
        )
    await playwright.async_api.expect(rows.first.get_by_role("progressbar", name="週 · 全体の前回の使用率")).to_have_attribute(
        "value", "32"
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_usage_is_prepared_before_the_first_screen_switch(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refresh_for_display(*, force: bool = False):
        return {
            "refresh_context": usage_settings.context_id(),
            "last_refresh_at": time.time(),
            "refresh_failures": [],
            "force": force,
        }

    monkeypatch.setattr(usage_refresh, "refresh_for_display", refresh_for_display)
    page = screen_harness.page
    expect = playwright.async_api.expect
    async with page.expect_response("**/api/usage/refresh"):
        await page.goto(screen_harness.base_url + "/")
    await expect(page.locator("#entry-list .entry-row").first).to_be_visible()
    await expect(page.locator("#screen-usage .metric-section").first).to_be_attached()
    await page.get_by_role("navigation", name="画面").get_by_role("link", name="利用枠").click()
    await expect(page).to_have_title("利用枠 - atk serve")
    await expect(page.locator("#screen-usage .metric-section").first).to_be_visible()
    assert sum(url.endswith("/api/usage/refresh") for url in screen_harness.requests) == 1
    await page.go_back()
    await expect(page).to_have_title("ワークアイテム - atk serve")
    await expect(page.locator("#entry-list .entry-row").first).to_be_visible()
    assert sum(url.endswith("/api/usage/refresh") for url in screen_harness.requests) == 1
    await page.go_forward()
    await expect(page).to_have_title("利用枠 - atk serve")
    await expect(page.locator("#screen-usage")).to_be_visible()
    assert sum(url.endswith("/api/usage/refresh") for url in screen_harness.requests) == 1


def _quota_observation_cases() -> tuple[datetime.datetime, dict[str, object]]:
    fixed_time = datetime.datetime(2026, 11, 27, tzinfo=datetime.UTC)
    now = fixed_time.timestamp()
    week = 7 * 86400
    sample = {"scope": "all", "observed_at": now, "resets_at": now + week / 2, "duration_seconds": week}
    return fixed_time, {
        "windows": [
            dict(sample, engine="claude", window_id="weekly_all", used_percent=32, usage_observed_at=now - 7200),
            dict(sample, engine="codex", window_id="codex:primary", used_percent=80),
            dict(
                sample,
                engine="codex",
                window_id="codex:secondary",
                used_percent=62,
                resets_at=now - 60,
                duration_seconds=18000,
            ),
            dict(sample, engine="codex", window_id="codex:other", used_percent=None, limit_name="観測値なし"),
        ],
        "metadata": {},
        "permissions": [],
        "claude_inventory": [],
        "last_refresh_at": now,
    }


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(("period", "label"), [(7 * 86400, "週"), (86400, "24時間"), (None, "期間不明")])
async def test_same_period_quota_rows_show_their_own_name_values_and_deadline(
    screen_harness: _ScreenHarness, period: int | None, label: str
) -> None:
    page = screen_harness.page
    now = datetime.datetime(2026, 11, 27, tzinfo=datetime.UTC)
    reset = now.replace(day=28) + datetime.timedelta(seconds=period or 86400)
    sample = {
        "engine": "codex",
        "scope": "all",
        "observed_at": now.timestamp(),
        "duration_seconds": period,
    }
    payload = {
        "windows": [
            dict(sample, window_id="codex:primary", limit_name="共有枠", used_percent=20, resets_at=reset.timestamp()),
            dict(
                sample,
                window_id="codex:secondary",
                limit_name="共有枠",
                used_percent=75,
                resets_at=reset.timestamp() + 86400,
            ),
            dict(sample, window_id="codex:other", limit_name="別枠", used_percent=30, resets_at=reset.timestamp()),
        ],
        "metadata": {"codex": {"reset_available_count": 2}},
        "permissions": [],
        "claude_inventory": [],
        "last_refresh_at": now.timestamp(),
    }
    await page.clock.set_fixed_time(now)
    await page.route("**/api/usage", lambda route: route.fulfill(json=payload))
    await page.route("**/api/usage/refresh", lambda route: route.fulfill(json=payload))
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    for slot, value, deadline in [("第1枠", "20%", reset), ("第2枠", "75%", reset + datetime.timedelta(days=1))]:
        row = page.locator(".metric-row").filter(has=page.get_by_text(f"{label} · {slot}", exact=True))
        await expect(row.get_by_text(f"使用率 {value}", exact=True)).to_be_visible()
        await expect(row.get_by_text(deadline.date().isoformat(), exact=False)).to_be_visible()
    other = page.locator(".metric-quota-group").filter(has=page.get_by_role("heading", name="別枠", exact=True))
    await expect(other.locator("h5")).to_have_text(label)
    await expect(other.locator("h5")).not_to_contain_text("別枠")
    shared = page.locator(".metric-quota-group").filter(has=page.get_by_role("heading", name="共有枠", exact=True))
    await expect(shared.locator("h5")).to_have_text([f"{label} · 第1枠", f"{label} · 第2枠"])
    await expect(page.locator("#usage-codex-recovery + dl")).to_contain_text("2回")


@pytest.mark.asyncio(loop_scope="session")
async def test_usage_distinguishes_observation_age_elapsed_and_forecast(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    fixed_time, payload = _quota_observation_cases()
    release = asyncio.Event()

    async def fulfill(route: playwright.async_api.Route) -> None:
        await release.wait()
        await route.fulfill(json=payload)

    expect = playwright.async_api.expect
    await page.clock.set_fixed_time(fixed_time)
    await page.route("**/api/usage", fulfill)
    await page.route("**/api/usage/refresh", fulfill)
    screen = page.locator("#screen-usage")
    loading = screen.get_by_role("progressbar", name="利用枠を取得中", exact=True)
    try:
        await page.goto(screen_harness.base_url + "/usage")
        await expect(loading).to_be_visible()
        await expect(screen.get_by_role("button", name="再取得")).to_be_disabled()
    finally:
        release.set()
    await expect(loading).to_be_hidden()
    await expect(screen.get_by_role("button", name="再取得")).to_be_enabled()

    rows = screen.locator(".metric-row")
    fresh = rows.filter(has=page.get_by_role("heading", name="週 · 第1枠", exact=True))
    stale = rows.filter(has=page.get_by_role("heading", name="週 · 全体", exact=True))
    expired = rows.filter(has=page.get_by_role("heading", name="5時間 · 第2枠", exact=True))
    unknown = rows.filter(has=page.get_by_role("heading", name="週 · 観測値なし", exact=True))
    await expect(rows).to_have_count(4)
    cases: tuple[tuple[Literal["light", "dark"], int], ...] = (("light", 1280), ("dark", 1280), ("light", 360))
    for color_scheme, width in cases:
        await page.emulate_media(color_scheme=color_scheme)
        await page.set_viewport_size({"width": width, "height": 960})
        await expect(fresh.get_by_role("progressbar", name="週 · 第1枠の使用率")).to_have_attribute("value", "80")
        await expect(fresh.get_by_text("期間の経過 50%", exact=True)).to_be_visible()
        await expect(fresh.locator(".metric-tick")).to_have_count(6)
        await expect(fresh.locator(".metric-tick")).to_have_count(6)
        await expect(fresh.get_by_text("次回リセット", exact=True)).to_be_visible()
        await expect(screen.get_by_text("2026-11-28(土) 06:00", exact=False)).to_have_count(1)
        await expect(fresh.get_by_text("2026-11-28(土) 06:00", exact=False)).to_be_visible()
        await expect(fresh.get_by_text("2026-11-30(月) 21:00", exact=False)).to_be_visible()
        assert await fresh.locator(".metric-track").evaluate("""track => {
            const scale = track.getBoundingClientRect();
            const needle = track.querySelector('.metric-needle').getBoundingClientRect();
            const label = track.querySelector('.metric-marker').getBoundingClientRect();
            return Math.abs(needle.left - scale.left - scale.width / 2) < 1 &&
                label.left >= scale.left && label.right <= scale.right;
        }""")
        mark = stale.locator("summary[data-warning]")
        explanation = stale.locator(".metric-observation-detail")
        await expect(explanation).to_be_hidden()
        if width < 400:
            await mark.click()
        else:
            await mark.press("Enter")
        await expect(explanation).to_be_visible()
        await expect(explanation).to_have_text("使用率の観測は1時間以上前です。観測時刻: 2026-11-27(金) 07:00")
        await mark.press("Space")
        await expect(explanation).to_be_hidden()
        await expect(stale.get_by_role("progressbar", name="週 · 全体の前回の使用率")).to_have_attribute("value", "32")
        await expect(expired.locator(".metric-unavailable")).to_have_text("現在の使用率は未取得")
        await expect(expired.get_by_text("次回リセット", exact=True)).to_have_count(0)
        expired_detail = expired.locator(".metric-observation-detail")
        await expect(expired_detail).to_be_hidden()
        await expired.locator("summary").press("Enter")
        await expect(expired_detail).to_be_visible()
        await expect(expired_detail).to_contain_text("前の観測でのリセット予定:")
        await expect(expired_detail).to_contain_text("観測時刻:")
        await expired.locator("summary").press("Space")
        await expect(unknown.locator(".metric-unavailable")).to_contain_text("使用率の値を取得できません")
        for unavailable in (expired, unknown):
            await expect(unavailable.get_by_role("progressbar")).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_usage_recovers_without_showing_first_failure(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = 0

    def refresh_for_display(**_kwargs):
        nonlocal attempts
        attempts += 1
        return {
            "refresh_context": usage_settings.context_id(),
            "last_refresh_at": time.time(),
            "refresh_failures": ["Codex: 接続できない"] if attempts == 1 else [],
        }

    monkeypatch.setattr(usage_refresh, "refresh_for_display", refresh_for_display)
    page = screen_harness.page
    await page.clock.install()
    await page.goto(screen_harness.base_url + "/usage")
    banner = page.locator("#update-status")
    await playwright.async_api.expect(page.locator("#screen-usage .metric-section").first).to_be_visible()
    await playwright.async_api.expect(banner).to_be_hidden()
    await page.clock.fast_forward(1800)
    await playwright.async_api.expect(page.locator("#screen-usage").get_by_role("button", name="再取得")).to_be_enabled()
    await playwright.async_api.expect(banner).to_be_hidden()
    assert attempts == 2


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.asyncio(loop_scope="session")
async def test_repeated_usage_failure_has_only_one_recovery_action(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    attempts = 0

    def refresh_for_display(**_kwargs):
        nonlocal attempts
        attempts += 1
        return {
            "refresh_context": usage_settings.context_id(),
            "last_refresh_at": time.time(),
            "refresh_failures": ["Codex: 一時失敗"] if attempts <= 2 else [],
        }

    monkeypatch.setattr(usage_refresh, "refresh_for_display", refresh_for_display)
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    budget_calls = 0
    release = asyncio.Event()

    async def budget(route: playwright.async_api.Route) -> None:
        nonlocal budget_calls
        budget_calls += 1
        if budget_calls == 2:
            await release.wait()
        await route.fulfill(json={})

    await page.route("**/api/usage/payg-budget", budget)
    await page.route("**/api/usage/exchange-rate", lambda route: route.fulfill(json={"rate": None}))
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    banner = page.locator("#update-status")
    await expect(banner).to_be_hidden()
    await expect(banner).to_contain_text("利用枠を取得できません。")
    assert attempts == 2
    await expect(page.get_by_role("button", name="再取得", exact=True)).to_have_count(1)
    week_budget = page.get_by_role("button", name="Claudeの週予算を変更", exact=True)
    await week_budget.focus()
    try:
        async with (
            page.expect_request("**/api/usage/payg-budget"),
            page.expect_response("**/api/usage/exchange-rate"),
        ):
            await banner.get_by_role("button", name="再取得").press("Enter")
        await expect(page.locator("#usage-refresh")).to_have_js_property("hidden", False)
        retrying = banner.get_by_role("button", name="再取得中")
        await expect(retrying).to_be_disabled()
        await expect(retrying).to_be_focused()
        await expect(page.get_by_role("button", name="再取得中", exact=True)).to_have_count(1)
        await expect(banner.get_by_role("status")).to_have_class("visually-hidden")
        await expect(banner.get_by_role("status")).to_have_text("再取得しています。")
        await retrying.press("Enter")
        assert budget_calls == 2
        await week_budget.press("Enter")
        dialog = page.get_by_role("dialog")
        await expect(dialog.get_by_role("heading", name="Claudeの週予算")).to_be_focused()
        await expect(dialog.locator("#update-status")).to_have_count(0)
        await page.keyboard.press("Escape")
    finally:
        release.set()
    await expect(banner).to_be_hidden()
    await expect(page.get_by_role("button", name="再取得", exact=True)).to_be_enabled()
    await expect(week_budget).to_be_focused()
    assert attempts == 3


@pytest.mark.cpu_limit(
    0.8,
    reason="実ブラウザーで提供元別取得の失敗・復旧と、既存の操作が並行できることを確かめる。",
)
@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.asyncio(loop_scope="session")
async def test_antigravity_display_failure_does_not_block_existing_usage(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    mode = "missing"
    blocked = threading.Event()
    release = threading.Event()

    def antigravity():
        if mode == "missing":
            return []
        if mode == "failed":
            blocked.set()
            if not release.wait(timeout=5):
                raise TimeoutError
            raise ValueError("provider fixture failed")
        return [
            {
                "group": "Gemini Models",
                "name": "Weekly Remaining" if width == 1440 else "Weekly Limit Remaining",
                "remaining_fraction": 0.4,
                "resets_at": time.time() + 3600,
            }
        ]

    def refresh_for_display(*, force: bool = False):
        return {
            "refresh_context": usage_settings.context_id(),
            "last_refresh_at": time.time(),
            "refresh_failures": [],
            "force": force,
        }

    monkeypatch.setattr(usage_refresh, "read_antigravity_usage", antigravity)
    monkeypatch.setattr(usage_refresh, "refresh_for_display", refresh_for_display)
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    expect = playwright.async_api.expect
    async with page.expect_response("**/api/usage/antigravity"):
        await page.goto(screen_harness.base_url + "/usage")
    main = page.locator("#usage-workspace")
    card = main.get_by_role("region", name="Antigravity")
    refresh = main.get_by_role("button", name="再取得")
    scope = main.locator("#usage-antigravity-refresh-scope")
    subscriptions = main.locator("#usage-content")
    headings = subscriptions.locator("h3")
    await expect(subscriptions.get_by_role("heading", name="Codex", exact=True)).to_be_visible()
    await expect(card).to_have_count(0)

    mode = "available"
    await refresh.click()
    await expect(card).to_be_visible()
    await expect(headings).to_have_text(["Claude", "Codex", "Antigravity"])
    await expect(card.locator(".metric-row h5")).to_have_text("週")
    await expect(card.locator(".metric-value")).to_have_text("使用率 60%")
    await expect(card.get_by_text("観測残量 40%")).to_have_count(0)
    await expect(card.get_by_text(re.compile(r"\d{4}-\d\d-\d\d\(.\) \d\d:\d\d")).filter(visible=True)).to_have_count(1)
    await expect(card.get_by_text("JST")).to_have_count(0)
    await expect(card.locator(".metric-details dd")).to_contain_text("（")

    mode = "failed"
    try:
        await refresh.click()
        assert await asyncio.to_thread(blocked.wait, 5)
        await expect(refresh).to_be_enabled()
        status = card.get_by_role("status")
        await expect(page.get_by_role("progressbar", name="Antigravityを再取得中")).to_be_visible()
        await expect(status).not_to_contain_text("再取得中")
        await expect(status).to_contain_text("前回の観測")
        await expect(status).not_to_contain_text("再取得の対象")
        await expect(scope).to_be_visible()
        await expect(scope).to_be_in_viewport()
        await expect(refresh).to_have_accessible_description("再取得の対象: Claude、Codex")
        await expect(subscriptions.get_by_role("heading", name="Codex", exact=True)).to_be_visible()
        await expect(card.get_by_text("使用率 60%", exact=True)).to_be_visible()
    finally:
        release.set()
    await expect(scope).to_be_hidden()
    await expect(refresh).to_have_accessible_description("")
    await expect(card.get_by_role("status")).to_contain_text("最新の利用枠を取得できません")
    await expect(card.get_by_role("status")).to_contain_text("前回の観測")
    warning = card.locator("summary[data-warning]")
    await warning.press("Enter")
    explanation = card.locator(".metric-observation-detail")
    await expect(explanation).to_be_visible()
    await expect(explanation).to_have_text(re.compile(r"最新の利用枠を取得できません。観測時刻: \d{4}-"))
    await expect(card.get_by_text("前回の使用率 60%", exact=True)).to_be_visible()
    await expect(card.get_by_role("progressbar", name="Gemini Models・週の前回の使用率")).to_be_visible()
    await expect(page.locator("#update-status")).to_be_hidden()

    mode = "available"
    await refresh.click()
    await expect(card.get_by_role("status")).to_be_empty()
    await expect(warning).to_have_count(0)
    await expect(explanation).to_be_visible()
    await expect(explanation).to_have_text(re.compile(r"^観測時刻: \d{4}-"))
    await expect(card.get_by_role("progressbar", name="Gemini Models・週の使用率")).to_be_visible()
    await expect(card.get_by_role("status")).not_to_contain_text("再取得中")
