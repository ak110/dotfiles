import playwright.async_api
import pytest

from agent_toolkit._atk.serve.browser_settings_test import _open_setting, isolate_observation_refresh  # noqa: F401
from agent_toolkit._testing.serve_browser_harness_support import _screen_harness_fixture, _ScreenHarness  # noqa: F401
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect


async def _redraw(page: playwright.async_api.Page) -> None:
    async with page.expect_response("**/api/settings") as again:
        await page.evaluate(
            """() => document.dispatchEvent(new CustomEvent("atk-observation", {detail: {kind: "settings", host: ""}}))"""
        )
    await (await again.value).finished()
    await page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_connection_status_is_read_only_when_it_is_shown_or_may_have_changed(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()
    reads: list[str] = []
    page.on("request", lambda request: reads.append(request.url) if request.url.endswith("/api/glatasks/status") else None)
    async with page.expect_response("**/api/settings"):
        await page.goto(screen_harness.base_url + "/plans")
    await page.locator('[data-setting="glatasks_url"]').wait_for(state="attached")
    await _redraw(page)
    assert not reads

    await page.locator('nav.app-nav a[href$="/settings"]').first.evaluate("link => link.click()")
    current = page.locator("#settings-glatasks-oauth .settings-current-values")
    await _expect(current).to_have_text("未設定")
    await _redraw(page)
    assert len(reads) == 1

    await page.locator('[data-group="integrations"]').click()
    row = page.locator('[data-setting="glatasks_url"]')
    await _open_setting(row)
    await row.locator("input").first.fill("https://tasks.example.com")
    await row.get_by_role("button", name="保存", exact=True).click()
    await _expect(current).to_have_text("未連携")
    assert len(reads) == 2


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_late_connection_status_does_not_replace_a_newer_one(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()
    held: list[playwright.async_api.Route] = []

    async def respond(route: playwright.async_api.Route) -> None:
        if held:
            await route.fulfill(json={"url": "https://new.example.com", "connected": False})
        else:
            held.append(route)

    await page.route("**/api/glatasks/status", respond)
    async with page.expect_request("**/api/glatasks/status"):
        await page.goto(screen_harness.base_url + "/settings?group=integrations")
    current = page.locator("#settings-glatasks-oauth .settings-current-values")
    await page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
    await _expect(current).to_have_text("未連携")
    url = "https://old.example.com"
    async with page.expect_response("**/api/glatasks/status") as late:
        await held[0].fulfill(json={"url": url, "connected": True, "url_matches": True, "auth_url": url})
    await (await late.value).finished()
    await page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    await _expect(current).to_have_text("未連携")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_disconnecting_keeps_focus_and_reconnecting_elsewhere_clears_the_result(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()
    url = "https://tasks.example.com"
    connected = True

    async def status(route: playwright.async_api.Route) -> None:
        await route.fulfill(json={"url": url, "connected": connected, "url_matches": connected, "auth_url": url})

    async def disconnect(route: playwright.async_api.Route) -> None:
        nonlocal connected
        connected = False
        await route.fulfill(json={})

    await page.route("**/api/glatasks/status", status)
    await page.route("**/api/glatasks/oauth/disconnect", disconnect)
    await page.goto(screen_harness.base_url + "/settings?group=integrations")
    card = page.locator("#settings-glatasks-oauth")
    current = card.locator(".settings-current-values")
    await _expect(current).to_have_text("連携済み")
    await _open_setting(card)
    await card.get_by_role("button", name="連携を解除").press("Enter")
    await _expect(current).to_have_text("未連携")
    await _expect(card.locator("summary")).to_be_focused()
    message = page.locator("#settings-glatasks-message")
    await _expect(message).to_have_text("GLATasksとの連携を解除しました。")

    connected = True
    await page.evaluate("() => window.dispatchEvent(new Event('focus'))")
    await _expect(current).to_have_text("連携済み")
    await _expect(message).to_be_hidden()
