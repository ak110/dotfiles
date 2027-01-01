import asyncio
import json
import re
from urllib.parse import urlencode

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._testing.serve_browser_harness_support import _ScreenHarness
from agent_toolkit._testing.serve_browser_layout_support import measure, measure_all, measured_box
from agent_toolkit._testing.serve_browser_sessions_support import _show_all_events, _wait_record_notification
from agent_toolkit._testing.serve_browser_support import _at_viewport
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.cpu_limit(0.75, reason="デスクトップとタッチ用の2つのChromiumコンテキストで発話リンクを操作する")
@pytest.mark.asyncio(loop_scope="session")
async def test_speech_link_names_the_navigation_on_touch(screen_harness: _ScreenHarness) -> None:
    desktop = screen_harness.page
    await desktop.goto(screen_harness.base_url + "/sessions")
    desktop_link = desktop.get_by_role("link", name="この発話を開く").first
    expect = playwright.async_api.expect
    await expect(desktop_link).to_be_visible()
    await expect(desktop_link.get_by_text("開く", exact=True)).to_be_hidden()

    browser = desktop.context.browser
    assert browser is not None
    touch = await browser.new_context(has_touch=True, is_mobile=True, viewport={"width": 412, "height": 915})
    try:
        page = await touch.new_page()
        await page.goto(screen_harness.base_url + "/sessions")
        await page.locator("#sessions .session-item").first.tap()
        link = page.get_by_role("link", name="この発話を開く").first
        await expect(link.get_by_text("開く", exact=True)).to_be_visible()
        target = await link.get_attribute("href")
        assert target
        await link.tap()
        await page.wait_for_url(target)
        await expect(page.locator(".event-linked")).to_be_visible()
    finally:
        await touch.close()


@pytest.mark.cpu_limit(0.75, reason="タッチ用Chromiumコンテキストで記録を開く")
@pytest.mark.asyncio(loop_scope="session")
async def test_touch_session_user_navigation_does_not_cover_the_reply(screen_harness: _ScreenHarness) -> None:
    browser = screen_harness.page.context.browser
    assert browser is not None
    touch = await browser.new_context(has_touch=True, viewport={"width": 390, "height": 664})
    try:
        page = await touch.new_page()
        await page.goto(screen_harness.base_url + "/sessions")
        await page.locator('#sessions .session-item[data-engine="codex"]').filter(has_text="other").tap()
        toolbar = page.locator("#session-reading")
        navigation = toolbar.get_by_role("group", name="ユーザー発話", exact=True)
        previous = navigation.get_by_role("button", name="前のユーザー発話")
        following = navigation.get_by_role("button", name="次のユーザー発話")
        await playwright.async_api.expect(previous).to_be_visible()
        await playwright.async_api.expect(following).to_be_visible()
        first, second = await measured_box(previous), await measured_box(following)
        assert first is not None and second is not None
        assert first["y"] == pytest.approx(second["y"], abs=1)
        assert first["width"] >= 44 and second["width"] >= 44
        reply = page.locator("#detail .kind-assistant .event-markdown").first
        await playwright.async_api.expect(reply).to_be_in_viewport(ratio=1)
        search = toolbar.get_by_label("記録内検索")
        await search.fill("Codex")
        previous_match = toolbar.get_by_role("button", name="前の一致")
        next_match = toolbar.get_by_role("button", name="次の一致")
        await next_match.tap()
        for match in (previous_match, next_match):
            box = await measured_box(match)
            assert box is not None
            assert box["width"] >= 44 and box["height"] >= 44
        await playwright.async_api.expect(search).to_have_value("Codex")
        assert await measure(
            search,
            """input => {
          const style = getComputedStyle(input);
          const canvas = document.createElement('canvas').getContext('2d');
          canvas.font = style.font;
          const textWidth = canvas.measureText(input.value).width;
          const padding = parseFloat(style.paddingInlineStart) + parseFloat(style.paddingInlineEnd);
          return input.clientWidth >= textWidth + padding + parseFloat(style.fontSize);
        }""",
        )
        await page.set_viewport_size({"width": 320, "height": 664})
        assert await measure(page.locator("#screen-sessions main"), "main => main.scrollWidth === main.clientWidth")
        prior, later = await measured_box(previous_match), await measured_box(next_match)
        assert prior is not None and later is not None
        assert prior["y"] == pytest.approx(later["y"], abs=1)
    finally:
        await touch.close()


@pytest.mark.asyncio(loop_scope="session")
async def test_touch_session_moves_to_next_user_after_moving_back(screen_harness: _ScreenHarness) -> None:
    (record,) = (screen_harness.root.parent / "codex").rglob("rollout-*.jsonl")
    queue = await serve_sessions.subscribe(screen_harness.sessions_context.state)
    with record.open("a", encoding="utf-8") as stream:
        for turn in range(2, 6):
            for index, role, text in [(0, "user", "追質問"), (1, "assistant", "確認結果")]:
                payload = {"type": "message", "role": role, "content": [{"text": f"{text} {turn}"}]}
                entry = {"type": "response_item", "timestamp": f"2026-09-01T01:01:{2 * turn + index:02}Z", "payload": payload}
                stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
    await _wait_record_notification(screen_harness, queue, record)
    browser = screen_harness.page.context.browser
    assert browser is not None
    touch = await browser.new_context(has_touch=True, viewport={"width": 390, "height": 664})
    try:
        page = await touch.new_page()
        await page.goto(screen_harness.base_url + "/sessions")
        await page.locator('#sessions .session-item[data-engine="codex"]').filter(has_text="other").tap()
        toolbar = page.locator("#session-reading")
        await toolbar.get_by_role("button", name="末尾へ", exact=True).tap()
        previous = toolbar.get_by_role("button", name="前のユーザー発話")
        next_user = toolbar.get_by_role("button", name="次のユーザー発話")
        await previous.tap()
        await previous.tap()
        user = page.locator("#detail > .kind-user").filter(has_text="追質問 3")
        before = await measured_box(user)
        assert before is not None
        await next_user.tap()
        after, toolbar_box = await measured_box(user), await measured_box(toolbar)
        assert after is not None and toolbar_box is not None
        assert after["y"] < before["y"]
        assert after["y"] >= toolbar_box["y"] + toolbar_box["height"]
        await playwright.async_api.expect(user).to_be_in_viewport(ratio=1)
    finally:
        await touch.close()


@pytest.mark.asyncio(loop_scope="session")
async def test_session_detail_keeps_navigation_and_focus_in_view(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width, height in [(900, 360), (390, 844)]:
        async with _at_viewport(page, width, height):
            await page.goto(screen_harness.base_url + "/sessions")
            await page.locator('#sessions .session-item[data-engine="claude"]').click()
            await page.locator("#detail .event").first.wait_for(state="visible")
            await page.locator("#detail").evaluate(
                """element => {
                  const spacer = document.createElement('div');
                  spacer.style.height = '600px';
                  element.append(spacer);
                }"""
            )
            toolbar = page.locator("#detail-title")
            reading_toolbar = page.locator("#session-reading")
            search = reading_toolbar.get_by_label("記録内検索")
            end = reading_toolbar.get_by_role("button", name="末尾へ", exact=True)
            await playwright.async_api.expect(search).to_be_visible()
            await playwright.async_api.expect(end).to_be_visible()
            before = await measured_box(toolbar)
            assert before is not None

            scroll_top = await measure(
                page.locator("#screen-sessions main"), "element => { element.scrollTop = 120; return element.scrollTop; }"
            )
            after = await measured_box(toolbar)

            assert scroll_top > 0
            assert after is not None
            assert after["y"] < before["y"]
            await end.press("Enter")
            await playwright.async_api.expect(end).to_be_focused()
            await playwright.async_api.expect(end).to_be_in_viewport(ratio=1)
            await playwright.async_api.expect(search).to_be_in_viewport(ratio=1)
            await search.fill("Claude")
            await playwright.async_api.expect(page.locator("#session-search-count")).not_to_be_empty()
            await reading_toolbar.get_by_role("button", name="先頭へ", exact=True).click()
            assert await measure(page.locator("#screen-sessions main"), "element => element.scrollTop") == 0


_EVENT_BELOW_TOOLBAR_SCRIPT = """bar => {
  const bottom = bar.getBoundingClientRect().bottom;
  return [...document.querySelectorAll('#detail > .event')]
    .find(event => event.getBoundingClientRect().top >= bottom - 1)?.dataset.eventIndex;
}"""


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.timeout(45)
@pytest.mark.cpu_limit(3.0, reason="Chromiumで1000件以上の表示・検索・リンク復元を操作する")
async def test_long_session_can_search_jump_and_link_without_initially_rendering_all(screen_harness: _ScreenHarness) -> None:
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    entries = [
        {
            "type": "user" if index in (0, 1050) else "assistant",
            "cwd": "/home/aki/proj",
            "message": {"content": "目印の検索語" if index == 1050 else f"記録の発話 {index}"},
        }
        for index in range(1051)
    ]
    record.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator('#sessions .session-item[data-engine="claude"]').click()
    expect = playwright.async_api.expect
    events = page.locator("#detail > .event")
    await expect(events.first).to_be_visible()
    assert await events.count() < len(entries)
    await expect(page.get_by_role("button", name="末尾へ", exact=True)).to_be_visible()
    await page.get_by_role("button", name="次のユーザー発話").click()
    await expect(events.last).to_contain_text("目印の検索語")
    await page.get_by_role("button", name="先頭へ", exact=True).click()
    assert await measure(page.locator("#sessions-app main"), "main => main.scrollTop") == 0
    await page.get_by_role("button", name="末尾へ", exact=True).click()
    await expect(events.last).to_be_in_viewport()
    await page.get_by_label("記録内検索").fill("目印の検索語")
    await expect(page.locator("#session-search-count")).to_have_text("1 / 1件")
    await expect(events.last).to_have_class("event kind-user event-search-match")
    link = await events.last.get_by_role("link", name="この発話を開く").get_attribute("href")
    assert link is not None
    await page.goto(link)
    await page.locator("#session-reading").wait_for(state="visible")
    await expect(page.locator("#detail .event-linked")).to_contain_text("目印の検索語")
    await page.get_by_label("会話だけ").uncheck()
    assert "view=all" in page.url
    await page.get_by_label("会話だけ").check()
    assert "view=" not in page.url


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.timeout(45)
@pytest.mark.cpu_limit(3.0, reason="Chromiumで240件の記録を2つの幅と2つの表示で開き、発話を続けて移動する")
async def test_user_navigation_continues_in_order_from_the_middle_of_a_long_session(screen_harness: _ScreenHarness) -> None:
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    entries = [
        {
            "type": "assistant" if index % 2 else "user",
            "cwd": "/home/aki/proj",
            "message": {"content": f"記録の発話 {index}"},
        }
        for index in range(240)
    ]
    record.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    page = screen_harness.page
    url = (
        screen_harness.base_url
        + "/sessions?"
        + urlencode({"host": "browser-test", "engine": "claude", "path": record.as_posix()})
    )
    toolbar = page.locator("#session-reading")
    for width, height, suffix in [(1280, 800, ""), (1280, 800, "&view=all"), (390, 844, "")]:
        async with _at_viewport(page, width, height):
            await page.goto(url + suffix)
            await page.locator("#detail > .event").first.wait_for(state="visible")
            await toolbar.get_by_label("記録内検索").fill("記録の発話 120")
            await playwright.async_api.expect(page.locator("#session-search-count")).to_have_text("1 / 1件")
            reached = [await measure(toolbar, _EVENT_BELOW_TOOLBAR_SCRIPT)]
            for name in ("次の", "次の", "前の", "前の", "前の", "次の"):
                await toolbar.get_by_role("button", name=f"{name}ユーザー発話").click()
                reached.append(await measure(toolbar, _EVENT_BELOW_TOOLBAR_SCRIPT))
            assert reached == ["120", "122", "124", "122", "120", "118", "120"], (width, suffix)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(0.75, reason="セッションとエージェントの両画面から同じWI詳細を開く。CI実測は0.568秒。")
async def test_sessions_and_agents_share_wi_reference_dialog(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    filename = "question.md"
    dated = "20261203-132029-001.md"
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    records = [
        {"type": "assistant", "cwd": "/home/aki/proj", "message": {"content": f"Markdownで `{filename}` を確認"}},
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "content": f"等幅で {dated} と {filename} を確認"}]},
        },
    ]
    record.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in records), encoding="utf-8")
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator('#sessions .session-item[data-engine="claude"]').click()
    await _show_all_events(page)
    summary = page.locator("#detail .kind-tool_result summary")
    expect = playwright.async_api.expect
    reference_text = summary.locator(".event-reference-text").first
    await expect(reference_text).to_be_visible()
    viewport = page.viewport_size
    await page.set_viewport_size({"width": 390, "height": 844})
    await expect(reference_text).to_be_hidden()
    await expect(summary.get_by_role("link", name=dated)).to_be_visible()
    compact_link = summary.get_by_role("link", name=filename)
    await expect(compact_link).to_be_visible()
    await compact_link.click()
    await expect(page.locator(".wi-reference-dialog").first).to_contain_text(filename)
    await page.keyboard.press("Escape")
    assert viewport is not None
    await page.set_viewport_size(viewport)
    await summary.press("Enter")
    await expect(page.locator("#detail .kind-tool_result")).to_have_attribute("open", "")
    links = page.locator("#detail .event-markdown, #detail .event > pre").get_by_role("link", name=filename)
    await expect(links).to_have_count(2)
    for link in await links.all():
        await link.click()
        await expect(page.locator(".wi-reference-dialog").first).to_contain_text(filename)
        await page.keyboard.press("Escape")

    async def listing(route):
        agent = {"id": "fixture", "name": "検証用エージェント", "action": f"{filename} の状態を確認", "children": []}
        await route.fulfill(json={"roots": [agent]})

    await page.route("**/api/agents/list*", listing)
    await page.goto(screen_harness.base_url + "/agents")
    agents = page.locator("#screen-agents")
    await agents.locator(".agent-action-detail > summary").click()
    await agents.get_by_role("link", name=filename).click()
    await expect(page.locator(".wi-reference-dialog").first).to_contain_text(filename)


def _shared_record_line_url(screen_harness: _ScreenHarness) -> str:
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    entry = {
        "type": "assistant",
        "cwd": "/home/aki/proj",
        "message": {"content": [{"type": "text", "text": "最初のブロック"}, {"type": "text", "text": "二番目のブロック"}]},
    }
    record.write_text("not-json\n" + json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
    query = urlencode({"host": "browser-test", "engine": "claude", "path": record.as_posix()})
    return screen_harness.base_url + "/sessions?" + query


@pytest.mark.asyncio(loop_scope="session")
async def test_session_links_distinguish_blocks_on_the_same_record_line(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(_shared_record_line_url(screen_harness))
    entries = page.locator("#detail [data-record-line='2']")
    expect = playwright.async_api.expect
    await expect(entries).to_have_count(2)
    link = await entries.last.get_by_role("link", name="この発話を開く").get_attribute("href")
    assert link is not None and "ordinal=1" in link
    await page.goto(link)
    await expect(page.locator("#detail .event-linked")).to_have_count(1)
    await expect(page.locator("#detail .event-linked")).to_contain_text("二番目のブロック")


@pytest.mark.asyncio(loop_scope="session")
async def test_session_line_links_without_ordinal_mark_all_blocks(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(_shared_record_line_url(screen_harness) + "&line=2")
    await playwright.async_api.expect(page.locator("#detail .event-linked")).to_have_count(2)


async def _subscribe_session_events_at_once(page: playwright.async_api.Page) -> None:
    await page.add_init_script("""
        const NativeEventSource = window.EventSource;
        window.EventSource = class extends NativeEventSource {
          constructor(url) {
            super(url);
            if (!new URL(url, location.href).pathname.endsWith('/api/updates')) return;
            this.close();
            window.testSessionEvents = this;
            queueMicrotask(() => {
              for (const kind of ['wi', 'plans', 'sessions']) this.dispatchEvent(new Event(`${kind}.subscribed`));
            });
          }
          get readyState() {
            return this === window.testSessionEvents ? NativeEventSource.OPEN : super.readyState;
          }
        };
    """)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_session_detail_recovers_without_reopening_the_record(screen_harness: _ScreenHarness) -> None:
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    page = screen_harness.page
    await _subscribe_session_events_at_once(page)
    requests: list[str] = []

    async def detail(route: playwright.async_api.Route) -> None:
        requests.append(route.request.url)
        if len(requests) == 1:
            await route.fulfill(status=503, headers={"X-Atk-Read-Failure": "timeout"}, json={"message": "回線が遅い"})
        elif len(requests) == 2:
            await route.abort("connectionreset")
        else:
            response = await route.fetch()
            await route.fulfill(response=response, json={**await response.json(), "session_name": "詳細の取得が回復"})

    pattern = "**/api/sessions/detail?*"
    await page.route(pattern, detail)
    query = urlencode({"host": "browser-test", "engine": "claude", "path": record.as_posix()})
    try:
        await page.goto(screen_harness.base_url + "/sessions?" + query, wait_until="domcontentloaded")
        await playwright.async_api.expect(page.locator("#detail-title")).to_contain_text("詳細の取得が回復", timeout=10_000)
        await playwright.async_api.expect(page.locator("#update-status")).to_be_hidden()
        assert len(requests) == 3
        assert len(set(requests)) == 1
    finally:
        await page.unroute(pattern, detail)


@routed_responses
@pytest.mark.parametrize("late", [False, True], ids=["prompt-subscription", "late-subscription"])
@pytest.mark.asyncio(loop_scope="session")
async def test_session_detail_permission_error_is_not_retried(screen_harness: _ScreenHarness, late: bool) -> None:
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    page = screen_harness.page
    requests: list[str] = []

    async def denied(route: playwright.async_api.Route) -> None:
        requests.append(route.request.url)
        await route.fulfill(status=403, headers={"X-Atk-Read-Failure": "permission"}, json={"message": "アクセス拒否"})

    pattern = "**/api/sessions/detail?*"
    await page.route(pattern, denied)
    query = urlencode({"host": "browser-test", "engine": "claude", "path": record.as_posix()})
    try:
        await screen_harness.open_with_subscription("/sessions?" + query, late=late)
        notice = page.locator("#detail").get_by_role("status").filter(has_text="アクセスが拒否されました。")
        await playwright.async_api.expect(notice).to_have_text(
            re.compile(r"^アクセスが拒否されました。接続先の認証または読み取り権限を確認してください。 .*browser-test")
        )
        await playwright.async_api.expect(page.locator("#update-status")).to_be_hidden()
        await page.clock.run_for(3_000)
        assert len(requests) == 1
        for width in (1280, 320):
            async with _at_viewport(page, width, 900):
                await playwright.async_api.expect(notice).to_be_visible()
    finally:
        await page.unroute(pattern, denied)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_session_line_link_survives_record_notification_during_open(screen_harness: _ScreenHarness) -> None:
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    paragraph = {"type": "user", "cwd": "/home/aki/proj", "message": {"content": "長い会話の発話"}}
    linked = {"type": "assistant", "message": {"content": [{"type": "text", "text": text} for text in ("先行", "後続")]}}
    entries = [*([paragraph] * 24), linked, *([paragraph] * 24)]
    record.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8")
    page = screen_harness.page
    await _subscribe_session_events_at_once(page)
    open_started, release_open = asyncio.Event(), asyncio.Event()
    detail_pattern = "**/api/sessions/detail?*"
    requested = 0

    async def hold_detail(route: playwright.async_api.Route) -> None:
        nonlocal requested
        index = requested
        requested += 1
        title, cost = (("遅い初回", 0.11), ("通知による初回表示", 0.22), ("再取得済み", 0.33))[index]
        if index == 0:
            open_started.set()
            await release_open.wait()
        response = await route.fetch()
        await route.fulfill(
            response=response,
            json={**await response.json(), "session_name": title, "cost_pending": False, "cost": {"known_usd": cost}},
        )

    await page.route(detail_pattern, hold_detail)
    selection = {"host": "browser-test", "engine": "claude", "path": record.as_posix()}
    expect = playwright.async_api.expect
    markers = page.locator("#detail .event-linked")
    title = page.locator("#detail-title")
    usage = page.locator("#detail-usage")
    main = page.locator("#screen-sessions main")

    async def notify_record_change() -> None:
        await page.evaluate(
            "selection => window.testSessionEvents.dispatchEvent(new MessageEvent('sessions.message', {"
            "data: JSON.stringify({...selection, type: 'record'})}))",
            selection,
        )

    try:
        await page.goto(
            screen_harness.base_url + "/sessions?" + urlencode({**selection, "line": 25}), wait_until="domcontentloaded"
        )
        await open_started.wait()
        await notify_record_change()
        assert requested == 1
        release_open.set()
        await expect(title).to_contain_text("通知による初回表示")
        await expect(usage).to_contain_text("USD 0.22")
        await expect(markers).to_have_count(2)
        await expect(markers.first).to_be_in_viewport()
        assert await measure(
            main, "element => 0 < element.scrollTop && element.scrollTop + element.clientHeight < element.scrollHeight - 1"
        )

        await main.evaluate("element => { element.scrollTop = 0; }")
        await notify_record_change()
        await expect(title).to_contain_text("再取得済み")
        await expect(usage).to_contain_text("USD 0.33")
        await expect(markers).to_have_count(2)
        assert await measure(main, "element => element.scrollTop") == 0
    finally:
        release_open.set()
        await page.unroute(detail_pattern, hold_detail)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("ordinal", [None, 1])
async def test_session_line_link_tracks_record_position_after_repair(
    screen_harness: _ScreenHarness, ordinal: int | None
) -> None:
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")

    def message(text: str) -> str:
        return json.dumps({"type": "user", "cwd": "/home/aki/proj", "message": {"content": text}})

    linked = json.dumps(
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": text} for text in ("先行", "後続")]},
        }
    )
    filler = [message("長い会話の発話")] * 22

    def replace_record(earlier: str, target: str) -> None:
        replacement = record.with_suffix(".replacement")
        lines = [message("開始"), earlier, *filler, target, *filler, ""]
        replacement.write_text("\n".join(lines), encoding="utf-8")
        replacement.replace(record)

    replace_record("not-json", linked)
    params: dict[str, str | int] = {"host": "browser-test", "engine": "claude", "path": record.as_posix(), "line": 25}
    if ordinal is not None:
        params["ordinal"] = ordinal
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions?" + urlencode(params))
    markers = page.locator("#detail .event-linked")
    main = page.locator("#screen-sessions main")
    expect = playwright.async_api.expect
    expected = [["25", "0"], ["25", "1"]] if ordinal is None else [["25", "1"]]
    positions = "nodes => nodes.map(node => [node.dataset.recordLine, node.dataset.recordOrdinal])"
    await expect(markers).to_have_count(len(expected))
    assert await markers.evaluate_all(positions) == expected
    await main.evaluate("element => { element.scrollTop = 0; }")

    replace_record(message("修復した発話"), linked)
    await expect(page.locator("#detail [data-record-line='2']")).to_contain_text("修復した発話", timeout=10000)
    assert await markers.evaluate_all(positions) == expected
    assert await measure(main, "element => element.scrollTop") == 0

    replace_record(message("修復した発話"), "not-json")
    await expect(page.locator("#detail [data-record-line='25']")).to_have_count(0, timeout=10000)
    await expect(markers).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_session_report_markdown_and_result_follow_the_view_mode(screen_harness: _ScreenHarness) -> None:
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    entries = [
        {"type": "user", "cwd": "/home/aki/proj", "message": {"content": "依頼"}},
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": "bash", "name": "Bash", "input": {"command": "ls"}}]},
        },
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "bash", "content": "一覧"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "確認した"}]}},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "report",
                        "name": "mcp__plugin_agent-toolkit_agents_server__send_to_user",
                        "input": {"message": "**報告の本文**"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "report", "content": '{"ok": true}'}]},
        },
    ]
    record.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    page = screen_harness.page
    query = urlencode({"host": "browser-test", "engine": "claude", "path": record.as_posix()})
    await page.goto(screen_harness.base_url + "/sessions?" + query + "&view=all")
    report = page.locator("#detail .kind-user_report")
    expect = playwright.async_api.expect
    await expect(report.locator("strong")).to_have_text("報告の本文")
    await expect(report.locator(".event-kind").first).to_contain_text("成功")
    result = report.locator(".kind-tool_result")
    await result.locator("summary").click()
    await expect(result.locator("pre")).to_be_visible()
    link = result.get_by_role("link", name="この発話を開く")
    for width in (320, 360, 390):
        async with _at_viewport(page, width, 900):
            await link.click(trial=True)
            await expect(link).to_be_in_viewport(ratio=1)
            lefts = await measure_all(
                report.locator(".event-kind"), "nodes => nodes.map(node => node.getBoundingClientRect().left)"
            )
            assert len(lefts) == 2 and abs(lefts[0] - lefts[1]) < 1, lefts
    async with _at_viewport(page, 1280, 900):
        pricing = page.locator("#detail-usage")
        await pricing.scroll_into_view_if_needed()
        await expect(pricing).to_be_in_viewport(ratio=1)
    await expect(page.locator("#detail .kind-tool_call")).to_have_count(1)
    toggle = page.get_by_label("会話だけ")
    await toggle.focus()
    gap = await measure(
        toggle,
        """box => {
          const range = document.createRange();
          range.selectNodeContents(box.parentElement.lastChild);
          return range.getBoundingClientRect().left - box.getBoundingClientRect().right;
        }""",
    )
    assert gap >= 6
    await page.get_by_label("会話だけ").check()
    await expect(report.locator("strong")).to_have_text("報告の本文")
    await expect(result).to_have_count(0)
    await expect(page.locator("#detail .kind-tool_call")).to_have_count(0)
    await expect(page.locator("#detail > .event")).to_have_count(3)
    await expect(page.locator("#detail .kind-user")).to_contain_text("依頼")
    await expect(page.locator("#detail .kind-assistant")).to_contain_text("確認した")


@pytest.mark.asyncio(loop_scope="session")
async def test_legacy_line_link_to_hidden_event_opens_all_events(screen_harness: _ScreenHarness) -> None:
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    entries = [
        {"type": "user", "cwd": "/home/aki/proj", "message": {"content": "依頼"}},
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": "bash", "name": "Bash", "input": {"command": "ls"}}]},
        },
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "bash", "content": "一覧"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "確認した"}]}},
    ]
    record.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    url = (
        screen_harness.base_url
        + "/sessions?"
        + urlencode({"host": "browser-test", "engine": "claude", "path": record.as_posix()})
    )
    page = screen_harness.page
    expect = playwright.async_api.expect
    toggle = page.get_by_label("会話だけ")
    linked = page.locator("#detail .event-linked")
    await page.goto(url + "&line=2&ordinal=0")
    await expect(linked).to_have_count(1)
    await expect(linked).to_contain_text("Bash")
    await expect(linked).to_be_in_viewport()
    await expect(toggle).not_to_be_checked()
    assert "view=all" in page.url and "line=2" in page.url and "ordinal=0" in page.url
    await page.goto(url + "&line=4")
    await expect(linked).to_have_count(1)
    await expect(linked).to_contain_text("確認した")
    await expect(toggle).to_be_checked()
    assert "view=" not in page.url
    for suffix in ("", "&line=99"):
        await page.goto(url + suffix)
        await page.locator("#session-reading").wait_for(state="visible")
        await expect(toggle).to_be_checked()
        await expect(linked).to_have_count(0)
        assert "view=" not in page.url


_READING_GAPS_SCRIPT = """bar => {
  const items = [...bar.querySelectorAll('input[type="search"], output, button, label.display-option')]
    .filter(item => item.getClientRects().length && item.getBoundingClientRect().width > 1)
    .map(item => item.getBoundingClientRect());
  return items.slice(1).flatMap((rect, index) =>
    Math.abs(rect.top - items[index].top) < 1 ? [Math.round(rect.left - items[index].right)] : []);
}"""


@pytest.mark.asyncio(loop_scope="session")
async def test_reading_toolbar_separates_groups_with_wider_gaps(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width, height in [(1280, 800), (320, 640)]:
        async with _at_viewport(page, width, height):
            await page.goto(screen_harness.base_url + "/sessions")
            await page.locator('#sessions .session-item[data-engine="claude"]').click()
            toolbar = page.locator("#session-reading")
            await toolbar.wait_for(state="visible")
            for query in ("", "発話"):
                await toolbar.get_by_label("記録内検索").fill(query)
                gaps = await measure(toolbar, _READING_GAPS_SCRIPT)
                assert gaps, query
                assert set(gaps) == ({8, 24} if width == 1280 else {8, 12}), (query, gaps)


@pytest.mark.asyncio(loop_scope="session")
async def test_narrow_session_url_shows_a_record_again_after_returning_to_the_list(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": 390, "height": 780})
    await page.goto(screen_harness.base_url + "/sessions")
    expect = playwright.async_api.expect
    item = page.locator("#sessions .session-item").first
    record = page.locator("#sessions-app main")
    await item.click()
    await expect(record).to_be_visible()
    target = page.url

    await page.go_back()
    await expect(record).to_be_hidden()
    await page.go_forward()
    await expect(record).to_be_visible()
    await expect(page.locator("#detail-title")).to_be_focused()

    await page.locator("#sessions-menu-btn").click()
    await expect(record).to_be_hidden()
    await page.evaluate(
        """href => {
          const link = Object.assign(document.createElement("a"), {href, textContent: "記録を開く"});
          link.dataset.screenLink = "";
          document.querySelector("#sessions-sidebar").prepend(link);
        }""",
        target,
    )
    await page.get_by_role("link", name="記録を開く").click()
    await expect(record).to_be_visible()
    await expect(page.locator("#detail .event").first).to_be_visible()
