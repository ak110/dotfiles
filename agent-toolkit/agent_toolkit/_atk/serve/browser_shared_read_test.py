import asyncio
import copy
import pathlib
import urllib.parse
from typing import Any

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen
from agent_toolkit._atk.serve import runtime
from agent_toolkit._atk.serve.browser_read_turns_test import _app
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _hold_event_subscription,
    _hold_route,
    _pause_clock,
    _serve,
    _step_read_retry,
    _wait_async_condition,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_agents_keep_the_reason_and_the_kept_mark_until_the_host_is_read(browser, tmp_path, monkeypatch) -> None:
    waiting: dict[str, Any] = {"pending": True}
    failure: dict[str, Any] = {"error": "接続できません。"}
    stopped: dict[str, Any] = {"error": "atk serve自身の応答"}
    dropped: dict[str, Any] = {"error": "通信の中断"}
    answers = {"seen": {"roots": [{"id": "earlier", "status": "running", "engine": "codex", "children": []}]}, "new": failure}
    reads = {"seen": 0, "new": 0}

    async def listing(route: playwright.async_api.Route) -> None:
        host = urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query).get("host", [""])[0]
        if not host:
            await route.fulfill(json={"roots": []})
            return
        answer = answers[host]
        if answer is stopped:
            await route.fulfill(status=503, json=answer)
        elif answer is dropped:
            await route.abort()
        elif "error" in answer:
            await route.fulfill(status=502, headers={"X-Atk-Read-Failure": "temporary"}, json=answer)
        else:
            await route.fulfill(json=answer)
        reads[host] += 1

    async def answer_with(host: str, answer: dict[str, Any]) -> None:
        # 次の読み取りが届くまで待たないと、画面が前の応答を扱う前に確かめてしまう。 pyfltr: allow-comment(判断の理由)
        answers[host] = answer
        # 理由のない失敗は、画面へ渡す前に1回やり直す。 pyfltr: allow-comment(判断の理由)
        for _ in range(3 if answer in (stopped, dropped) else 2):
            before = reads[host]
            await page.evaluate(
                "host => document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'agents-list', host}}))",
                host,
            )
            while reads[host] == before:
                await asyncio.sleep(0.02)

    async with _serve(_app(tmp_path, monkeypatch), browser) as (_, page, port):
        await page.route("**/api/agents/hosts", lambda route: route.fulfill(json={"remote": ["seen", "new"]}))
        await page.route("**/api/agents/list*", listing)

        def section(host: str) -> playwright.async_api.Locator:
            return page.locator("#agents-hosts section").filter(has=page.get_by_role("heading", name=host))

        await page.goto(f"http://127.0.0.1:{port}/agents")
        row = section("seen").locator('[data-agent-id="earlier"]')
        await _expect(row).to_be_visible()
        reason = section("new").get_by_text("一覧を取得できません。 接続できません。")
        await _expect(reason).to_be_visible()
        retry = section("new").get_by_role("button", name="再取得")
        loading = section("new").get_by_role("progressbar", name="newのエージェント一覧を取得中")
        # 未読・理由のない失敗・理由つきの失敗の、続く2つの組を全部通す。 pyfltr: allow-comment(判断の理由)
        for answer, explained in (
            (waiting, True),
            (dropped, False),
            (waiting, False),
            (failure, True),
            (stopped, False),
            (failure, True),
            (waiting, True),
            (stopped, False),
            (waiting, False),
        ):
            await answer_with("new", answer)
            await _expect(reason).to_be_visible(visible=explained)
            await _expect(retry).to_be_visible(visible=explained)
            await _expect(loading).to_have_count(0 if explained else 1)
        polled = reads["new"]
        while reads["new"] == polled:
            await asyncio.sleep(0.02)
        await answer_with("new", {"roots": []})
        await _expect(section("new").get_by_text("稼働中の会話・委譲先はありません。")).to_be_visible()
        await _expect(retry).to_be_hidden()
        await _expect(loading).to_have_count(0)

        await _wait_async_condition(
            page,
            """async () => (await (await caches.open("atk-kept:/")).keys()).some(({url}) => url.includes("host=seen"))""",
        )
        answers["seen"] = waiting
        await page.reload()
        mark = section("seen").get_by_role("progressbar", name="エージェント一覧を取得中")
        await _expect(row).to_be_visible()
        await _expect(mark).to_be_visible()
        for answer in (waiting, stopped, waiting):
            await answer_with("seen", answer)
            await _expect(mark).to_be_visible()
        await answer_with("seen", failure)
        await _expect(section("seen").get_by_text("一覧を更新できません。 接続できません。")).to_be_visible()
        await _expect(mark).to_have_count(0)
        await answer_with("seen", waiting)
        await _expect(section("seen").get_by_text("一覧を更新できません。 接続できません。")).to_be_visible()
        await _expect(row).to_be_visible()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_each_host_waits_its_own_time_before_a_session_list_warning(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "READ_NOTICE_SEC", 8)
    page = screen_harness.page
    failing = ["alpha"]
    reads = 0

    async def listing(route: playwright.async_api.Route) -> None:
        nonlocal reads
        reads += 1
        response = await route.fetch()
        content = await response.json()
        content["warnings"] = [{"host": host, "reason": "模擬の中断", "retryable": "true"} for host in failing]
        content["sessions"].append({**content["sessions"][0], "path": f"/records/{reads}.jsonl"})
        await route.fulfill(response=response, json=content)

    async def shown(count: int) -> None:
        await _expect(page.locator(f'.session-item[data-path="/records/{count}.jsonl"]')).to_be_visible()

    await _pause_clock(page)
    await page.route("**/api/sessions/list", listing)
    banner = page.locator("#update-status")
    async with _hold_event_subscription(page, "/api/sessions/events"):
        await page.goto(screen_harness.base_url + "/sessions", wait_until="domcontentloaded")
        for count in range(1, 5):
            await _step_read_retry(page, lambda: reads, count=count)
            await shown(count)
        await _expect(banner).to_contain_text("alphaのセッション一覧を取得できません。")

        failing = ["alpha", "beta"]
        await _step_read_retry(page, lambda: reads, count=5)
        await shown(5)
        await _expect(banner).to_contain_text("alphaのセッション一覧を取得できません。")
        await _expect(banner).not_to_contain_text("beta")
        failing = ["beta"]
        # 回数もほかの端末から引き継がず、最初の間隔（1.5秒）でやり直す。 pyfltr: allow-comment(判断の理由)
        await page.clock.run_for(1_600)
        while reads < 6:
            await asyncio.sleep(0.02)
        await shown(6)
        await _expect(banner).not_to_contain_text("セッション一覧を取得できません。")
        await page.clock.run_for(8_000)
        await _expect(banner).to_contain_text("betaのセッション一覧を取得できません。")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_first_session_opens_when_only_the_queued_list_read_succeeds(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    subscribing, subscribe, listed, answer = (asyncio.Event() for _ in range(4))
    reads = 0

    async def listing(route: playwright.async_api.Route) -> None:
        nonlocal reads
        reads += 1
        if reads > 1:
            await route.continue_()
            return
        listed.set()
        await answer.wait()
        await route.fulfill(status=403, json={"error": "模擬の拒否"})

    async def subscription(route: playwright.async_api.Route) -> None:
        await _hold_route(route, started=subscribing, release=subscribe)

    await page.add_init_script("""document.addEventListener("atk-observation", ({detail}) => {
        if (detail.kind === "resync") setTimeout(() => { window.resynced = true; });
    });""")
    await page.route("**/api/sessions/events*", subscription)
    await page.route("**/api/sessions/list", listing)
    try:
        await page.goto(screen_harness.base_url + "/sessions", wait_until="domcontentloaded")
        await listed.wait()
        subscribe.set()
        await page.wait_for_function("window.resynced === true")
        assert reads == 1
    finally:
        subscribe.set()
        answer.set()
    await _expect(page.locator("#sessions .session-item").first).to_have_attribute("aria-current", "true")
    await _expect(page.locator("#detail .event").first).to_be_visible()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_temporary_settings_of_a_late_host_do_not_move_the_others(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path
) -> None:
    snapshot = config_screen.settings_snapshot(tmp_path)
    hosts = ["alpha", "beta", "gamma"]
    held = {host: asyncio.Event() for host in hosts}
    held["beta"].set()

    async def settings(route: playwright.async_api.Route) -> None:
        host = urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query).get("host", [""])[0]
        if host:
            await held[host].wait()
        await route.fulfill(json={**copy.deepcopy(snapshot), "hosts": hosts, "settings_state": "ready"})

    page = screen_harness.page
    await page.route("**/api/settings**", settings)
    try:
        await page.goto(screen_harness.base_url + "/settings")
        await page.get_by_role("navigation", name="設定の分類").get_by_text("一時指定", exact=True).click()
        rows = page.locator("[data-temporary-host]")
        await _expect(rows).to_have_count(2)
        await page.evaluate("""() => {
            const beta = document.querySelector('[data-temporary-host="beta"]');
            beta.open = true;
            getSelection().selectAllChildren(beta.querySelector("label"));
            window.moved = 0;
            new MutationObserver(records => {
              for (const {addedNodes, removedNodes} of records) {
                if ([...addedNodes, ...removedNodes].includes(beta)) window.moved += 1;
              }
            }).observe(beta.parentElement, {childList: true});
        }""")
        selected = await page.evaluate("getSelection().toString()")
        assert selected
        for host, order in (("alpha", ["", "alpha", "beta"]), ("gamma", ["", "alpha", "beta", "gamma"])):
            held[host].set()
            await _expect(rows).to_have_count(len(order))
            assert await rows.evaluate_all("rows => rows.map(row => row.dataset.temporaryHost)") == order
        hosts.remove("alpha")
        await page.evaluate(
            "document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'settings', host: ''}}))"
        )
        await _expect(rows).to_have_count(3)
        assert await rows.evaluate_all("rows => rows.map(row => row.dataset.temporaryHost)") == ["", "beta", "gamma"]
        assert await page.evaluate("[window.moved, getSelection().toString()]") == [0, selected]
    finally:
        for event in held.values():
            event.set()
