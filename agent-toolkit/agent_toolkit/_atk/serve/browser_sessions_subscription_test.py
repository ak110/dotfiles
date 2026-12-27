import asyncio
import functools

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _hold_route,
    _observe_screen_requests,
    _wait_screen_requests_consumed,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_initial_resync_preserves_earlier_selection_and_scroll(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await _observe_screen_requests(page)
    subscription_started = asyncio.Event()
    subscription_release = asyncio.Event()
    first_started = asyncio.Event()
    first_release = asyncio.Event()
    second_started = asyncio.Event()
    second_release = asyncio.Event()
    calls = 0

    async def held_list(route: playwright.async_api.Route) -> None:
        nonlocal calls
        calls += 1
        response = await route.fetch()
        if calls == 1:
            first_started.set()
            await first_release.wait()
        elif calls == 2:
            second_started.set()
            await second_release.wait()
        await route.fulfill(response=response)

    await page.route(
        "**/api/sessions/events",
        functools.partial(_hold_route, started=subscription_started, release=subscription_release),
    )
    await page.route("**/api/sessions/list", held_list)
    try:
        await page.goto(screen_harness.base_url + "/sessions", wait_until="domcontentloaded")
        await first_started.wait()
        subscription_release.set()
        await page.wait_for_function("window.__screenRequests.subscribed['/api/sessions/events'] > 0")
        first_release.set()
        await second_started.wait()
        await page.locator("#sessions .session-item").last.click()
        await page.locator("#detail .event").first.wait_for(state="visible")
        # 費用が後から届くと行が折り返し、読んでいる位置を保つために送り位置も変わる。 pyfltr: allow-comment(判断の理由)
        await playwright.async_api.expect(page.locator("#detail-usage")).not_to_contain_text("算出中")
        selected_url = page.url

        await page.add_style_tag(content="#detail .event { min-height: 1000px; }")
        main = page.locator("#screen-sessions main")
        await main.evaluate("element => { element.scrollTop = 240; }")
        assert await measure(main, "element => element.scrollTop") == 240
        second_release.set()
        await page.wait_for_function("window.__screenRequests.pending === 0")
        await page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        assert page.url == selected_url
        assert await measure(main, "element => element.scrollTop") == 240
    finally:
        subscription_release.set()
        first_release.set()
        second_release.set()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_late_subscription_resynchronizes_the_initial_session_list(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    started = asyncio.Event()
    release = asyncio.Event()
    hold_subscription = functools.partial(_hold_route, started=started, release=release)
    await page.route("**/api/sessions/events", hold_subscription)
    try:
        async with page.expect_response("**/api/sessions/list") as initial:
            await page.goto(screen_harness.base_url + "/sessions", wait_until="domcontentloaded")
        payload = await (await initial.value).json()
        await started.wait()
        await playwright.async_api.expect(page.locator("#sessions .session-item")).to_have_count(2)

        additional = {**payload["sessions"][0], "session_id": "late-session", "path": "late-session.jsonl"}
        latest = {**payload, "sessions": [*payload["sessions"], additional]}

        async def updated_list(route: playwright.async_api.Route) -> None:
            await route.fulfill(json=latest)

        await page.route("**/api/sessions/list", updated_list)
        release.set()
        await playwright.async_api.expect(page.locator("#sessions .session-item")).to_have_count(3)
    finally:
        release.set()


@pytest.mark.asyncio(loop_scope="session")
async def test_observation_waits_for_registered_subscription(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    subscribe = serve_sessions.subscribe

    async def held_subscription(state: serve_sessions.SessionsState) -> asyncio.Queue[str]:
        started.set()
        await release.wait()
        return await subscribe(state)

    monkeypatch.setattr(serve_sessions, "subscribe", held_subscription)
    page = screen_harness.page
    await _observe_screen_requests(page)
    await page.goto(screen_harness.base_url + "/sessions", wait_until="domcontentloaded")
    await started.wait()
    await page.wait_for_function(
        "window.__screenRequests.opened['/api/sessions/events'] > 0 && window.__screenRequests.pending === 0"
    )
    waiting = asyncio.create_task(_wait_screen_requests_consumed(page, ("/api/sessions/events",)))
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(waiting), timeout=0.1)
    finally:
        release.set()
        await waiting
    assert screen_harness.sessions_context.state.subscribers
