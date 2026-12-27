import asyncio
import functools
import re
import typing
import urllib.parse

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import runtime as serve_runtime
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measured_box
from agent_toolkit._testing.serve_browser_shell_support import (
    _SCREEN_LISTS,
    _open_screen,
    _request_count,
    _resynchronize_visible,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _AnsweredClock,
    _browser_fixture,
    _hold_event_subscription,
    _hold_route,
    _observe_screen_requests,
    _UnansweredReads,
    _wait_async_condition,
    _wait_connected,
    _wait_read_retry,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.cpu_limit(1.5, reason="実Chromiumの2タブでHTTP接続の共有と購読の引き継ぎを確認する")
@pytest.mark.asyncio(loop_scope="session")
async def test_browser_tabs_share_event_streams_and_transfer_ownership(screen_harness: _ScreenHarness) -> None:
    first = screen_harness.page
    context = first.context
    await _open_screen(screen_harness, "wi")
    await _wait_async_condition(
        first,
        "async () => (await navigator.locks.query()).held.some(lock => lock.name === 'atk serve updates: /api/updates')",
    )
    opened_streams = 0
    transferred = asyncio.Event()
    second = await context.new_page()

    def observe(request: playwright.async_api.Request) -> None:
        nonlocal opened_streams
        if urllib.parse.urlsplit(request.url).path == "/api/updates" and request.frame.page is second:
            opened_streams += 1
            transferred.set()

    context.on("request", observe)
    try:
        await second.goto(screen_harness.base_url + "/?filename=awi.md")
        await playwright.async_api.expect(second.locator("#detail-filename")).to_have_text("awi.md")
        await _wait_connected(second)
        assert opened_streams == 0
        assert _request_count(screen_harness, "/api/updates") == 1
        await first.close()
        await transferred.wait()
        await _wait_connected(second)
        assert opened_streams == 1
    finally:
        await second.close()


@pytest.mark.plain_transport("Service Workerを使えないhttpのアドレスで開く。暗号化すると、画面の代わりに案内が出る")
@pytest.mark.asyncio(loop_scope="session")
async def test_browser_tabs_can_open_work_item_links_on_plain_http(screen_harness: _ScreenHarness) -> None:
    first = screen_harness.page
    base = screen_harness.base_url.replace("127.0.0.1", "0.0.0.0")
    expect = playwright.async_api.expect
    await first.goto(base + "/")
    assert await first.evaluate("window.isSecureContext") is False
    await _wait_connected(first)
    await first.locator("#preview h1").wait_for(state="attached")
    await expect(first.locator("#preview")).to_contain_text("本文-初回")
    await first.locator("#detail .event-kind").first.wait_for(state="attached")
    second = await first.context.new_page()
    try:
        await second.goto(base + "/?filename=awi.md")
        await expect(second.locator("#detail-filename")).to_have_text("awi.md")
        await _wait_connected(second)
    finally:
        await second.close()


@routed_responses
@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "初期接続または初期取得を保留している間は測定へ進まず、解放後の可視化更新を検証できる。実ブラウザ"
        "ーの観測とトレース回収が必要（CPU最大実測0.600秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("delayed_path", ["/api/updates", "/api/entries"])
async def test_initial_screen_acquisition_is_consumed_before_observation(
    screen_harness: _ScreenHarness,
    delayed_path: str,
) -> None:
    page = screen_harness.page
    started = asyncio.Event()
    release = asyncio.Event()

    async def delay_first(route: playwright.async_api.Route) -> None:
        if started.is_set():
            await route.continue_()
        else:
            await _hold_route(route, started=started, release=release)

    await page.route(lambda url: urllib.parse.urlsplit(url).path == delayed_path, delay_first)
    ready = asyncio.create_task(_open_screen(screen_harness, "wi"))
    try:
        await started.wait()
        if delayed_path == "/api/entries":
            await page.wait_for_function("window.__screenRequests.opened['/api/updates'] > 0")
        assert not ready.done(), "初期処理の消費前に観測区間へ進んだ"
    finally:
        release.set()
        await ready
    await _resynchronize_visible(page, "wi")


@routed_responses
@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "対象画面の可視化経路を無効にすると、別画面や初期取得の成功だけでは更新を受理しない。実ブラウザー"
        "の観測とトレース回収が必要（CPU最大実測0.509秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("screen", tuple(_SCREEN_LISTS))
async def test_visibility_observation_rejects_a_disabled_update_path(
    screen_harness: _ScreenHarness,
    screen: str,
) -> None:
    page = screen_harness.page

    async def disable_visibility(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        source = await response.text()
        marker = "  resyncWhenVisible("
        assert source.count(marker) == 1
        await route.fulfill(response=response, body=source.replace(marker, "  (() => {})("))

    await page.route(f"**/static/{screen}.js", disable_visibility)
    await _open_screen(screen_harness, screen)
    with pytest.raises(playwright.async_api.TimeoutError):
        await _resynchronize_visible(page, screen, timeout=1_000)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_switching_and_revisiting_screens_keeps_the_prepared_views(
    screen_harness: _ScreenHarness,
) -> None:
    harness = screen_harness
    page = harness.page
    expect = playwright.async_api.expect
    targets = (
        ("plans", "レビューの記録", "#preview :text-is('本文-初回')"),
        ("sessions", "セッション", "#detail .event-kind"),
        ("agents", "エージェント", "#agents-hosts section"),
        ("usage", "利用枠", "#usage-content .metric-section"),
        ("settings", "設定", "#settings-content [data-setting]"),
        ("wi", "ワークアイテム", "#entry-list .entry-row"),
    )
    paths = {"/api/updates", *_SCREEN_LISTS.values()}
    paths.update(
        {
            "/api/review-records/file",
            "/api/sessions/detail",
            "/api/agents/hosts",
            "/api/usage",
            "/api/usage/refresh",
            "/api/settings",
            "/api/settings/prepare",
            "/api/sync",
        }
    )

    def reads_latest_settings(request: playwright.async_api.Request) -> bool:
        return request.url.endswith("/api/settings") and request.headers.get("x-atk-preload") != "1"

    # 更新の知らせによる読み直しは、画面の切り替えと関係なく起きるため、知らせを届けずに数える。
    # pyfltr: allow-comment(判断の理由)
    async with _hold_event_subscription(page):
        async with (
            page.expect_request_finished(reads_latest_settings),
            page.expect_request_finished(lambda request: "/api/entries?view=waiting" in request.url),
        ):
            await page.goto(harness.base_url + "/")
        for _, _, ready in targets:
            await expect(page.locator(ready).first).to_be_attached(timeout=10_000)
        before = {path: _request_count(harness, path) for path in paths}
        for _ in range(2):
            for screen, label, ready in targets:
                await page.locator("nav.app-nav").get_by_role("link", name=label).click()
                await expect(page.locator(f"#screen-{screen}")).to_be_visible()
                await expect(page.locator(ready).first).to_be_visible()
        await page.go_back()
        await expect(page.locator("#screen-settings")).to_be_visible()
        await page.go_forward()
        await expect(page.locator("#screen-wi")).to_be_visible()
        assert {path: _request_count(harness, path) for path in paths} == before


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_switching_reuses_a_delayed_background_request(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    started, release = asyncio.Event(), asyncio.Event()
    path = "/api/settings"

    preloads: list[bool] = []

    async def hold_settings(route: playwright.async_api.Route) -> None:
        preloads.append(route.request.headers.get("x-atk-preload") == "1")
        await _hold_route(route, started=started, release=release)

    await _observe_screen_requests(page, path)
    await page.route(lambda url: urllib.parse.urlsplit(url).path == path, hold_settings)
    try:
        await page.goto(screen_harness.base_url + "/")
        await started.wait()
        await page.wait_for_function("window.__screenRequests.subscribed.sessions > 0")
        navbar = page.get_by_role("navigation", name="画面")
        await navbar.get_by_role("link", name="設定").click()
        await expect(page.locator("#screen-settings")).to_be_visible()
        await navbar.get_by_role("link", name="ワークアイテム").click()
        await navbar.get_by_role("link", name="設定").click()
        assert preloads == [True]
    finally:
        release.set()
    await expect(page.locator("#settings-content [data-setting]").first).to_be_visible()
    # 余分な読み直しは、直前の応答を画面が受け取った時に始まるため、続く読み取りがなくなるまで待つ。
    # pyfltr: allow-comment(判断の理由)
    await page.wait_for_function(
        "path => window.__screenRequests.completed[path] >= 2 && window.__screenRequests.pending === 0", arg=path
    )
    assert preloads == [True, False]
    assert _request_count(screen_harness, path) == 2


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_initial_screen_request_does_not_block_other_screen_prefetch(
    screen_harness: _ScreenHarness,
) -> None:
    harness = screen_harness
    sessions_release = asyncio.Event()
    sessions_handled = asyncio.Event()
    sync_requested = asyncio.Event()
    plans_requested = asyncio.Event()

    async def delay_sessions(route: playwright.async_api.Route) -> None:
        try:
            await sessions_release.wait()
            await route.continue_()
        finally:
            sessions_handled.set()

    def record_requests(request: playwright.async_api.Request) -> None:
        if request.url.endswith("/api/sync"):
            sync_requested.set()
        if request.url.endswith("/api/review-records/files"):
            plans_requested.set()

    harness.page.on("request", record_requests)
    await harness.page.route("**/api/sessions/list", delay_sessions)
    try:
        await harness.page.goto(harness.base_url + "/sessions")
        await playwright.async_api.expect(harness.page.locator("#screen-sessions")).to_be_visible()
        await plans_requested.wait()
        assert not sync_requested.is_set()
    finally:
        sessions_release.set()
        await sessions_handled.wait()
        await harness.page.unroute("**/api/sessions/list", delay_sessions)


@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "通知もハートビートも届かない時間が閾値を超えると、3画面とも再接続して一覧を取り直す。実ブ"
        "ラウザーの観測とトレース回収が必要（CPU最大実測0.521秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("screen", tuple(_SCREEN_LISTS))
async def test_silent_sse_is_reconnected_and_lists_are_refetched(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, screen: str
) -> None:
    monkeypatch.setattr(serve_runtime, "SSE_HEARTBEAT_SEC", 3600.0)
    monkeypatch.setattr(serve_runtime, "SSE_STALL_SEC", 1.0)
    await _open_screen(screen_harness, screen)
    listing = _SCREEN_LISTS[screen]
    page = screen_harness.page
    before = await page.evaluate(
        "([screen, listing]) => [window.__screenRequests.subscribed[screen], window.__screenRequests.completed[listing]]",
        [screen, listing],
    )
    await page.wait_for_function(
        "([screen, listing, subscribed, completed]) => window.__screenRequests.subscribed[screen] > subscribed "
        "&& window.__screenRequests.completed[listing] > completed",
        arg=[screen, listing, *before],
    )


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("screen", tuple(_SCREEN_LISTS))
async def test_regular_heartbeat_keeps_sse_without_refetching(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, screen: str
) -> None:
    monkeypatch.setattr(serve_runtime, "SSE_HEARTBEAT_SEC", 0.2)
    monkeypatch.setattr(serve_runtime, "SSE_STALL_SEC", 1.0)
    await _open_screen(screen_harness, screen)
    page = screen_harness.page
    before = {path: _request_count(screen_harness, path) for path in ("/api/updates", _SCREEN_LISTS[screen])}
    beats = await page.evaluate("window.__screenRequests.heartbeats['/api/updates'] || 0")
    await page.wait_for_function(
        "beats => window.__screenRequests.heartbeats['/api/updates'] >= beats + 15",
        arg=beats,
    )
    assert {path: _request_count(screen_harness, path) for path in before} == before


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("screen", tuple(_SCREEN_LISTS))
async def test_visible_tab_and_bfcache_restore_resynchronize_screens(screen_harness: _ScreenHarness, screen: str) -> None:
    page = screen_harness.page
    await _open_screen(screen_harness, screen)
    await _resynchronize_visible(page, screen)
    listing = _SCREEN_LISTS[screen]
    before = await page.evaluate(
        "([screen, listing]) => [window.__screenRequests.subscribed[screen], window.__screenRequests.completed[listing]]",
        [screen, listing],
    )
    await page.evaluate(
        """() => {
            window.dispatchEvent(new PageTransitionEvent("pagehide", {persisted: true}));
            window.dispatchEvent(new PageTransitionEvent("pageshow", {persisted: true}));
        }"""
    )
    await page.wait_for_function(
        "([screen, listing, subscribed, completed]) => window.__screenRequests.subscribed[screen] > subscribed "
        "&& window.__screenRequests.completed[listing] > completed",
        arg=[screen, listing, *before],
    )


@routed_responses
@pytest.mark.parametrize(
    ("screen", "endpoint", "resolved"),
    [
        ("plans", "**/api/review-records/files", "#files .file"),
        ("sessions", "**/api/sessions/list", "#sessions .session-item"),
        ("wi", "**/api/entries?*", "#entry-list .entry-select"),
        ("settings", "**/api/settings*", "#settings-content [data-setting]"),
        ("agents", "**/api/agents/hosts", "#agents-hosts section"),
    ],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_read_recovery_does_not_offer_an_action_after_one_failure(
    screen_harness: _ScreenHarness, screen: str, endpoint: str, resolved: str
) -> None:
    page = screen_harness.page
    first = asyncio.Event()
    attempts = 0

    async def fail_first(route: playwright.async_api.Route) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await route.fulfill(status=503, json={"error": "一時失敗"})
            first.set()
        else:
            await route.continue_()

    await page.route(endpoint, fail_first)
    await page.goto(screen_harness.base_url + ("/" if screen == "wi" else f"/{screen}"))
    await first.wait()
    status = page.locator("#update-status")
    await playwright.async_api.expect(status).to_be_hidden()
    await _wait_read_retry(lambda: attempts)
    await playwright.async_api.expect(page.locator(resolved).first).to_be_visible()
    assert attempts >= 2
    await playwright.async_api.expect(status).to_be_hidden()


@routed_responses
@pytest.mark.cpu_limit(1.5, reason="読み込みの失敗か遅れと、その後の操作を実サーバーとブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
async def test_controls_accept_presses_only_after_scripts_load(
    screen_harness: _ScreenHarness, motion: typing.Literal["no-preference", "reduce"]
) -> None:
    expect = playwright.async_api.expect
    page = screen_harness.page
    await page.emulate_media(reduced_motion=motion)
    started, release = asyncio.Event(), asyncio.Event()
    await page.route("**/static/wi_create.js", functools.partial(_hold_route, started=started, release=release))
    await page.goto(screen_harness.base_url + "/", wait_until="commit")
    await started.wait()
    create = page.locator("#create-button")
    await expect(create).to_have_css("opacity", "0.55")
    waiting = await measured_box(create)
    assert waiting is not None
    await page.mouse.click(waiting["x"] + waiting["width"] / 2, waiting["y"] + waiting["height"] / 2)
    release.set()
    await expect(create).to_have_css("opacity", "1")
    await expect(page.locator("#create-dialog")).to_be_hidden()
    await create.click()
    await expect(page.locator("#create-dialog")).to_be_visible()
    await expect(page.locator("[data-starting]")).to_have_count(0)


@routed_responses
@pytest.mark.cpu_limit(1.5, reason="読み込みの失敗か遅れと、その後の操作を実サーバーとブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_screen_whose_script_failed_is_not_pressable(screen_harness: _ScreenHarness) -> None:
    expect = playwright.async_api.expect
    page = screen_harness.page
    await page.route("**/static/usage.js", lambda route: route.abort())
    await page.goto(screen_harness.base_url + "/usage")
    await expect(page.locator("#load-error")).to_be_visible()
    await expect(page.locator("#usage-refresh")).to_have_css("opacity", "0.55")
    await page.locator("#screen-usage").get_by_role("link", name="ワークアイテム").click()
    await page.locator("#create-button").click()
    await expect(page.locator("#create-dialog")).to_be_visible()
    await page.unroute("**/static/usage.js")
    await page.locator("#create-close-button").click()
    await page.get_by_role("link", name="画面を読み直してください").click()
    await expect(page.locator("#load-error")).to_be_hidden()
    await expect(page.locator("[data-starting]")).to_have_count(0)


_UPDATE_FAILED = re.compile("(取得|更新|検索)できません。")
_SET_VISIBILITY = """state => {
  Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => state});
  Object.defineProperty(document, 'hidden', {configurable: true, get: () => state === 'hidden'});
  document.dispatchEvent(new Event('visibilitychange'));
}"""


@routed_responses
@pytest.mark.parametrize("path", ["/", "/plans", "/sessions"])
@pytest.mark.lasting_failures
@pytest.mark.parametrize("recovers", [True, False])
@pytest.mark.cpu_limit(2.5, reason="通信できない間に隠して戻した画面を、実サーバーとブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_reopened_screen_reports_only_lasting_disconnection(
    screen_harness: _ScreenHarness, path: str, recovers: bool
) -> None:
    expect = playwright.async_api.expect
    page = screen_harness.page
    offline = False

    async def connect(route: playwright.async_api.Route) -> None:
        if offline:
            await route.abort("internetdisconnected")
        else:
            await route.fallback()

    await page.clock.install()
    await page.route("**/*", connect)
    async with page.expect_response(lambda response: response.url.endswith("/api/updates")):
        await page.goto(screen_harness.base_url + path)
    status = page.locator("#update-status")
    await page.evaluate(_SET_VISIBILITY, "hidden")
    # 遮断は開いている接続を切らないため、観測の知らせが届くと、無通信の時間が画面の上限に達しない。
    # pyfltr: allow-comment(外部制約)
    await screen_harness.observations.stop()
    offline = True
    for _ in range(18):
        await page.clock.run_for(5_000)
    await expect(status).to_contain_text(_UPDATE_FAILED)

    await page.evaluate(_SET_VISIBILITY, "visible")
    await expect(status).to_be_hidden()
    await page.clock.run_for(3_000)
    await expect(status).to_be_hidden()
    if not recovers:
        await page.clock.run_for(24_000)
        await expect(status).to_be_hidden()
        await page.clock.run_for(5_000)
        await expect(status).to_contain_text(_UPDATE_FAILED)
        await page.evaluate(_SET_VISIBILITY, "hidden")
        await page.evaluate(_SET_VISIBILITY, "visible")
        await expect(status).to_be_hidden()
        return
    offline = False
    async with page.expect_response(lambda response: response.url.endswith("/api/updates")):
        await page.clock.run_for(10_000)
    await expect(status).to_be_hidden()
    await page.clock.run_for(20_000)
    await expect(status).to_be_hidden()


@routed_responses
@pytest.mark.parametrize(
    ("path", "read", "search"),
    [
        ("/", "/api/entries?", None),
        ("/plans", "/api/review-records/search?", "#plans-filter"),
        ("/sessions", "/api/sessions/search", "#sessions-filter"),
    ],
)
@pytest.mark.cpu_limit(4.0, reason="通信できない間にやり直しの間隔が延びた画面を、実サーバーとブラウザーで開き直す。")
@pytest.mark.asyncio(loop_scope="session")
async def test_reopened_screen_drops_the_retry_interval_grown_by_failures(
    screen_harness: _ScreenHarness, path: str, read: str, search: str | None
) -> None:
    expect = playwright.async_api.expect
    page = screen_harness.page
    offline = False
    failed = 0

    def count_failure(request: playwright.async_api.Request) -> None:
        nonlocal failed
        failed += read in request.url

    async def connect(route: playwright.async_api.Route) -> None:
        if offline:
            await route.abort("internetdisconnected")
        else:
            await route.fallback()

    page.on("requestfailed", count_failure)
    await page.clock.install()
    clock = _AnsweredClock(page)
    await page.route("**/*", connect)
    async with page.expect_response(lambda response: response.url.endswith("/api/updates")):
        await page.goto(screen_harness.base_url + path)
    offline = True
    if search is None:
        await page.locator("#refresh-button").click()
    else:
        await page.locator(search).fill("本文")
    status = page.locator("#update-status")
    for _ in range(100):
        await clock.run_for(5_000)
        if failed >= 6:
            break
    assert failed >= 6
    await expect(status).to_contain_text(_UPDATE_FAILED)

    # 時計を止めないと、延びた間隔のやり直しが実時間の経過で始まり、合格してしまう。 pyfltr: allow-comment(判断の理由)
    await page.clock.pause_at(await page.evaluate("Date.now() + 100"))
    await page.evaluate(_SET_VISIBILITY, "hidden")
    await page.evaluate(_SET_VISIBILITY, "visible")
    before = failed
    # 1回の取得は中で2回まで試し、延びた間隔が残れば、3回目の失敗は30秒近く後になる。 pyfltr: allow-comment(判断の理由)
    for _ in range(40):
        await clock.run_for(300)
        if failed >= before + 3:
            break
    assert failed >= before + 3
    offline = False
    async with page.expect_response(lambda response: read in response.url and response.ok) as answer:
        # 失敗の知らせが遅れて届く環境では、その間に時計が進み、やり直しの間隔が12秒以上へ延びていることがある。
        # 回数を決めて進めると、やり直しの前に時計が止まるため、応答が届くまで進める。 pyfltr: allow-comment(判断の理由)
        for _ in range(120):
            await clock.run_for(300)
            if answer.is_done():
                break
    # 帯はほかの読み取りも直るまで残り、その間隔も同じ理由で延びうる。 pyfltr: allow-comment(判断の理由)
    for _ in range(120):
        await clock.run_for(300)
        if await status.is_hidden():
            break
    await expect(status).to_be_hidden()
