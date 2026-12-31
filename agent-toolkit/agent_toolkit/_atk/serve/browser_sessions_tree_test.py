import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._testing import session_tree
from agent_toolkit._testing.serve_browser_harness_support import _ScreenHarness, _write_entries
from agent_toolkit._testing.serve_browser_layout_support import measure, measure_all
from agent_toolkit._testing.serve_browser_sessions_support import (
    _LEGACY_REMOTE_HOST,
    _NEW_REMOTE_HOST,
    _RemoteSessionsHarness,
    _show_all_events,
)
from agent_toolkit._testing.serve_browser_support import _browser_app, _isolate_screen_server, _serve
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.asyncio(loop_scope="session")
async def test_subagent_records_open_from_the_parent_detail(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    await harness.page.goto(harness.base_url + "/sessions")
    await harness.page.locator('#sessions .session-item[data-engine="claude"]').click()
    await _show_all_events(harness.page)

    items = harness.page.locator(".subagent-item")
    await playwright.async_api.expect(items.first).to_be_hidden()
    await harness.page.locator("#detail .subagents > summary").click()
    await items.first.wait_for(state="visible")
    assert await items.count() == 2
    assert "所在の調査" in await items.nth(0).inner_text()
    assert "設計の検討" in await items.nth(1).inner_text()

    assert not await items.nth(0).is_disabled()
    assert await items.nth(1).is_disabled()

    offsets = [
        await measure(items.nth(index), "(element) => parseFloat(getComputedStyle(element).paddingLeft)") for index in (0, 1)
    ]
    assert offsets[1] > offsets[0]

    assert await harness.page.locator("#detail .detail-back").count() == 0
    await items.nth(0).click()
    await harness.page.locator("#detail .event").first.wait_for(state="visible")
    assert "サブエージェントの発話" in await harness.page.locator("#detail").inner_text()
    assert await harness.page.locator("#detail .detail-back").inner_text() == "委譲元の記録へ戻る"

    await harness.page.locator("#detail .detail-back").click()
    await playwright.async_api.expect(harness.page.locator("#detail")).to_contain_text("Claudeの発話")
    assert await harness.page.locator("#detail .detail-back").count() == 0


@pytest.mark.asyncio(loop_scope="session")
async def test_remote_subagents_are_shown_or_reported_as_unavailable(
    remote_sessions_harness: _RemoteSessionsHarness,
) -> None:
    harness = remote_sessions_harness
    await harness.page.goto(harness.base_url + "/sessions")
    await harness.page.locator("#sessions .session-item").nth(1).wait_for(state="visible")

    await harness.page.locator(f'#sessions .session-item[data-host="{_NEW_REMOTE_HOST}"]').click()
    await harness.page.locator("#detail .subagents > summary").click()
    await harness.page.locator(".subagent-item").first.wait_for(state="visible")
    assert "リモートの調査" in await harness.page.locator("#detail").inner_text()
    assert await harness.page.locator("#detail .unavailable").count() == 0

    await harness.page.locator(f'#sessions .session-item[data-host="{_LEGACY_REMOTE_HOST}"]').click()
    await harness.page.locator("#detail .unavailable").first.wait_for(state="visible")
    assert "サブエージェントの一覧を取得できません" in await harness.page.locator("#detail").inner_text()
    assert await harness.page.locator(".subagent-item").count() == 0


@pytest.mark.asyncio(loop_scope="session")
async def test_session_tree_expands_one_branch_and_retains_keyboard_focus(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    rows = page.locator("#sessions .session-tree-row")
    await playwright.async_api.expect(rows).to_have_count(2)
    heights = await measure_all(rows, "nodes => nodes.map(node => node.getBoundingClientRect().height)")
    assert max(heights) - min(heights) < 1
    parent = rows.filter(has=page.locator('.session-item[data-engine="claude"]'))
    toggle = parent.locator(".session-tree-toggle")
    field = page.locator("#sessions-filter")
    await field.fill("browser-test")
    await playwright.async_api.expect(rows).to_have_count(3)
    await playwright.async_api.expect(toggle).to_be_hidden()
    await field.fill("")
    await playwright.async_api.expect(toggle).to_be_visible()
    await toggle.focus()
    await page.keyboard.press("Enter")
    await playwright.async_api.expect(toggle).to_have_attribute("aria-expanded", "true")
    await playwright.async_api.expect(rows).to_have_count(3)
    child = rows.filter(has=page.locator('.session-item[data-path$="agent-first.jsonl"]'))
    await playwright.async_api.expect(child).to_have_attribute("aria-level", "2")
    child_button = child.locator(".session-item")
    await child_button.focus()
    await page.keyboard.press("Enter")
    await playwright.async_api.expect(child_button).to_be_focused()
    await playwright.async_api.expect(child_button).to_have_attribute("aria-current", "true")
    await toggle.focus()
    await page.keyboard.press("Enter")
    await playwright.async_api.expect(toggle).to_have_attribute("aria-expanded", "false")
    await playwright.async_api.expect(rows).to_have_count(2)

    # 折り畳んで開いている会話の行が隠れても、どの会話の子を読んでいるか一覧で分かるようにする。
    # pyfltr: allow-comment(判断の理由)
    selected = page.locator('#sessions .session-item[aria-current="true"]')
    parent_path = await parent.locator(".session-item").get_attribute("data-path")
    child_path = await _opened_path(page)
    assert child_path != parent_path
    await playwright.async_api.expect(selected).to_have_count(1)
    await playwright.async_api.expect(selected).to_have_attribute("data-path", parent_path or "")
    await page.reload()
    await playwright.async_api.expect(rows).to_have_count(2)
    await playwright.async_api.expect(selected).to_have_attribute("data-path", parent_path or "")
    await toggle.click()
    await playwright.async_api.expect(selected).to_have_count(1)
    await playwright.async_api.expect(selected).to_have_attribute("data-path", child_path)


async def _opened_path(page: playwright.async_api.Page) -> str:
    return parse_qs(urlsplit(page.url).query)["path"][0]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(0.75, reason="各起動経路の記録と親子の表示を実サーバーで照合する。CI実測は0.533秒。")
async def test_session_tree_places_children_of_every_launch_source_under_parents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser: playwright.async_api.Browser,
) -> None:
    _isolate_screen_server(tmp_path, monkeypatch)
    _write_entries(tmp_path)
    state_dir = tmp_path / "state" / "agent-toolkit"
    tree = session_tree.write_session_tree(tmp_path / "claude", tmp_path / "codex", state_dir)
    delegated_child = None
    body_query = '引用符 "abc" と逆斜線 \\ 終端'
    for path in tree.paths.values():
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        result = next((record["toolUseResult"] for record in records if "toolUseResult" in record), None)
        if isinstance(result, dict):
            delegated_child = result["session_id"]
            result["label"] = "exec-lane-search"
            records.append(
                {
                    "type": "assistant",
                    "message": {"content": f"exec-lane-search {body_query}"},
                }
            )
            records.append(
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "tool_use", "id": "lookup", "name": "document_lookup_demo", "input": {}}]},
                }
            )
            path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            break
    assert delegated_child is not None
    monkeypatch.setattr(serve_sessions, "MAX_LIST_ENTRIES", session_tree.TOTAL_ENTRIES - 1)
    plans_root = tmp_path / "plans"
    plans_root.mkdir()
    app = _browser_app(
        tmp_path,
        plans_root,
        state_dir=state_dir,
    )
    async with _serve(app, browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/sessions")
        rows = page.locator("#sessions .session-tree-row")
        parents = set(tree.expected_parents.values())
        await playwright.async_api.expect(rows).to_have_count(session_tree.TOTAL_ENTRIES - len(tree.expected_parents))
        top_level = page.locator('#sessions .session-tree-row[aria-level="1"] .session-item')
        top_paths = [await item.get_attribute("data-path") for item in await top_level.all()]
        assert set(top_paths) == parents
        for parent_path in sorted(parents):
            parent_row = rows.filter(has=page.locator(f'.session-item[data-path="{parent_path}"]'))
            await parent_row.locator(".session-tree-toggle").click()
        await playwright.async_api.expect(rows).to_have_count(session_tree.TOTAL_ENTRIES)
        for child_path in tree.expected_parents:
            child_row = rows.filter(has=page.locator(f'.session-item[data-path="{child_path}"]'))
            await playwright.async_api.expect(child_row).to_have_attribute("aria-level", "2")

        field = page.locator("#sessions-filter")
        await field.fill("exec-lane-search")
        await playwright.async_api.expect(rows).to_have_count(2)
        child = page.locator(f'.session-item[data-path*="{delegated_child}"]')
        await playwright.async_api.expect(child.get_by_text("exec-lane-search", exact=True)).to_be_visible()

        async def list_without_label(route: playwright.async_api.Route) -> None:
            response = await route.fetch()
            payload = await response.json()
            for entry in payload["sessions"]:
                if entry.get("label") == "exec-lane-search":
                    entry["label"] = None
            await route.fulfill(response=response, json=payload)

        await page.route("**/api/sessions/list", list_without_label)
        async with page.expect_response("**/api/sessions/search") as requested:
            await page.evaluate('document.dispatchEvent(new Event("visibilitychange"))')
        await page.unroute("**/api/sessions/list", list_without_label)
        assert (await requested.value).ok
        await playwright.async_api.expect(rows).to_have_count(1)

        async with page.expect_response("**/api/sessions/search") as requested:
            await field.fill(body_query)
        assert (await requested.value).ok
        await playwright.async_api.expect(rows).to_have_count(1)

        async with page.expect_response("**/api/sessions/search") as requested:
            await field.fill("document_lookup_demo")
        assert (await requested.value).ok
        await playwright.async_api.expect(rows).to_have_count(1)

        await field.fill("")
        await playwright.async_api.expect(rows).to_have_count(session_tree.TOTAL_ENTRIES)
        async with page.expect_response("**/api/sessions/search") as requested:
            await field.fill("存在しない検索語")
        assert (await requested.value).ok
        empty_message = page.locator("#sessions-empty p")
        await playwright.async_api.expect(empty_message).to_be_visible()
        await playwright.async_api.expect(empty_message).to_have_text("一致するセッションはありません。")
        new_record = tmp_path / "claude" / "projects" / "search" / "newly-listed.jsonl"
        new_record.parent.mkdir()
        records = [
            {"type": "user", "timestamp": "2026-12-01T00:00:00Z", "message": {"content": "新しい記録"}},
            {"type": "assistant", "message": {"content": "存在しない検索語"}},
        ]
        async with page.expect_response("**/api/sessions/search") as requested:
            new_record.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        assert (await requested.value).ok
        await playwright.async_api.expect(page.locator('.session-item[data-path$="newly-listed.jsonl"]')).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_session_tree_aligns_rows_without_children(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    rows = page.locator("#sessions .session-tree-row")
    await playwright.async_api.expect(rows).to_have_count(2)
    parent = rows.filter(has=page.locator(".session-tree-toggle[aria-expanded]"))
    leaf = rows.filter(has=page.locator(".session-tree-leaf"))
    await playwright.async_api.expect(parent).to_have_count(1)
    await playwright.async_api.expect(leaf).to_have_count(1)
    marker = leaf.locator(".session-tree-leaf")
    await playwright.async_api.expect(marker).to_be_empty()
    await playwright.async_api.expect(marker).to_have_attribute("aria-hidden", "true")
    assert await marker.evaluate("(element) => element.tagName") == "SPAN"
    assert await leaf.locator("button.session-tree-toggle").count() == 0

    await leaf.locator(".session-item").focus()
    await page.keyboard.press("Shift+Tab")
    focused_class = await page.evaluate("() => document.activeElement.className")
    assert "session-tree-leaf" not in focused_class
