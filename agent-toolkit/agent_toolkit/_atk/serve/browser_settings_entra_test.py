from typing import Any

import playwright.async_api
import pytest

from agent_toolkit._atk.serve.browser_settings_test import _open_setting, isolate_observation_refresh  # noqa: F401
from agent_toolkit._testing.serve_browser_harness_support import _screen_harness_fixture, _ScreenHarness  # noqa: F401
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_entra_card_shows_what_to_do_in_each_state(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()
    redirect = "https://atk.example.com/api/entra/oauth/callback"
    status: dict[str, Any] = {"configured": False, "connected": False, "saved": False, "redirect_uri": redirect}

    async def respond(route: playwright.async_api.Route) -> None:
        await route.fulfill(json=status)

    async def refuse(route: playwright.async_api.Route) -> None:
        await route.fulfill(status=400, json={"error": "証明書のファイルを読めません: /home/me/atk.pem"})

    await page.route("**/api/entra/status", respond)
    await page.route("**/api/entra/oauth/start", refuse)
    await page.goto(screen_harness.base_url + "/settings?group=integrations")
    card = page.locator("#settings-entra-oauth")
    current = card.locator(".settings-current-values")
    await _expect(current).to_have_text("未設定")
    await _open_setting(card)
    shown = card.locator("#settings-entra-status")
    login = card.get_by_role("button", name="ログイン", exact=True)
    await _expect(shown).not_to_contain_text(redirect)
    await _expect(login).to_be_disabled()
    ready = {"configured": True, "connected": True, "saved": True, "address": "me@example.com", "last": None}
    unset = dict(status)
    status.update(ready)
    await page.evaluate("() => window.dispatchEvent(new Event('focus'))")
    await _expect(current).to_have_text("ログイン中")
    await _expect(shown.get_by_role("link", name="http://localhost")).to_be_visible()
    await _expect(card.get_by_role("button", name="ログインし直す")).to_be_disabled()
    status.clear()
    status.update(unset)
    await shown.get_by_role("link", name="http://localhost").click()
    await _expect(current).to_have_text("未設定")
    if not await shown.is_visible():
        await _open_setting(card)
    await _expect(shown).to_contain_text(redirect)
    await _expect(login).to_be_disabled()
    await _expect(card.get_by_role("button", name="ログアウト")).to_be_hidden()

    async def show(**changes: Any) -> None:
        status.update(changes)
        await page.evaluate("() => window.dispatchEvent(new Event('focus'))")

    await show(configured=True)
    await _expect(current).to_have_text("未ログイン")
    await login.click()
    await _expect(card.get_by_role("alert")).to_contain_text("/home/me/atk.pem")
    await _expect(login).to_be_enabled()

    await show(connected=True, saved=True, address="me@example.com", last={"at": 1798300000, "error": None})
    await _expect(current).to_have_text("ログイン中")
    await _expect(shown).to_contain_text("me@example.com")
    await _expect(card.get_by_role("button", name="ログアウト")).to_be_visible()

    await show(last={"at": 1798300000, "error": "Microsoft Graphが断りました（HTTP 503）。"})
    await _expect(current).to_have_text("送受信に失敗")
    await _expect(shown).to_contain_text("HTTP 503")

    await show(connected=False)
    await _expect(current).to_have_text("要再ログイン")
    await _expect(shown).to_contain_text(redirect)
    await _expect(card.get_by_role("button", name="ログインし直す")).to_be_enabled()
