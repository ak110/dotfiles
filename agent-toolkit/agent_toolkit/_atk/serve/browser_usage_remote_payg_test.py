import asyncio
import datetime
import json
import os
import pathlib
import re

import playwright.async_api
import pytest

from agent_toolkit._atk import config, config_screen, payg_peers, usage_refresh
from agent_toolkit._atk.serve import settings_routes, usage_exchange, usage_routes
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import payg_budget
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture, press_usage_refresh  # noqa: F401

pytestmark = [pytest.mark.browser]


def _row(page: playwright.async_api.Page, engine: str, host: str) -> playwright.async_api.Locator:
    return page.locator(f'[data-payg-engine="{engine}"] .payg-host-row[data-payg-host="{host}"]')


def _rows(page: playwright.async_api.Page, host: str) -> playwright.async_api.Locator:
    return page.locator(f'.payg-host-row[data-payg-host="{host}"]')


def _status(page: playwright.async_api.Page, host: str, engine: str = "claude") -> playwright.async_api.Locator:
    """製品の従量課金の枠の中にある、その端末の状態文。  pyfltr: allow-comment"""
    return page.locator(f'[data-payg-engine="{engine}"] .payg-remote-status[data-payg-host="{host}"]')


@pytest.mark.parametrize("width", [1440, 320])
@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_remote_observation_states(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    ready_host, delayed_host = "remote-ready", "remote-delayed"
    config_screen.update_settings({"action": "set", "key": "remote_hosts", "value": json.dumps([ready_host, delayed_host])})
    config_screen.update_settings({"action": "set", "key": "claude_payg_weekly_budget_usd", "value": "12"})
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {})
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_: 1)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: None)

    def unavailable(_host: str, **_options: bool) -> None:
        raise ValueError("ブラウザー側で取得応答を制御します")

    monkeypatch.setattr(config_access, "remote_snapshot", unavailable)
    release = asyncio.Event()
    release_ready = asyncio.Event()
    contacted: list[str] = []
    recover = False
    fail_ready = False
    period = payg_budget.week_start_jst().isoformat()
    fetched_at = datetime.datetime.now(datetime.UTC).isoformat()

    async def remote_settings(host: str):
        contacted.append(host)
        if host == delayed_host and not recover:
            await release.wait()
            raise ValueError("接続できません")
        if host == ready_host and fail_ready:
            await release_ready.wait()
            raise ValueError("接続できません")
        spent = 0 if host == ready_host else 2.25
        budgets = {"claude": {"week_start": period, "used_usd": spent, "budget_usd": 40, "remaining_usd": 40 - spent}}
        budgets["claude"]["usage_state"] = "positive" if spent else "zero"
        if not fail_ready:
            budgets["gemini"] = {"week_start": period, "used_usd": 0, "budget_usd": 0, "usage_state": "zero"}
            budgets["codex"] = {"week_start": period, "used_usd": 3.5, "unlimited": True}
        return {"settings": {}, "fetched_at": fetched_at, "payg_budget": budgets}

    store = screen_harness.observations
    store.register("settings", remote_settings, 60, lambda: (ready_host, delayed_host))
    await store.configure()
    store.request("budget")
    root = screen_harness.base_url
    await page.set_viewport_size({"width": width, "height": 900})
    try:
        await page.goto(root + "/")
        # 利用枠を開く前から、登録済みの端末の値を裏で取得する。  # pyfltr: allow-comment
        await expect(_rows(page, ready_host)).to_have_count(2)
        await expect(_row(page, "gemini", ready_host)).to_have_count(0)
        assert set(contacted) == {ready_host, delayed_host}
        if width == 320:
            await page.get_by_label("画面を切り替える").locator("visible=true").select_option("usage")
        else:
            await page.locator(".app-nav:visible").get_by_role("link", name="利用枠", exact=True).click()
        refresh = page.locator("#usage-refresh")
        claude = page.locator('[data-payg-engine="claude"]')
        # pyfltr: allow-comment 端末ごとの区画を作らず、製品の区画に端末の行を並べる。
        await expect(claude.locator(".payg-host-row h6")).to_have_text(["browser-test", ready_host, delayed_host])
        await expect(_row(page, "claude", "")).to_contain_text("USD 1 / 12")
        await expect(_row(page, "claude", ready_host)).to_contain_text(re.compile(r"USD\s+0\s*/\s*40"))
        await expect(_row(page, "codex", ready_host)).to_contain_text(re.compile(r"USD\s+4\s*/"))
        await expect(_rows(page, ready_host)).not_to_contain_text(["取得時刻", "取得時刻"])
        await expect(_rows(page, delayed_host).locator("p")).to_have_text(["取得中", "取得中", "取得中"])
        await expect(refresh).to_be_enabled()
        release.set()
        await expect(_status(page, delayed_host)).to_contain_text("取得できません", timeout=10_000)
        assert contacted.count(delayed_host) == 3, "失敗と示す前に読み直す"
        await expect(_rows(page, delayed_host)).to_have_count(0)
        await expect(_status(page, delayed_host)).to_contain_text("接続できません")
        destination = os.environ.get("ATK_PAYG_SCREENSHOTS")
        if destination:
            await page.locator("#usage-payg").screenshot(path=pathlib.Path(destination) / f"{width}-failed.png")
        recover = True
        await press_usage_refresh(page)
        await expect(_row(page, "claude", delayed_host)).to_contain_text(re.compile(r"USD\s+2\s*/"))
        await expect(_row(page, "claude", delayed_host)).not_to_contain_text("取得時刻")
        await expect(_row(page, "claude", ready_host)).to_contain_text(re.compile(r"USD\s+0\s*/"))
        await expect(_row(page, "claude", "")).to_contain_text("USD 1 / 12")
        if destination:
            await page.screenshot(path=pathlib.Path(destination) / f"{width}-usage.png")
            await page.locator("#usage-payg").screenshot(path=pathlib.Path(destination) / f"{width}-recovered.png")
        fail_ready = True
        await press_usage_refresh(page)
        await expect(_status(page, ready_host)).to_be_empty()
        await expect(_row(page, "claude", ready_host)).not_to_contain_text("前回")
        release_ready.set()
        await expect(_status(page, ready_host)).to_contain_text("取得できません")
        await expect(_status(page, ready_host)).to_contain_text("再取得を試してください。")
        await expect(_row(page, "claude", ready_host)).not_to_contain_text("前回")
        await expect(_row(page, "claude", ready_host)).to_contain_text(re.compile(r"USD\s+0\s*/"))
        await expect(_row(page, "claude", delayed_host)).to_contain_text(re.compile(r"USD\s+2\s*/"))
        await expect(_status(page, delayed_host, "codex")).to_have_text(
            f"{delayed_host}の従量課金の額を取得できません。再取得を試してください。"
        )
        await expect(_status(page, delayed_host)).to_be_empty()
        await expect(_row(page, "codex", delayed_host)).to_contain_text(re.compile(r"USD\s+4\s*/"))
    finally:
        release.set()
        release_ready.set()


@pytest.mark.parametrize("expired", [True, False])
@pytest.mark.real_host
@pytest.mark.asyncio(loop_scope="session")
async def test_remote_payg_explains_expired_week_while_idle_and_loading(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    host = "remote-expired"
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: [host])
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {})
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: None)
    page = screen_harness.page
    expect = playwright.async_api.expect
    release = asyncio.Event()
    fetches = 0
    different_week = payg_budget.week_start_jst() + datetime.timedelta(days=1)
    old_budget = {
        "week_start": "2020-01-06T00:00:00+09:00" if expired else different_week.isoformat(),
        "budget_usd": 10,
        "used_usd": 0,
    }

    async def expired_settings(_host: str):
        nonlocal fetches
        fetches += 1
        if fetches > 1:
            await release.wait()
        return {"fetched_at": "2020-01-07T00:00:00+09:00", "payg_budget": dict.fromkeys(payg_budget.ENGINES, old_budget)}

    screen_harness.observations.register("settings", expired_settings, 60, lambda: (host,))
    monkeypatch.setattr(usage_routes, "_remote_usage", lambda _host: {"usage": {"windows": []}})
    await screen_harness.prepare_values()
    try:
        await page.goto(screen_harness.base_url + "/usage")

        async def check_period() -> None:
            for engine in ("claude", "codex"):
                if expired:
                    await expect(_status(page, host, engine)).to_have_text(f"{host}の今週の値がありません。")
                    await expect(_row(page, engine, host)).to_have_count(0)
                else:
                    await expect(_row(page, engine, host)).to_contain_text("週の起点が異なります。")
                    await expect(_status(page, host, engine)).to_be_empty()

        await check_period()
        assert fetches == 1
        await press_usage_refresh(page)
        while fetches < 2:
            await asyncio.sleep(0.01)
        await check_period()
        release.set()
        await check_period()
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
            raise config_access.ReadOnlyUnsupported
        return {
            "settings": {},
            "payg_budget": {"claude": {"week_start": period, "used_usd": 5, "budget_usd": 20, "remaining_usd": 15}},
        }, None

    monkeypatch.setattr(config_access, "remote_snapshot", snapshot)
    await page.clock.install()
    await page.goto(screen_harness.base_url + "/")
    await page.locator(".app-nav:visible").get_by_role("link", name="利用枠", exact=True).click()
    notice = page.locator("#usage-payg-remote-host-status")
    await expect(notice).to_have_text("登録済み端末を取得できません。再取得を試してください。")
    fail = False
    config_screen.update_settings({"action": "set", "key": "remote_hosts", "value": '["remote-old"]'})
    await press_usage_refresh(page)
    old = _row(page, "claude", "remote-old")
    await expect(old).to_contain_text(re.compile(r"USD\s+5\s*/"))
    await expect(notice).to_be_empty()
    config_screen.update_settings({"action": "set", "key": "remote_hosts", "value": '["remote-mid"]'})
    await press_usage_refresh(page)
    middle = _row(page, "claude", "remote-mid")
    await expect(middle).to_contain_text(re.compile(r"USD\s+5\s*/"))
    await expect(old).to_have_count(0)
    fail = True
    async with page.expect_response("**/api/usage"):
        await page.clock.fast_forward(300_000)
    await expect(notice).to_be_empty()
    await expect(middle).to_contain_text(re.compile(r"USD\s+5\s*/"))
    fail = False
    config_screen.update_settings({"action": "set", "key": "remote_hosts", "value": '["remote-new", "remote-legacy"]'})
    await screen_harness.observations.configure()
    await page.clock.fast_forward(300_000)
    await expect(_row(page, "claude", "remote-new")).to_contain_text(re.compile(r"USD\s+5\s*/"))
    await expect(_status(page, "remote-legacy")).to_contain_text("SSH先のatkを更新してください。")
    await expect(middle).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_remote_save_readback_failure_keeps_previous_value(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = "remote-save"
    key = "claude_payg_weekly_budget_usd"
    period = payg_budget.week_start_jst().isoformat()
    saved = False
    config_screen.update_settings({"action": "set", "key": "remote_hosts", "value": json.dumps([host])})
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

    monkeypatch.setattr(config_access, "remote_snapshot", snapshot)
    monkeypatch.setattr(settings_routes, "_remote_update", update)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    card = _row(page, "claude", host)
    await expect(card).to_contain_text(re.compile(r"/\s*40"))
    await page.locator(".app-nav:visible").get_by_role("link", name="設定", exact=True).click()
    await page.get_by_role("navigation", name="設定の分類").get_by_role("button", name="利用枠", exact=True).click()
    row = page.locator(f'[data-setting="{key}"]')
    await row.locator("summary").click()
    field = row.get_by_label(host, exact=True)
    await expect(field).to_have_value("40")
    await field.fill("60")
    await row.get_by_role("button", name="保存", exact=True).click()
    await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    assert saved
    await page.locator(".app-nav:visible").get_by_role("link", name="利用枠", exact=True).click()
    await expect(_status(page, host)).to_contain_text("再取得を試してください。")
    await expect(card).not_to_contain_text("前回")
    await expect(card).to_contain_text(re.compile(r"/\s*40"))
    await expect(card).not_to_contain_text(re.compile(r"/\s*60"))


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_rows_of_the_same_account_are_summed(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    config_screen.update_settings({"action": "set", "key": "remote_hosts", "value": json.dumps(["peer-a", "peer-b"])})
    config_screen.update_settings({"action": "set", "key": "claude_payg_weekly_budget_usd", "value": "10"})
    config_screen.update_settings({"action": "set", "key": "claude_payg_account", "value": "team"})
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {})
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_: 6)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    monkeypatch.setattr(payg_peers, "_cache", {})
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: None)
    period = payg_budget.week_start_jst().isoformat()
    down = False

    def snapshot(host: str, **_options: bool):
        if host == "peer-a" and down:
            raise ValueError("SSH先に接続できません")
        account, used = ("team", 6) if host == "peer-a" else ("", 2)
        budget = {"week_start": period, "used_usd": used, "own_used_usd": used, "budget_usd": 20, "account": account}
        return {"settings": {}, "payg_budget": {"claude": budget}}, None

    monkeypatch.setattr(config_access, "remote_snapshot", snapshot)
    # pyfltr: allow-comment 予算判定が相手の値を取得して保存した後に、相手が到達不能になる順序を再現する。
    assert not config.payg_budget_status("claude").allowed
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    claude = page.locator('[data-payg-engine="claude"]')
    team = claude.locator('.payg-host-row[data-payg-account="team"]')
    await expect(team.locator("h6")).to_have_text("team（browser-test・peer-a）")
    # pyfltr: allow-comment 上限は判定と同じく全端末の最小値（10 USD）で示し、端末ごとの値の違いは文で知らせない。
    await expect(team).to_contain_text(re.compile(r"120%\s*USD\s+12\s*/\s*10"))
    # pyfltr: allow-comment peer-aの取得が終わる前は、保存済みの値に取得中の注記が付く。
    await expect(team.locator(".payg-share-note")).to_have_count(0)
    await expect(_row(page, "claude", "peer-b").locator("h6")).to_have_text("peer-b")
    await expect(claude.locator(".payg-host-row")).to_have_count(2)

    down = True
    monkeypatch.setattr(payg_peers, "_cache", {})
    assert not config.payg_budget_status("claude").allowed
    for reload in (False, True):
        if reload:
            await page.reload()
        else:
            await press_usage_refresh(page)
        await expect(_status(page, "peer-a")).to_contain_text("取得できません", timeout=10_000)
        await expect(team).to_contain_text(re.compile(r"120%\s*USD\s+12\s*/\s*10"))
        await expect(
            team.get_by_text(re.compile(r"^peer-aは確認不能（最終取得 .+）。最後に取得した使用額で合算しています。$"))
        ).to_be_visible()
        await expect(claude.locator(".payg-host-row")).to_have_count(2)

    down = False
    await press_usage_refresh(page)
    await expect(team.get_by_text(re.compile("確認不能"))).to_have_count(0)
    await expect(team).to_contain_text(re.compile(r"USD\s+12\s*/\s*10"))

    current = period
    period = (payg_budget.week_start_jst() + datetime.timedelta(days=1)).isoformat()
    await press_usage_refresh(page)
    await expect(team.locator(".payg-share-note")).to_have_text(["peer-aは週の起点が異なるため、合計に含めていません。"])
    await expect(team).to_contain_text(re.compile(r"USD\s+6\s*/\s*10"))
    await expect(_status(page, "peer-a")).to_be_empty()
    await expect(_row(page, "claude", "peer-b")).to_contain_text("週の起点が異なります。")
    period = current
    await press_usage_refresh(page)
    await expect(team).to_contain_text(re.compile(r"USD\s+12\s*/\s*10"))
    await expect(claude.get_by_text(re.compile("週の起点"))).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_refresh_pressed_during_an_automatic_read_is_not_lost(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CIの失敗（run 51311214384）で、自動の読み直しと重なった「再取得」が捨てられていた。  pyfltr: allow-comment"""
    page = screen_harness.page
    expect = playwright.async_api.expect
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {})
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    button = page.locator("#usage-refresh")
    await expect(button).to_be_enabled()
    held, release = asyncio.Event(), asyncio.Event()

    async def hold(route: playwright.async_api.Route) -> None:
        held.set()
        await release.wait()
        await route.continue_()

    await page.route("**/api/usage", hold)
    try:
        await page.evaluate("document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'usage'}}))")
        await held.wait()
        await expect(button).to_be_enabled()
        await button.click()
        await expect(button).to_have_attribute("aria-busy", "true")
        assert not any(url.endswith("/api/usage/refresh") for url in screen_harness.requests)
        async with page.expect_response("**/api/usage/refresh"):
            release.set()
        await expect(button).to_be_enabled()
        assert sum(url.endswith("/api/usage/refresh") for url in screen_harness.requests) == 1
    finally:
        release.set()


_LOADING_NOTE = "peer-aは取得中です。保存済みの使用額で合算しています。"


def _same_account_peer(monkeypatch: pytest.MonkeyPatch, *, store: bool) -> None:
    """自端末とpeer-aを同じアカウントteamにし、storeなら予算判定にpeer-aの値（6 USD）を保存させる。  pyfltr: allow-comment"""
    config_screen.update_settings({"action": "set", "key": "remote_hosts", "value": json.dumps(["peer-a"])})
    config_screen.update_settings({"action": "set", "key": "claude_payg_weekly_budget_usd", "value": "10"})
    config_screen.update_settings({"action": "set", "key": "claude_payg_account", "value": "team"})
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {})
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_: 6)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    monkeypatch.setattr(payg_peers, "_cache", {})
    monkeypatch.setattr(usage_exchange, "fetch_daily_rate", lambda: None)
    period = payg_budget.week_start_jst().isoformat()

    def snapshot(host: str, **_options: bool):
        assert host == "peer-a"
        budget = {"week_start": period, "used_usd": 6, "own_used_usd": 6, "budget_usd": 20, "account": "team"}
        return {"settings": {}, "payg_budget": {"claude": budget}}, None

    monkeypatch.setattr(config_access, "remote_snapshot", snapshot)
    if store:
        assert not config.payg_budget_status("claude").allowed


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_same_account_marks_peer_as_loading_until_fetched(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _same_account_peer(monkeypatch, store=True)
    page = screen_harness.page
    expect = playwright.async_api.expect
    release = asyncio.Event()

    store = screen_harness.observations
    original, interval, hosts = store.sources["settings"]

    async def delayed(host: str):
        await release.wait()
        return await original(host)

    store.register("settings", delayed, interval, hosts)
    await store.configure()
    store.request("budget")
    try:
        await page.goto(screen_harness.base_url + "/usage")
        team = page.locator('[data-payg-engine="claude"] .payg-host-row[data-payg-account="team"]')
        await expect(team.locator(".payg-share-note")).to_have_text([_LOADING_NOTE])
        await expect(team).to_contain_text(re.compile(r"120%\s*USD\s+12\s*/\s*10"))
        await expect(team).not_to_contain_text("確認不能")
        # pyfltr: allow-comment 取得中のpeer-aを、合算の行とは別の単独の行に重ねて出さない。
        await expect(page.locator('[data-payg-engine="claude"] .payg-host-row')).to_have_count(1)
        release.set()
        await expect(team.locator(".payg-share-note")).to_have_count(0)
        await expect(team).to_contain_text(re.compile(r"120%\s*USD\s+12\s*/\s*10"))
    finally:
        release.set()


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_same_account_stored_value_before_host_list_is_not_unconfirmed(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _same_account_peer(monkeypatch, store=True)
    page = screen_harness.page
    expect = playwright.async_api.expect
    release = asyncio.Event()

    await screen_harness.prepare_values()

    async def delayed(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        snapshot = await response.json()
        snapshot["payg_remote_hosts"] = []
        snapshot["remote_budgets"] = {}
        await route.fulfill(json=snapshot)

    await page.route("**/api/usage", delayed)
    try:
        await page.goto(screen_harness.base_url + "/usage")
        team = page.locator('[data-payg-engine="claude"] .payg-host-row[data-payg-account="team"]')
        await expect(team.locator("h6")).to_have_text("team（browser-test・peer-a）")
        await expect(team).to_contain_text(re.compile(r"120%\s*USD\s+12\s*/\s*10"))
        await expect(team.locator(".payg-share-note")).to_have_text([_LOADING_NOTE])
        await expect(team).not_to_contain_text("確認不能")
        assert not release.is_set()
    finally:
        release.set()


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_same_account_failure_without_value_is_not_loading(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _same_account_peer(monkeypatch, store=False)
    page = screen_harness.page
    expect = playwright.async_api.expect
    period = payg_budget.week_start_jst().isoformat()
    fetched_at = datetime.datetime.now(datetime.UTC).isoformat()

    # pyfltr: allow-comment アカウントだけを返し使用額を欠く応答で、同じアカウントと判別した後の失敗にする。
    async def without_spend(_host: str):
        budget = {"week_start": period, "budget_usd": 20, "account": "team"}
        return {"fetched_at": fetched_at, "payg_budget": {"claude": budget}}

    screen_harness.observations.register("settings", without_spend, 60, lambda: ("peer-a",))
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    team = page.locator('[data-payg-engine="claude"] .payg-host-row[data-payg-account="team"]')
    await expect(_status(page, "peer-a")).to_contain_text("取得できません", timeout=10_000)
    await expect(team.locator(".payg-share-note")).to_have_text(["peer-aの使用額を取得できないため、合計に含めていません。"])
    await expect(team).to_contain_text(re.compile(r"60%\s*USD\s+6\s*/\s*10"))
    await expect(team).not_to_contain_text("取得中")


@pytest.mark.asyncio(loop_scope="session")
async def test_weekly_payg_peer_answering_another_account_is_not_merged_by_stored_value(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _same_account_peer(monkeypatch, store=True)
    page = screen_harness.page
    expect = playwright.async_api.expect
    period = payg_budget.week_start_jst().isoformat()

    # pyfltr: allow-comment teamとして値を保存した後に、peer-aがアカウント名を空にして正常に応答する。
    def unassigned(host: str, **_options: bool):
        assert host == "peer-a"
        budget = {"week_start": period, "used_usd": 8, "own_used_usd": 8, "budget_usd": 20, "account": ""}
        return {"settings": {}, "payg_budget": {"claude": budget}}, None

    monkeypatch.setattr(config_access, "remote_snapshot", unassigned)
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    claude = page.locator('[data-payg-engine="claude"]')
    peer = _row(page, "claude", "peer-a")
    await expect(peer.locator("h6")).to_have_text("peer-a")
    await expect(peer).to_contain_text(re.compile(r"USD\s+8\s*/\s*20"))
    await expect(claude.locator(".payg-host-row")).to_have_count(2)
    # pyfltr: allow-comment 応答で外れたpeer-aの保存済みの値は、teamの合計にも残さない（自端末の6 USDだけ）。
    local = _row(page, "claude", "")
    await expect(local).to_contain_text(re.compile(r"60%\s*USD\s+6\s*/\s*10"))
    await expect(claude).not_to_contain_text(re.compile(r"USD\s+1[24]\s*/"))
