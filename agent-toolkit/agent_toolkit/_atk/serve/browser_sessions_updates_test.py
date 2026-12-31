import asyncio
import json
import re
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._testing.serve_browser_harness_support import _ScreenHarness
from agent_toolkit._testing.serve_browser_sessions_support import (
    _DETAIL_DISTANCE_FROM_END_JS,
    _SCROLL_DETAIL_TO_END_JS,
    _append_jsonl,
    _session_list_requests,
    _show_all_events,
    _wait_record_notification,
)
from agent_toolkit._testing.serve_browser_support import (
    _CountedRoute,
    _hold_event_subscription,
    _observe_screen_requests,
    _wait_read_retry,
    _wait_screen_requests_consumed,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.asyncio(loop_scope="session")
async def test_session_list_updates_when_records_are_added(screen_harness: _ScreenHarness, tmp_path: Path) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    items = page.locator("#sessions .session-item")
    await playwright.async_api.expect(items).to_have_count(2)

    _append_jsonl(
        tmp_path / "claude" / "projects" / "-home-aki-added" / "added-claude.jsonl",
        [{"type": "user", "timestamp": "2026-09-03T00:00:00Z", "cwd": "/home/aki/added-claude", "message": {"content": "a"}}],
    )
    _append_jsonl(
        tmp_path / "codex" / "sessions" / "2026" / "09" / "03" / "rollout-2026-09-03T00-00-00-added.jsonl",
        [
            {"type": "session_meta", "payload": {"cwd": "/home/aki/added-codex", "timestamp": "2026-09-03T00:00:01Z"}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"text": "b"}]}},
        ],
    )

    await playwright.async_api.expect(items).to_have_count(4, timeout=5000)
    listing = page.locator("#sessions")
    await playwright.async_api.expect(listing.locator(".session-cwd", has_text="aki/added-claude")).to_have_count(1)
    await playwright.async_api.expect(listing.locator(".session-cwd", has_text="aki/added-codex")).to_have_count(1)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_session_operations_record_open_and_notified_reload(screen_harness: _ScreenHarness, tmp_path: Path) -> None:
    page = screen_harness.page
    await page.add_init_script("Object.defineProperty(navigator, 'sendBeacon', {value: undefined})")

    sent: list[dict] = []
    page.on(
        "request",
        lambda request: (
            sent.extend(json.loads(request.post_data or "{}").get("records", []))
            if request.url.endswith("/api/timings")
            else None
        ),
    )
    await _observe_screen_requests(page)
    items = page.locator("#sessions .session-item")
    async with _hold_event_subscription(page):
        await page.goto(screen_harness.base_url + "/sessions")
        await playwright.async_api.expect(items).to_have_count(2)
        await page.locator("#detail .event").first.wait_for(state="visible")
    await _wait_screen_requests_consumed(page, ("sessions",))
    _append_jsonl(
        tmp_path / "claude" / "projects" / "-home-aki-timed" / "timed.jsonl",
        [{"type": "user", "timestamp": "2026-09-04T00:00:00Z", "cwd": "/home/aki/timed", "message": {"content": "a"}}],
    )
    await playwright.async_api.expect(items).to_have_count(3, timeout=5000)
    await page.evaluate("() => window.dispatchEvent(new Event('pagehide'))")
    while not any((record.get("operation"), record.get("trigger")) == ("external-reload", "sse") for record in sent):
        await asyncio.sleep(0.02)
    records = [record for record in sent if record.get("screen") == "sessions"]

    def linked_routes(operation: dict) -> set[str]:
        return {
            record.get("route", "")
            for record in records
            if record.get("operation_id") == operation["operation_id"] and record is not operation
        }

    opened = next(record for record in records if record.get("operation") == "open-session")
    assert (opened["kind"], opened["outcome"]) == ("operation", "ok")
    assert "/api/sessions/detail" in linked_routes(opened)
    reloaded = next(
        record for record in records if record.get("operation") == "external-reload" and record.get("trigger") == "sse"
    )
    assert "/api/sessions/list" in linked_routes(reloaded)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_session_list_refreshes_are_not_issued_concurrently(screen_harness: _ScreenHarness, tmp_path: Path) -> None:
    page = screen_harness.page
    await page.add_init_script("""
        window.testSessionRefreshCount = 0;
        const OriginalEventSource = window.EventSource;
        window.EventSource = class extends OriginalEventSource {
          constructor(...args) {
            super(...args);
            this.addEventListener("sessions.message", event => {
              if (JSON.parse(event.data).type === "refresh") window.testSessionRefreshCount++;
            });
          }
        };
    """)
    await page.goto(screen_harness.base_url + "/sessions")
    items = page.locator("#sessions .session-item")
    await playwright.async_api.expect(items).to_have_count(2)
    release = asyncio.Event()
    entered = asyncio.Event()
    concurrency = {"current": 0, "max": 0, "total": 0}

    async def hold_list(route: playwright.async_api.Route) -> None:
        concurrency["current"] += 1
        concurrency["total"] += 1
        concurrency["max"] = max(concurrency["max"], concurrency["current"])
        entered.set()
        try:
            await release.wait()
            await route.continue_()
        finally:
            concurrency["current"] -= 1

    await page.route("**/api/sessions/list", hold_list)
    try:
        for index in range(3):
            received = await page.evaluate("window.testSessionRefreshCount")
            _append_jsonl(
                tmp_path / "claude" / "projects" / "-home-aki-burst" / f"burst-{index}.jsonl",
                [{"type": "user", "timestamp": f"2026-09-05T00:00:0{index}Z", "message": {"content": f"通知{index}"}}],
            )

            await page.wait_for_function("count => window.testSessionRefreshCount > count", arg=received)
            if index == 0:
                await entered.wait()
        received = await page.evaluate("window.testSessionRefreshCount")

        response = await page.request.get(screen_harness.base_url + "/api/sessions/list")
        assert response.ok
        while screen_harness.sessions_context.state.local_rescan_running:
            await asyncio.sleep(0.01)
        await page.wait_for_function("count => window.testSessionRefreshCount > count", arg=received)
        assert concurrency["total"] == 1
        release.set()
        await playwright.async_api.expect(items).to_have_count(5, timeout=5000)
    finally:
        release.set()
        await page.unroute("**/api/sessions/list", hold_list)
    assert concurrency["max"] == 1

    assert concurrency["total"] <= 2


@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "右ペインは末尾まで読み進めるたびに続きを自動で描画して記録の最後まで到達し、追記で表示状態を保つ"
        "。実ブラウザーの観測とトレース回収が必要（CPU最大実測0.512秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("opened_from", ["list", "subagent"])
async def test_session_detail_follows_appended_events_and_keeps_view_state(
    screen_harness: _ScreenHarness,
    tmp_path: Path,
    opened_from: str,
) -> None:
    queue = await serve_sessions.subscribe(screen_harness.sessions_context.state)
    page = screen_harness.page
    await _observe_screen_requests(page)
    parent = tmp_path / "claude" / "projects" / "-home-aki-long" / "long.jsonl"
    records: list[dict[str, Any]] = [
        {"type": "user", "timestamp": "2026-09-04T00:00:00Z", "cwd": "/home/aki/long", "message": {"content": "開始"}}
    ]
    for index in range(230):
        records.append(
            {
                "type": "assistant",
                "timestamp": "2026-09-04T00:00:01Z",
                "message": {"content": [{"type": "thinking", "thinking": f"思考{index}"}]},
            }
        )
    if opened_from == "list":
        path = parent
        _append_jsonl(path, records)
    else:
        _append_jsonl(parent, records[:1])
        subagents = parent.with_suffix("") / "subagents"
        subagents.mkdir(parents=True, exist_ok=True)
        (subagents / "agent-long.meta.json").write_text(
            json.dumps({"agentType": "Explore", "description": "長い調査", "spawnDepth": 1}, ensure_ascii=False),
            encoding="utf-8",
        )
        path = subagents / "agent-long.jsonl"
        _append_jsonl(path, records)

    await _wait_record_notification(screen_harness, queue, path)
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator(f"#sessions .session-item[data-path={json.dumps(str(parent), ensure_ascii=False)}]").click()
    if opened_from == "subagent":
        await page.locator("#detail .subagents > summary").click()
        await page.locator(".subagent-item", has_text="長い調査").click()
    await _show_all_events(page)
    events = page.locator("#detail details.event")
    await playwright.async_api.expect(events).to_have_count(100)
    await playwright.async_api.expect(page.get_by_role("button", name="さらに100件表示")).to_have_count(0)
    for expected in (200, 231):
        await page.evaluate(_SCROLL_DETAIL_TO_END_JS)
        await playwright.async_api.expect(events).to_have_count(expected)

    await playwright.async_api.expect(events.nth(0)).to_have_attribute("open", "")
    await playwright.async_api.expect(events.nth(120)).not_to_have_attribute("open", "")
    await events.nth(0).locator("summary").click()
    await events.nth(120).locator("summary").click()
    await playwright.async_api.expect(events.nth(120)).to_have_attribute("open", "")
    scroll_top = await page.evaluate(
        "() => { const main = document.querySelector('#screen-sessions main'); main.scrollTop = 1500; return main.scrollTop; }"
    )
    assert scroll_top > 0
    summary = events.nth(120).locator(":scope > summary")
    await playwright.async_api.expect(summary).to_be_focused()
    old_summary = await summary.element_handle()
    list_requests = _session_list_requests(screen_harness)

    _append_jsonl(
        path,
        [
            {
                "type": "assistant",
                "timestamp": "2026-09-04T00:00:02Z",
                "message": {"content": [{"type": "text", "text": "追記されたイベント"}]},
            }
        ],
    )

    await playwright.async_api.expect(events).to_have_count(232)
    assert await old_summary.evaluate("summary => summary.isConnected")
    await playwright.async_api.expect(summary).to_be_focused()
    assert not await events.nth(0).evaluate("element => element.open")
    assert await events.nth(120).evaluate("element => element.open")
    assert await page.evaluate("() => document.querySelector('#screen-sessions main').scrollTop") == scroll_top
    await playwright.async_api.expect(page.get_by_role("button", name=re.compile("新しいイベント"))).to_have_count(0)
    await page.wait_for_function("window.__screenRequests.pending === 0")
    assert _session_list_requests(screen_harness) == list_requests

    await page.evaluate(_SCROLL_DETAIL_TO_END_JS)
    await playwright.async_api.expect(page.locator("#detail").get_by_text("追記されたイベント")).to_be_in_viewport()


@pytest.mark.asyncio(loop_scope="session")
async def test_session_prepared_behind_another_screen_draws_only_its_first_events(
    screen_harness: _ScreenHarness, tmp_path: Path
) -> None:
    queue = await serve_sessions.subscribe(screen_harness.sessions_context.state)
    page, expect = screen_harness.page, playwright.async_api.expect
    path = tmp_path / "claude" / "projects" / "-home-aki-long" / "long.jsonl"

    def replies(start: int, count: int) -> list[dict[str, Any]]:
        return [
            {"type": "assistant", "timestamp": "2099-09-04T00:00:01Z", "message": {"content": f"応答{index}"}}
            for index in range(start, start + count)
        ]

    opening = {"type": "user", "timestamp": "2099-09-04T00:00:00Z", "cwd": "/home/aki/long", "message": {"content": "開始"}}
    _append_jsonl(path, [opening, *replies(0, 350)])
    await _wait_record_notification(screen_harness, queue, path)
    await page.set_viewport_size({"width": 1280, "height": 800})
    events = page.locator("#detail details.event")
    await _observe_screen_requests(page, "/api/sessions/detail")
    await page.goto(screen_harness.base_url + "/")
    await page.wait_for_function("window.__screenRequests.completed['/api/sessions/detail'] > 0")
    await expect(events.first).to_be_attached()
    await expect(page.locator("#screen-sessions")).to_be_hidden()
    assert await events.count() == 100

    latest = {"id": "latest", "content": "応答350", "usage": {"input_tokens": 12345, "output_tokens": 6}}
    _append_jsonl(path, [{**replies(350, 1)[0], "message": latest}, {**opening, "message": {"content": "追記"}}])
    await expect(page.locator("#session-record-facts")).to_contain_text("12,345")
    assert await events.count() == 100
    await page.locator("nav.app-nav:visible").get_by_role("link", name="セッション", exact=True).click()
    await expect(events.first).to_be_visible()
    assert await events.count() == 100
    await page.evaluate(_SCROLL_DETAIL_TO_END_JS)
    await expect(events).to_have_count(200)


@pytest.mark.asyncio(loop_scope="session")
async def test_session_detail_follows_the_tail_while_reading_the_latest_events(
    screen_harness: _ScreenHarness,
    tmp_path: Path,
) -> None:
    queue = await serve_sessions.subscribe(screen_harness.sessions_context.state)
    page = screen_harness.page
    await page.set_viewport_size({"width": 1280, "height": 600})
    path = tmp_path / "claude" / "projects" / "-home-aki-tail" / "tail.jsonl"
    records: list[dict[str, Any]] = [
        {"type": "user", "timestamp": "2026-09-04T00:00:00Z", "cwd": "/home/aki/tail", "message": {"content": "開始"}}
    ]
    records += [
        {"type": "assistant", "timestamp": "2026-09-04T00:00:01Z", "message": {"content": f"応答{index}"}}
        for index in range(40)
    ]
    _append_jsonl(path, records)
    await _wait_record_notification(screen_harness, queue, path)
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator(f"#sessions .session-item[data-path={json.dumps(str(path), ensure_ascii=False)}]").click()
    events = page.locator("#detail details.event")
    await playwright.async_api.expect(events).to_have_count(41)
    await page.evaluate(
        "() => { const main = document.querySelector('#screen-sessions main'); main.scrollTop = main.scrollHeight; }"
    )

    _append_jsonl(path, [{"type": "assistant", "timestamp": "2026-09-04T00:00:02Z", "message": {"content": "末尾の追記"}}])

    await playwright.async_api.expect(events).to_have_count(42, timeout=5000)
    await page.wait_for_function(f"({_DETAIL_DISTANCE_FROM_END_JS})() <= 1")
    await playwright.async_api.expect(page.get_by_role("button", name=re.compile("新しいイベント"))).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_session_empty_state_distinguishes_records_without_user_messages(
    screen_harness: _ScreenHarness,
    tmp_path: Path,
) -> None:
    shutil.rmtree(tmp_path / "claude")
    shutil.rmtree(tmp_path / "codex")
    _append_jsonl(tmp_path / "claude" / "projects" / "-home-aki-silent" / "silent.jsonl", [{"type": "permission-mode"}])
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")

    empty = page.locator("#sessions-empty")
    await playwright.async_api.expect(empty).to_be_visible()
    await playwright.async_api.expect(empty).to_contain_text("ユーザーの発話を含むセッション記録はまだありません")


@pytest.mark.asyncio(loop_scope="session")
async def test_session_without_user_message_appears_after_first_message(
    screen_harness: _ScreenHarness,
    tmp_path: Path,
) -> None:
    silent_claude = tmp_path / "claude" / "projects" / "-home-aki-silent" / "silent.jsonl"
    _append_jsonl(silent_claude, [{"type": "permission-mode", "cwd": "/home/aki/silent-claude"}])
    silent_codex = tmp_path / "codex" / "sessions" / "2026" / "09" / "05" / "rollout-2026-09-05T00-00-00-silent.jsonl"
    _append_jsonl(silent_codex, [{"type": "session_meta", "payload": {"cwd": "/home/aki/silent-codex"}}])
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    items = page.locator("#sessions .session-item")
    await playwright.async_api.expect(items).to_have_count(2)
    listing = page.locator("#sessions")
    await playwright.async_api.expect(listing.locator(".session-cwd", has_text="aki/silent")).to_have_count(0)

    _append_jsonl(silent_claude, [{"type": "user", "timestamp": "2026-09-05T00:00:00Z", "message": {"content": "今から"}}])
    _append_jsonl(silent_codex, [{"type": "response_item", "payload": {"type": "message", "role": "user", "content": []}}])

    await playwright.async_api.expect(items).to_have_count(4, timeout=5000)
    await playwright.async_api.expect(listing.locator(".session-cwd", has_text="aki/silent-claude")).to_have_count(1)
    await playwright.async_api.expect(listing.locator(".session-cwd", has_text="aki/silent-codex")).to_have_count(1)


@routed_responses
@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "一覧の取得失敗と、選択した記録の取得失敗・消失を、実ブラウザーの画面操作で起こし、区別できる表示"
        "を確かめる。実ブラウザーの観測とトレース回収が必要（CPU最大実測0.509秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("failure", ["list", "detail", "disappeared", "disappeared-narrow"])
async def test_session_failures_preserve_host_engine_and_record(screen_harness: _ScreenHarness, failure: str) -> None:
    harness = screen_harness
    page = harness.page
    narrow = failure == "disappeared-narrow"
    if narrow:
        failure = "disappeared"
        await page.set_viewport_size({"width": 390, "height": 600})
    failing = _CountedRoute(lambda route: route.fulfill(status=503, json={"error": "同じ失敗"}))
    if failure == "list":
        await page.route("**/api/sessions/list", failing)
    elif failure == "detail":
        await page.route("**/api/sessions/detail?*", failing)
    await page.goto(harness.base_url + "/sessions")
    if failure == "list":
        await _wait_read_retry(lambda: failing.count)
        alert = page.locator("#update-status")
        await playwright.async_api.expect(alert).to_contain_text("セッション一覧を取得できません。")
        return
    item = page.locator('#sessions .session-item[data-engine="claude"]').first
    path = await item.get_attribute("data-path")
    assert path is not None
    await item.click()
    if failure == "disappeared":
        await page.locator("#detail .event").first.wait_for(state="visible")
        await page.locator("#detail-title").focus()
        await page.route(
            "**/api/sessions/list", lambda route: route.fulfill(json={"sessions": [], "warnings": [], "roots": []})
        )
        Path(path).unlink()
        await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    if failure == "detail":
        await _wait_read_retry(lambda: failing.count)
        await playwright.async_api.expect(page.locator("#update-status")).to_contain_text("セッションの詳細を取得できません。")
        return
    alert = page.get_by_role("status").filter(has_text="選択したセッション記録は見つかりません。")
    await playwright.async_api.expect(alert).to_contain_text("セッション / browser-test / Claude")
    await playwright.async_api.expect(alert).to_contain_text(path)
    await playwright.async_api.expect(alert).to_contain_text("見つかりません" if failure == "disappeared" else "取得できません")
    if failure == "disappeared":
        await playwright.async_api.expect(alert).to_contain_text("削除されたか、移動先を特定できません。")
        await playwright.async_api.expect(alert).to_contain_text("一覧から記録を選び直してください。")
        status = page.locator("#sessions-selection-status")
        await playwright.async_api.expect(alert).to_have_text(re.compile(r"^選択したセッション記録は見つかりません。"))
        await playwright.async_api.expect(alert).to_be_visible()
        await playwright.async_api.expect(alert).to_be_focused()
        if narrow:
            await playwright.async_api.expect(status).to_be_visible()
            await playwright.async_api.expect(page.locator("#sessions-filter-scope")).to_be_hidden()
        else:
            await playwright.async_api.expect(status).to_be_hidden()
        await playwright.async_api.expect(page.locator('#sessions [aria-current="true"]')).to_have_count(0)


_CODEX_NAME = "rollout-2026-09-01T00-00-00-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl"


async def _open_codex_session(page: playwright.async_api.Page, base_url: str) -> Path:
    await page.goto(base_url + "/sessions")
    item = page.locator('#sessions .session-item[data-engine="codex"]')
    await item.click()
    await playwright.async_api.expect(page.locator("#detail")).to_contain_text("Codexの発話")
    path = await item.get_attribute("data-path")
    assert path is not None and path.endswith(_CODEX_NAME)
    return Path(path)


async def _expect_selected_codex_path(page: playwright.async_api.Page, path: Path) -> None:
    selected = page.locator('#sessions .session-item[aria-current="true"]')
    await playwright.async_api.expect(selected).to_have_attribute("data-path", str(path), timeout=10000)
    await playwright.async_api.expect(page).to_have_url(re.compile("path=" + re.escape(quote_plus(str(path)))))
    await playwright.async_api.expect(page.locator("#detail")).to_contain_text("Codexの発話")
    await playwright.async_api.expect(page.locator("#sessions-selection-status")).to_be_empty()


@pytest.mark.cpu_limit(
    1.5,
    reason="選択中のCodexの記録をアーカイブ・解除で移し、実ブラウザーで選択とURLの追従を確かめる。実ブラウザーの観測が必要。",
)
@pytest.mark.asyncio(loop_scope="session")
async def test_selected_codex_session_follows_archive_and_unarchive(screen_harness: _ScreenHarness, tmp_path: Path) -> None:
    page = screen_harness.page
    active = await _open_codex_session(page, screen_harness.base_url)
    archived = tmp_path / "codex" / "archived_sessions" / _CODEX_NAME
    archived.parent.mkdir(parents=True, exist_ok=True)

    for source, target in ((active, archived), (archived, active)):
        source.replace(target)
        await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        await _expect_selected_codex_path(page, target)
    await playwright.async_api.expect(page.locator("#sessions .session-item")).to_have_count(2)


@routed_responses
@pytest.mark.cpu_limit(
    1.5,
    reason="一覧から選択中の記録が外れた時に、記録を読み直して選択を保つことを実ブラウザーで確かめる。実ブラウザーの観測が必要。",
)
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("archived", [False, True])
async def test_selected_session_survives_a_list_without_it(
    screen_harness: _ScreenHarness, tmp_path: Path, archived: bool
) -> None:
    page = screen_harness.page
    await page.route("**/api/updates", lambda route: route.abort())
    active = await _open_codex_session(page, screen_harness.base_url)
    detail_requests: list[str] = []
    page.on("request", lambda request: detail_requests.append(request.url) if "/api/sessions/detail?" in request.url else None)

    async def without_codex(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        payload = await response.json()
        payload["sessions"] = [entry for entry in payload["sessions"] if entry["engine"] != "codex"]
        await route.fulfill(response=response, json=payload)

    await page.route("**/api/sessions/list", without_codex)
    target = active
    if archived:
        target = tmp_path / "codex" / "archived_sessions" / _CODEX_NAME
        target.parent.mkdir(parents=True, exist_ok=True)
        active.replace(target)
    async with (
        page.expect_response(lambda response: "/api/sessions/list" in response.url),
        page.expect_response(lambda response: "/api/sessions/detail?" in response.url),
    ):
        await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    await playwright.async_api.expect(page.locator("#sessions .session-item")).to_have_count(1)
    await playwright.async_api.expect(page).to_have_url(re.compile("path=" + re.escape(quote_plus(str(target)))))
    await playwright.async_api.expect(page.locator("#detail")).to_contain_text("Codexの発話")
    await playwright.async_api.expect(page.locator("#detail")).not_to_contain_text("見つかりません")
    await playwright.async_api.expect(page.locator("#sessions-selection-status")).to_be_empty()
    await page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => setTimeout(resolve, 0)))")
    assert len(detail_requests) == 1, detail_requests


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_session_list_failure_tells_whether_content_is_shown_and_retries(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    failing = True
    requested = 0
    held: asyncio.Event | None = None
    entered = asyncio.Event()

    async def listing(route: playwright.async_api.Route) -> None:
        nonlocal requested
        requested += 1
        fails = failing
        if held is not None:
            entered.set()
            await held.wait()
        if fails:
            await route.fulfill(status=403, json={"error": "模擬の拒否"})
        else:
            await route.continue_()

    await page.route("**/api/sessions/list", listing)
    async with _hold_event_subscription(page):
        await page.goto(screen_harness.base_url + "/sessions", wait_until="domcontentloaded")
        expect = playwright.async_api.expect
        banner = page.locator("#update-status")
        items = page.locator("#sessions .session-item")
        await expect(banner).to_contain_text("セッション一覧を取得できません。")
        await expect(banner).to_contain_text("まだ表示できていない内容があります。")
        await expect(page.locator("#sessions-list-loading")).to_be_hidden()
        await expect(items).to_have_count(0)

        # 先に応答を止めてから回復させる。逆の順では、自動の読み直しが成功して、押す前にボタンが消える。
        # pyfltr: allow-comment(判断の理由)
        held = asyncio.Event()
        before = requested
        failing = False
        try:
            await banner.get_by_role("button", name="再取得").click()
            await entered.wait()
            await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            assert requested == before + 1
        finally:
            held.set()
        await expect(items).to_have_count(2)
        await expect(banner).to_be_hidden()
        while requested < before + 2:
            await asyncio.sleep(0.01)

        failing = True
        await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        await expect(banner).to_contain_text("表示は最新でないことがあります。")
        await expect(items).to_have_count(2)


@pytest.mark.asyncio(loop_scope="session")
async def test_session_connection_failure_uses_shared_status_and_recovers(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.add_init_script("""
        const NativeSource = window.EventSource;
        window.EventSource = class extends NativeSource {
          constructor(url) {
            super(url);
            if (url.endsWith("/api/updates")) window.sessionSource = this;
          }
        };
    """)
    await page.goto(screen_harness.base_url + "/sessions")
    await playwright.async_api.expect(page.locator("#sessions .session-item")).to_have_count(2)
    await page.evaluate("""() => {
        window.sessionSource.close();
        window.sessionSource.dispatchEvent(new Event("error"));
    }""")
    banner = page.locator("#update-status")
    await playwright.async_api.expect(banner).to_be_hidden()
    await page.wait_for_function("window.sessionSource.readyState === EventSource.OPEN")
    await playwright.async_api.expect(banner).to_be_hidden()
    _append_jsonl(
        screen_harness.root.parent / "claude" / "projects" / "-home-aki-reconnected" / "reconnected.jsonl",
        [{"type": "user", "timestamp": "2026-09-05T00:00:00Z", "message": {"content": "つなぎ直した後の追加"}}],
    )
    await playwright.async_api.expect(page.locator("#sessions .session-item")).to_have_count(3)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(2, reason="隔離したserveをブラウザーで操作して再描画のフォーカスを観測する")
@pytest.mark.parametrize("control", ["back", "link", "subagent-item", "body-link"])
async def test_focused_session_control_survives_append(screen_harness: _ScreenHarness, tmp_path: Path, control: str) -> None:
    parent = tmp_path / "claude" / "projects" / "-home-aki-long" / "parent.jsonl"
    records = [{"type": "user", "timestamp": "2026-09-04T00:00:00Z", "cwd": "/home/aki/long", "message": {"content": "開始"}}]
    records.append(
        {
            "type": "assistant",
            "timestamp": "2026-09-04T00:00:01Z",
            "message": {"content": [{"type": "text", "text": "[本文のリンク](https://example.invalid/fixture)"}]},
        }
    )
    subagents = parent.with_suffix("") / "subagents"
    subagents.mkdir(parents=True, exist_ok=True)
    (subagents / "agent-long.meta.json").write_text(
        json.dumps({"agentType": "Explore", "description": "長い調査", "spawnDepth": 1}, ensure_ascii=False), encoding="utf-8"
    )
    path = subagents / "agent-long.jsonl"
    queue = await serve_sessions.subscribe(screen_harness.sessions_context.state)
    _append_jsonl(parent, records)
    _append_jsonl(path, records)
    await _wait_record_notification(screen_harness, queue, path)
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator(f"#sessions .session-item[data-path={json.dumps(str(parent), ensure_ascii=False)}]").click()
    await page.locator("#detail .subagents > summary").click()
    if control == "subagent-item":
        button = page.locator(".subagent-item", has_text="長い調査")
        changed_path = parent
    else:
        await page.locator(".subagent-item", has_text="長い調査").click()
        button = (
            page.get_by_role("button", name="委譲元の記録へ戻る") if control == "back" else page.locator("a.event-link").first
        )
        if control == "body-link":
            button = page.get_by_role("link", name="本文のリンク", exact=True)
        changed_path = path
    await button.focus()
    await playwright.async_api.expect(button).to_be_focused()
    old = await button.element_handle()
    _append_jsonl(
        changed_path,
        [
            {
                "type": "assistant",
                "timestamp": "2026-09-04T00:00:02Z",
                "message": {"content": [{"type": "text", "text": "追記されたイベント"}]},
            }
        ],
    )
    await playwright.async_api.expect(page.locator("#detail").get_by_text("追記されたイベント")).to_be_attached()
    assert await old.evaluate("element => element.isConnected")
    await playwright.async_api.expect(button).to_be_focused()


@routed_responses
@pytest.mark.parametrize(("terminal", "warm"), [(404, False), (403, True)])
@pytest.mark.asyncio(loop_scope="session")
async def test_session_retry_reports_terminal_failure(screen_harness: _ScreenHarness, terminal: int, warm: bool) -> None:
    page = screen_harness.page
    async with _hold_event_subscription(page):
        await page.goto(screen_harness.base_url + "/sessions")
        item = page.locator("#sessions .session-item").first
        if warm:
            await item.click()
        await page.locator("#detail .event").first.wait_for(state="visible")
        calls = 0

        async def inject(route):
            nonlocal calls
            calls += 1
            await route.fulfill(status=503 if calls <= 2 else terminal, json={})

        await page.route("**/api/sessions/detail?*", inject)
        if warm:
            await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        else:
            await item.click()
        if terminal == 404:
            notice = page.get_by_role("status").filter(has_text="選択したセッション記録は見つかりません。")
            await playwright.async_api.expect(notice).to_be_visible(timeout=15000)
        else:
            await playwright.async_api.expect(page.locator("#detail")).to_contain_text(
                "アクセスが拒否されました", timeout=15000
            )
        await playwright.async_api.expect(page.locator("#update-status")).to_be_hidden()
        assert calls == 3
