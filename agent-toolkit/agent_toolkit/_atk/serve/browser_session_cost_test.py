import asyncio
import contextlib
import json
import urllib.parse
from pathlib import Path
from typing import Any

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._testing import session_tree
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
    _valid_diagram_markdown,
    _write_entries,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _browser_fixture,
    _isolate_screen_server,
    _observe_screen_requests,
    _serve,
    _wait_screen_requests_consumed,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]


def _priced_records(root: Path) -> None:
    parent = next((root / "claude" / "projects").glob("*/*.jsonl"))
    child = parent.with_suffix("") / "subagents" / "agent-first.jsonl"
    delegate = next((root / "codex" / "sessions").rglob("*.jsonl"))
    identity = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    records: list[tuple[Path, list[dict[str, Any]]]] = [
        (
            parent,
            [
                {"type": "user", "timestamp": "2026-09-01T00:00:00Z", "message": {"role": "user", "content": "費用の親"}},
                {
                    "type": "assistant",
                    "timestamp": "2026-09-01T00:00:01Z",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "launch",
                                "name": "mcp__agents_server__start",
                                "input": {"mode": "explore"},
                            }
                        ],
                    },
                },
                {
                    "type": "user",
                    "timestamp": "2026-09-01T00:00:02Z",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "launch", "content": "完了"}],
                    },
                    "toolUseResult": {"session_id": identity},
                },
                {"type": "system", "timestamp": "2026-09-01T00:00:05Z"},
                session_tree.cost_state(3, "2026-09-01T00:00:00Z"),
            ],
        ),
        (
            child,
            [
                {"type": "user", "timestamp": "2026-09-01T00:00:01Z", "message": {"role": "user", "content": "費用の子"}},
                {
                    "type": "assistant",
                    "timestamp": "2026-09-01T00:00:03Z",
                    "message": {
                        "id": "child",
                        "role": "assistant",
                        "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 1000, "output_tokens": 100},
                        "content": [],
                    },
                },
            ],
        ),
        (
            delegate,
            [
                {"type": "session_meta", "timestamp": "2026-09-01T00:00:01Z", "payload": {"id": identity}},
                {"type": "turn_context", "timestamp": "2026-09-01T00:00:01Z", "payload": {"model": "gpt-6-sol"}},
                {
                    "type": "response_item",
                    "timestamp": "2026-09-01T00:00:01Z",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "費用の委譲先"}]},
                },
                {
                    "type": "event_msg",
                    "timestamp": "2026-09-01T00:00:04Z",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {"input_tokens": 100, "output_tokens": 50},
                            "total_token_usage": {"total_tokens": 150},
                        },
                    },
                },
            ],
        ),
    ]
    for path, entries in records:
        path.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")


def _append_usage(delegate: Path) -> None:
    with delegate.open("a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                {
                    "type": "event_msg",
                    "timestamp": "2026-09-01T00:00:06Z",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {"input_tokens": 100, "output_tokens": 50},
                            "total_token_usage": {"total_tokens": 300},
                        },
                    },
                }
            )
            + "\n"
        )


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("width", [320, 1280])
async def test_parent_child_and_delegate_cost_scope(screen_harness: _ScreenHarness, width: int) -> None:
    harness = screen_harness

    await serve_sessions.stop_local_watch_async(harness.sessions_context)
    _priced_records(harness.root.parent)
    page = harness.page
    await _observe_screen_requests(page)
    await page.set_viewport_size({"width": width, "height": 900})
    await page.goto(harness.base_url + "/sessions")
    await page.locator('#sessions .session-item[data-engine="claude"]').first.click()
    await playwright.async_api.expect(page.locator("#detail-usage")).to_contain_text("USD 3.0007")
    await playwright.async_api.expect(page.locator("#detail-usage")).not_to_contain_text("一部未算出")
    await playwright.async_api.expect(page.locator("#session-record-meta")).not_to_contain_text("料金表基準日")
    await playwright.async_api.expect(page.locator("#session-record-meta")).to_contain_text("子孫を含む")
    await page.locator("#detail .subagents > summary").click()
    await page.locator("#detail .subagent-item").first.click()
    await playwright.async_api.expect(page.locator("#detail-usage")).to_contain_text("USD 0.006")
    await playwright.async_api.expect(page.locator("#session-record-meta")).to_contain_text("この記録")
    await page.locator("#detail .detail-back").click()
    await playwright.async_api.expect(page.locator("#detail-usage")).to_contain_text("USD 3.0007")
    await _wait_screen_requests_consumed(page, ("/api/sessions/events",))
    listings = await page.evaluate("window.__screenRequests.completed['/api/sessions/list']")
    delegate = next((harness.root.parent / "codex" / "sessions").rglob("*.jsonl"))
    _append_usage(delegate)
    await serve_sessions.deliver_record(harness.sessions_context.state, "browser-test", "codex", str(delegate))
    await playwright.async_api.expect(page.locator("#detail-usage")).to_contain_text("USD 3.0014")
    assert await page.evaluate("window.__screenRequests.completed['/api/sessions/list']") == listings
    if width == 320:
        await page.locator("#sessions-menu-btn").click()
    await page.locator("#sessions .session-tree-toggle").first.click()
    await page.locator('#sessions .session-item[data-engine="codex"]').click()
    await playwright.async_api.expect(page.locator("#detail-usage")).to_contain_text("USD 0.0014")
    await playwright.async_api.expect(page.locator("#session-record-meta")).to_contain_text("この記録")
    assert not await page.evaluate("document.documentElement.scrollWidth > window.innerWidth")


@pytest.mark.asyncio(loop_scope="session")
async def test_unknown_price_is_not_shown_as_zero(screen_harness: _ScreenHarness) -> None:
    child = next((screen_harness.root.parent / "claude" / "projects").glob("*/*/subagents/*.jsonl"))
    with child.open("a", encoding="utf-8") as stream:
        entry = {"type": "assistant", "message": {"model": "future-sol", "usage": {"input_tokens": 10}}}
        stream.write((json.dumps(entry) + "\n") * 2)
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator('#sessions .session-item[data-engine="claude"]').first.click()
    usage = page.locator("#detail-usage")
    await playwright.async_api.expect(usage).to_contain_text("単価不明 3件")
    await playwright.async_api.expect(usage).to_contain_text("future-sol 2件")
    await playwright.async_api.expect(usage).to_contain_text("モデル名なし 1件")
    assert "$0" not in await usage.inner_text()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_cost_survives_detail_refreshes_while_estimating(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    await serve_sessions.stop_local_watch_async(harness.sessions_context)
    _priced_records(harness.root.parent)
    parent = next((harness.root.parent / "claude" / "projects").glob("*/*.jsonl"))
    page = harness.page
    cost_requests: list[str] = []
    release = asyncio.Event()
    second_request = asyncio.Event()

    async def hold_cost(route: playwright.async_api.Route) -> None:

        if urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query).get("path") != [str(parent)]:
            await route.continue_()
            return
        cost_requests.append(route.request.url)
        if len(cost_requests) >= 2:
            second_request.set()
        await release.wait()
        await route.continue_()

    await page.route("**/api/sessions/cost?*", hold_cost)
    await page.goto(harness.base_url + "/sessions")
    await page.locator('#sessions .session-item[data-engine="claude"]').first.click()
    await playwright.async_api.expect(page.locator("#detail-usage")).to_contain_text("算出中")
    for second in range(6, 9):
        with parent.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    {
                        "type": "user",
                        "timestamp": f"2026-09-01T00:00:0{second}Z",
                        "message": {"role": "user", "content": f"追記{second}"},
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        await serve_sessions.deliver_record(harness.sessions_context.state, "browser-test", "claude", str(parent))
        await playwright.async_api.expect(page.locator("#detail")).to_contain_text(f"追記{second}")
    assert len(cost_requests) == 1
    release.set()
    await playwright.async_api.expect(page.locator("#detail-usage")).to_contain_text("USD 3.0007")

    await asyncio.wait_for(second_request.wait(), timeout=30)
    await playwright.async_api.expect(page.locator("#detail-usage")).to_contain_text("USD 3.0007")
    assert len(cost_requests) == 2


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_opening_another_record_aborts_pending_cost(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    await serve_sessions.stop_local_watch_async(harness.sessions_context)
    _priced_records(harness.root.parent)
    parent = next((harness.root.parent / "claude" / "projects").glob("*/*.jsonl"))
    page = harness.page
    held = asyncio.Event()
    release = asyncio.Event()

    async def hold_parent_cost(route: playwright.async_api.Route) -> None:
        if urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query).get("path") != [str(parent)]:
            await route.continue_()
            return
        held.set()
        await release.wait()
        with contextlib.suppress(playwright.async_api.Error):
            await route.continue_()

    await page.route("**/api/sessions/cost?*", hold_parent_cost)
    try:
        await page.goto(harness.base_url + "/sessions")
        await page.locator('#sessions .session-item[data-engine="claude"]').first.click()
        await asyncio.wait_for(held.wait(), timeout=30)
        await page.locator("#sessions .session-tree-toggle").first.click()
        parent_query = urllib.parse.urlencode({"path": str(parent)})
        async with page.expect_event(
            "requestfailed", predicate=lambda request: "/api/sessions/cost?" in request.url and parent_query in request.url
        ):
            await page.locator('#sessions .session-item[data-engine="codex"]').click()
        await playwright.async_api.expect(page.locator("#detail")).to_contain_text("費用の委譲先")
        await playwright.async_api.expect(page.locator("#detail-usage")).to_contain_text("USD 0.0007")
    finally:
        release.set()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("parent", [True, False])
async def test_direct_session_shows_text_before_list_and_waits_for_cost_scope(
    screen_harness: _ScreenHarness, parent: bool
) -> None:
    harness = screen_harness
    await serve_sessions.stop_local_watch_async(harness.sessions_context)
    _priced_records(harness.root.parent)
    delegate = next((harness.root.parent / "codex" / "sessions").rglob("*.jsonl"))
    path = next((harness.root.parent / "claude" / "projects").glob("*/*.jsonl")) if parent else delegate
    query = urllib.parse.urlencode({"host": "browser-test", "engine": "claude" if parent else "codex", "path": path.as_posix()})
    page = harness.page
    release = asyncio.Event()

    async def hold_list(route: playwright.async_api.Route) -> None:
        await release.wait()
        await route.continue_()

    await page.add_init_script("""
        const Source = window.EventSource;
        window.EventSource = class extends Source {
          constructor(url) {
            super(url);
            if (url.endsWith("/api/sessions/events")) {
              this.addEventListener("message", event => {
                if (JSON.parse(event.data).type === "record") window.recordArrived = true;
              });
            }
          }
        };
    """)
    await page.route("**/api/sessions/list", hold_list)
    expect = playwright.async_api.expect
    usage = page.locator("#detail-usage")
    try:
        async with page.expect_response("**/api/sessions/cost?*") as cost:
            await page.goto(harness.base_url + "/sessions?" + query, wait_until="domcontentloaded")
            await expect(page.locator("#detail")).to_contain_text("費用の親" if parent else "費用の委譲先")
        await (await cost.value).finished()
        await expect(usage).to_have_text("推定費用: 算出中")
        if parent:
            await page.locator("#session-search").fill("費用")
            await expect(page.locator("#detail .event-search-match")).to_have_count(1)
            _append_usage(delegate)
            await serve_sessions.deliver_record(harness.sessions_context.state, "browser-test", "codex", str(delegate))
            await page.wait_for_function("window.recordArrived", timeout=5000)
    finally:
        release.set()
    await expect(usage).to_contain_text("子孫を含む" if parent else "この記録")
    await expect(usage).to_contain_text("USD 3.0014" if parent else "USD 0.0007")
    if parent:
        await expect(page.locator("#detail .event-search-match")).to_have_count(1)
        await expect(page.locator("#session-search")).to_be_focused()
        assert await page.evaluate("CSS.highlights.get('session-search').size > 0")
