import asyncio
import json
import pathlib
import re
import typing

import playwright.async_api
import pytest
import quart

from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import runtime as serve_runtime
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import state as serve_state
from agent_toolkit._atk.serve.notice_queue import NoticeQueue
from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _BrowserHarness,
    _screen_harness_fixture,
    _ScreenHarness,
    _write_entries,
)
from agent_toolkit._testing.serve_browser_shell_support import _open_screen, _request_count
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _browser_fixture,
    _observe_screen_requests,
    _pause_clock,
    _serve,
    _wait_connected,
    _wait_screen_requests_consumed,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]

_NEW_ENTRY = "20261227-170855-900.md"


@pytest.mark.asyncio(loop_scope="session")
async def test_slow_reads_leave_connections_for_the_visible_list(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    release, all_held = asyncio.Event(), asyncio.Event()
    held = 0

    async def hold(*_args: object, **_kwargs: object) -> list[typing.Any]:
        nonlocal held
        held += 1
        if held == 3:
            all_held.set()
        await release.wait()
        return []

    await _open_screen(screen_harness, "wi")
    await _wait_screen_requests_consumed(page, ("wi", "plans", "sessions"))
    assert _request_count(screen_harness, "/api/updates") == 1
    # 送り終えていない読み取りが接続を使うよう、ブラウザーでなくサーバーの側で保留する。 pyfltr: allow-comment(外部制約)
    monkeypatch.setattr(serve_plans, "search_entries", hold)
    try:
        await page.evaluate(
            "() => { window.slow = [1, 2, 3].map(index => fetch(`/api/review-records/search?q=${index}`).then(r => r.text())); }"
        )
        await all_held.wait()
        before = await page.evaluate("window.__screenRequests.completed['/api/entries']")
        await page.locator("#refresh-button").click()
        await page.wait_for_function("count => window.__screenRequests.completed['/api/entries'] > count", arg=before)
        assert held == 3
    finally:
        release.set()
    await page.evaluate("Promise.all(window.slow).then(() => true)")


@pytest.mark.asyncio(loop_scope="session")
async def test_a_failing_kind_warns_only_its_screen_and_recovers(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    expect = playwright.async_api.expect
    monkeypatch.setattr(serve_runtime, "SUBSCRIBE_RETRY_SEC", 0.05)
    monkeypatch.setattr(serve_runtime, "SUBSCRIBE_RETRY_MAX_SEC", 0.05)
    monkeypatch.setattr(serve_runtime, "READ_NOTICE_SEC", 0.2)
    subscribe = serve_sessions.subscribe
    broken = True

    async def subscribe_later(state: serve_sessions.SessionsState) -> NoticeQueue:
        if broken:
            raise OSError("登録できない")
        return await subscribe(state)

    monkeypatch.setattr(serve_sessions, "subscribe", subscribe_later)
    page = screen_harness.page
    await _open_screen(screen_harness, "wi")
    await _wait_screen_requests_consumed(page, ("wi", "plans"))
    await screen_harness.notify_file_update("# 更新後\n\n本文-更新後\n")
    status = page.locator("#update-status")
    await expect(status).to_be_hidden()
    navigation = page.get_by_role("navigation", name="画面")
    await navigation.get_by_role("link", name="レビューの記録").click()
    await expect(page.locator("#preview")).to_contain_text("本文-更新後")
    await expect(status).to_be_hidden()

    await navigation.get_by_role("link", name="セッション").click()
    await expect(status).to_contain_text("サーバーの中で更新情報を取得できません。")
    await expect(status).to_contain_text("自動でやり直しています。")
    await expect(status).not_to_contain_text("動いているか")
    await navigation.get_by_role("link", name="レビューの記録").click()
    await expect(status).to_be_hidden()
    await navigation.get_by_role("link", name="セッション").click()
    await expect(status).to_be_visible()

    added = screen_harness.root.parent / "claude" / "projects" / "-home-aki-late" / "late.jsonl"
    added.parent.mkdir(parents=True)
    added.write_text(
        json.dumps({"type": "user", "timestamp": "2026-09-05T00:00:00Z", "message": {"content": "失敗中の追加"}}) + "\n",
        encoding="utf-8",
    )
    broken = False
    await expect(status).to_be_hidden()
    await expect(page.locator("#sessions .session-item")).to_have_count(3)
    assert _request_count(screen_harness, "/api/updates") == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_a_failing_handler_does_not_stop_other_tabs(browser_harness: _BrowserHarness) -> None:
    first = browser_harness.page
    await first.goto(browser_harness.base_url + "/")
    await _wait_connected(first)
    second = await browser_harness.context.new_page()
    try:
        await second.goto(browser_harness.base_url + "/")
        await _wait_connected(second)
        await first.evaluate(
            """async () => {
              const {connectEvents} = await import('/static/common.js');
              await new Promise(resolve => connectEvents('wi', {
                subscribed: resolve,
                changed: () => { window.failed = true; throw new Error('画面の処理の失敗'); },
              }));
            }"""
        )
        wi_entry_files.write_uwi(browser_harness.root, _NEW_ENTRY, state="inbox")
        browser_harness.current_state.publish()
        await first.wait_for_function("window.failed")
        await playwright.async_api.expect(second.locator(f'.entry-select[data-key="{_NEW_ENTRY}"]')).to_be_visible()
    finally:
        await second.close()


@pytest.mark.asyncio(loop_scope="session")
async def test_overlapping_recoveries_reconnect_once(browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(serve_runtime, "SSE_HEARTBEAT_SEC", 0.2)
    page = browser_harness.page
    await page.add_init_script(
        """const Source = window.EventSource;
        window.EventSource = class extends Source {
          constructor(...args) { super(...args); (window.sources ??= []).push(this); }
        };"""
    )
    await _observe_screen_requests(page)
    await page.goto(browser_harness.base_url + "/")
    await _wait_connected(page)
    await _wait_screen_requests_consumed(page, ("wi", "plans", "sessions"))
    before = await page.evaluate("sources.length")
    await page.evaluate(
        """() => {
          window.beats = window.__screenRequests.heartbeats['/api/updates'] || 0;
          sources.at(-1).dispatchEvent(new Event('error'));
          document.dispatchEvent(new Event('visibilitychange'));
          document.dispatchEvent(new CustomEvent('atk-connections-lost'));
        }"""
    )
    await page.wait_for_function(
        "count => sources.length > count && sources.at(-1).readyState === EventSource.OPEN", arg=before
    )
    # 切断後のやり直し（1.5秒）が残っていれば、この間にもう1本つなぐ。 pyfltr: allow-comment(判断の理由)
    await page.wait_for_function("window.__screenRequests.heartbeats['/api/updates'] >= window.beats + 10")
    assert await page.evaluate("sources.length") == before + 1
    wi_entry_files.write_uwi(browser_harness.root, _NEW_ENTRY, state="inbox")
    browser_harness.current_state.publish()
    await playwright.async_api.expect(page.locator(f'.entry-select[data-key="{_NEW_ENTRY}"]')).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_pressed_retry_shows_progress_until_the_result(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    expect = playwright.async_api.expect
    monkeypatch.setattr(serve_runtime, "SUBSCRIBE_RETRY_SEC", 0.05)
    monkeypatch.setattr(serve_runtime, "SUBSCRIBE_RETRY_MAX_SEC", 0.05)
    monkeypatch.setattr(serve_runtime, "READ_NOTICE_SEC", 0.2)
    subscribe = serve_sessions.subscribe
    allowed, attempted = asyncio.Event(), asyncio.Event()
    allowed.set()
    broken = True

    async def controlled(state: serve_sessions.SessionsState) -> NoticeQueue:
        attempted.set()
        await allowed.wait()
        if broken:
            raise OSError("登録できない")
        return await subscribe(state)

    monkeypatch.setattr(serve_sessions, "subscribe", controlled)
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    status = page.locator("#update-status")
    retry = status.get_by_role("button", name="再取得")
    await expect(retry).to_be_visible()
    # 一覧の最初の応答が届いた時にも、案内の文は1回書き換わる。 pyfltr: allow-comment(判断の理由)
    await expect(status).to_contain_text("表示は最新でないことがあります。")
    await page.evaluate(
        """() => {
          window.rewritten = 0;
          const advice = document.querySelector("[data-update-advice]");
          new MutationObserver(records => { window.rewritten += records.length; }).observe(advice, {childList: true});
        }"""
    )

    allowed.clear()
    await retry.focus()
    await retry.press("Enter")
    await expect(retry).to_have_attribute("aria-busy", "true")
    await expect(status.get_by_role("status")).to_contain_text("再取得しています。")
    allowed.set()
    await expect(retry).not_to_have_attribute("aria-busy", "true", timeout=15_000)
    await expect(status).to_contain_text("サーバーの中で更新情報を取得できません。")
    await expect(retry).to_be_focused()
    assert await page.evaluate("window.rewritten") == 0

    allowed.clear()
    attempted.clear()
    await attempted.wait()
    await retry.press("Enter")
    await expect(retry).to_have_attribute("aria-busy", "true")
    broken = False
    allowed.set()
    await expect(status).to_be_hidden()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_pressed_retry_shows_progress_while_disconnected(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    expect = playwright.async_api.expect
    monkeypatch.setattr(serve_runtime, "READ_NOTICE_SEC", 0.2)
    page = browser_harness.page
    await page.route("**/api/updates", lambda route: route.abort())
    await page.goto(browser_harness.base_url + "/")
    status = page.locator("#update-status")
    retry = status.get_by_role("button", name="再取得")
    await expect(status).to_contain_text("更新情報を取得できません。")
    await expect(status).to_contain_text("動いているか確かめてください。")
    await retry.click()
    await expect(retry).to_have_attribute("aria-busy", "true")
    await expect(retry).not_to_have_attribute("aria-busy", "true", timeout=15_000)
    await expect(status).to_be_visible()
    await page.unroute("**/api/updates")
    await expect(status).to_be_hidden(timeout=15_000)


async def _wait_ready_again(page: playwright.async_api.Page, retry: playwright.async_api.Locator) -> int:
    elapsed = 0
    while await retry.get_attribute("aria-busy"):
        await page.clock.run_for(100)
        elapsed += 100
        await asyncio.sleep(0.02)
    return elapsed


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="失敗と無応答の後の再取得と回復を、実サーバーとブラウザーで続けて確かめる。")
@pytest.mark.parametrize("screen", ["wi", "usage", "process-loop"])
@pytest.mark.asyncio(loop_scope="session")
async def test_pressed_retry_is_visible_and_pressable_again(screen_harness: _ScreenHarness, screen: str) -> None:
    expect = playwright.async_api.expect
    page = screen_harness.page
    answering, arrived, release = "failure", asyncio.Event(), asyncio.Event()

    async def respond(route: playwright.async_api.Route) -> None:
        answer = answering
        arrived.set()
        if answer == "nothing":
            await release.wait()
        if answer == "content":
            await route.continue_()
        else:
            await route.fulfill(status=503, json={"error": "一時失敗"})

    await page.route(re.compile(r"/api/(entries|usage|process-loop)"), respond)
    await _pause_clock(page)
    try:
        await page.goto(screen_harness.base_url + ("/" if screen == "wi" else f"/{screen}"))
        status = page.locator("#update-status")
        retry = status.get_by_role("button", name="再取得")
        while not await retry.is_visible():
            await page.clock.run_for(100)
            await asyncio.sleep(0.02)
        message = await status.locator("[data-update-message]").inner_text()

        await retry.press("Enter")
        await page.clock.run_for(900)
        await expect(retry).to_have_attribute("aria-busy", "true")
        await expect(status).to_contain_text(message)
        assert await _wait_ready_again(page, retry) <= 9_200
        await expect(retry).to_be_focused()

        answering = "nothing"
        arrived.clear()
        await retry.press("Enter")
        assert await _wait_ready_again(page, retry) <= 10_100
        await expect(status).to_be_visible()
        while not arrived.is_set():
            await page.clock.run_for(100)
            await asyncio.sleep(0.02)

        # 答えない要求を残したまま、押し直しだけで回復することを見る。 pyfltr: allow-comment(判断の理由)
        answering = "content"
        await retry.press("Enter")
        while await status.is_visible():
            await page.clock.run_for(100)
            await asyncio.sleep(0.02)
    finally:
        release.set()


@pytest.mark.cpu_limit(2.0, reason="暗号化した通信で、無応答の間の3回の再取得と、その後の回復を続けて確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_repeated_retries_leave_connections_when_encrypted(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path
) -> None:
    expect = playwright.async_api.expect
    _write_entries(tmp_path)
    state = serve_state.ServeState(tmp_path)
    app = _browser_app(tmp_path, tmp_path / "plans", current_state=state)
    answering, arrived, release, saving = "failure", asyncio.Event(), asyncio.Event(), asyncio.Event()

    @app.before_request
    async def respond() -> quart.Response | None:
        path = quart.request.path
        if not path.startswith("/api/") or path in ("/api/updates", "/api/shell", "/api/timings"):
            return None
        if answering == "failure":
            return quart.Response('{"error": "一時失敗"}', status=503, content_type="application/json")
        if answering == "nothing":
            # どの読み取りが先に接続を使うかは決まらない。残りは、答えのない2本が終わるまで送られない。 pyfltr: allow-comment(判断の理由)
            arrived.set()
            await release.wait()
        return None

    @app.post("/pending-save")
    async def save() -> str:
        saving.set()
        await release.wait()
        return "保存した"

    async with _serve(app, browser) as (_, page, port):
        try:
            await _pause_clock(page)
            await page.goto(f"http://127.0.0.1:{port}/")
            status = page.locator("#update-status")
            retry = status.get_by_role("button", name="再取得")
            while not await retry.is_visible():
                await page.clock.run_for(100)
                await asyncio.sleep(0.02)
            await page.evaluate("() => { window.saved = fetch('/pending-save', {method: 'POST'}).then(r => r.text()); }")
            await saving.wait()

            answering = "nothing"
            for _attempt in range(3):
                await retry.press("Enter")
                await arrived.wait()
                arrived.clear()
                assert await _wait_ready_again(page, retry) <= 10_100

            # 答えない要求を残したまま、押し直しだけで回復することを見る。 pyfltr: allow-comment(判断の理由)
            answering = "content"
            await retry.press("Enter")
            while await status.is_visible():
                await page.clock.run_for(100)
                await asyncio.sleep(0.02)
            wi_entry_files.write_uwi(tmp_path, _NEW_ENTRY, state="inbox")
            state.publish()
            await expect(page.locator(f'.entry-select[data-key="{_NEW_ENTRY}"]')).to_be_visible()
        finally:
            release.set()
        assert await page.evaluate("window.saved") == "保存した"
