import re
from urllib.parse import parse_qs, urlparse

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen, usage_refresh
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import payg_budget
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser, pytest.mark.asyncio(loop_scope="session")]


@routed_responses
@pytest.mark.parametrize(
    ("engine", "width", "failure"),
    [
        ("Claude", 320, "conflict"),
        ("Codex", 1440, "conflict"),
        ("Claude", 320, "local"),
        ("Codex", 320, "remote"),
    ],
)
async def test_weekly_budget_retry_keeps_draft_without_resending_saved_hosts(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, engine: str, width: int, failure: str
) -> None:
    key = f"{engine.lower()}_payg_weekly_budget_usd"
    host = "fixture-peer"
    last_host = "fixture-tail"
    config_screen.update_settings({"action": "set", "key": key, "value": "20"})
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {})
    monkeypatch.setattr(config_access, "remote_hosts", lambda: (host, last_host) if failure == "conflict" else (host,))

    def unexpected_remote(_host: str, **_options: bool) -> None:
        raise AssertionError("設定の遠隔応答はブラウザーのフィクスチャで置き換える")

    monkeypatch.setattr(config_access, "remote_snapshot", unexpected_remote)
    remote_value = "30"
    last_value = "45"
    denied = False
    posts: list[tuple[str, str, str]] = []
    page = screen_harness.page
    expect = playwright.async_api.expect

    async def settings(route: playwright.async_api.Route) -> None:
        nonlocal denied, remote_value, last_value
        request = route.request
        params = parse_qs(urlparse(request.url).query)
        target = params.get("host", [""])[0]
        if request.method == "POST":
            payload = request.post_data_json
            assert isinstance(payload, dict)
            assert payload["key"] == key
            posts.append((target, payload["value"], payload["expected"]))
            if not denied and target == ("" if failure == "local" else host):
                denied = True
                if failure == "conflict":
                    remote_value = "50"
                    await route.fulfill(status=409, json={"error": "別の操作で設定が変わりました。"})
                else:
                    await route.fulfill(status=403, json={"error": "保存を許可されていません。"})
                return
            if target == host:
                remote_value = payload["value"]
                await route.fulfill(json={})
                return
            if target == last_host:
                last_value = payload["value"]
                await route.fulfill(json={})
                return
        elif target == last_host:
            await route.fulfill(
                json={"settings_state": "ready", "settings": {key: {"saved": last_value, "effective": last_value}}}
            )
            return
        elif target == host:
            if failure == "conflict" and denied and remote_value == "50" and "retry" not in params:
                await route.fulfill(status=503, json={"error": "端末に接続できません。"})
                return
            await route.fulfill(
                json={
                    "settings_state": "ready",
                    "settings": {key: {"saved": remote_value, "effective": remote_value}},
                }
            )
            return
        await route.continue_()

    await page.route(re.compile(r"/api/settings(?:\?|$)"), settings)
    await page.set_viewport_size({"width": width, "height": 225 if width == 320 else 900})
    await page.goto(screen_harness.base_url + "/settings?group=usage")
    row = page.locator(f'#settings-group-connections [data-setting="{key}"]')
    await row.locator("summary").click()
    local = row.get_by_label("browser-test", exact=True)
    peer = row.get_by_label(host, exact=True)
    save = row.get_by_role("button", name="保存", exact=True)
    await expect(local).to_have_value("20")
    await expect(peer).to_have_value("30")
    await local.fill("25")
    await peer.fill("60")
    if failure == "conflict":
        last = row.get_by_label(last_host, exact=True)
        await expect(last).to_have_value("45")
        await last.fill("70")
    await save.press("Enter")
    error = row.get_by_role("alert")
    message = "別の操作で設定が変わりました。" if failure == "conflict" else "保存を許可されていません。"
    await expect(error).to_have_text(message)
    await expect(peer).to_have_value("60")
    await expect(local).to_have_value("25")
    if failure == "conflict":
        retry = page.locator("#settings-group-connections").get_by_role("button", name=f"{host}の設定を再取得", exact=True)
        await retry.click()
        await expect(retry).to_have_count(0)
        await expect(peer).to_have_value("60")
    await expect(row.locator("[data-saving]")).to_have_count(0)
    await save.click()
    await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(error).to_have_count(0)
    assert posts.count(("", "25", "20")) == (2 if failure == "local" else 1)
    expected_remote = [(host, "60", "30")]
    if failure != "local":
        expected_remote.append((host, "60", "50" if failure == "conflict" else "30"))
    assert [post for post in posts if post[0] == host] == expected_remote
    if failure == "conflict":
        assert [post for post in posts if post[0] == last_host] == [(last_host, "70", "45")]
        assert last_value == "70"
    assert len(posts) == (4 if failure == "conflict" else 3) and remote_value == "60"
    assert config_screen.saved_setting_value(key) == "25"


async def test_settings_weekly_budgets_change_the_read_only_usage(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_screen.update_settings({"action": "set", "key": "gemini_payg_api_key", "value": "dummy-browser"})
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {})
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda *_args, **_kwargs: 5)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    await screen_harness.prepare_values()
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_role("button", name="接続・利用枠", exact=True).click()
    for engine in ("claude", "codex", "gemini"):
        for suffix, value in (("account", "team"), ("weekly_budget_usd", "20")):
            key = f"{engine}_payg_{suffix}"
            row = page.locator(f'#settings-group-connections [data-setting="{key}"]')
            await row.locator("summary").click()
            await row.get_by_label("browser-test", exact=True).fill(value)
            await row.get_by_role("button", name="保存", exact=True).click()
            await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
            assert config_screen.saved_setting_value(key) == value
    await page.locator(".app-nav:visible").get_by_role("link", name="利用枠", exact=True).click()
    for engine in ("claude", "codex", "gemini"):
        card = page.locator(f'[data-payg-engine="{engine}"]')
        await expect(card.get_by_role("progressbar")).to_have_attribute("value", "25")
        await expect(card.get_by_role("button")).to_have_count(0)
