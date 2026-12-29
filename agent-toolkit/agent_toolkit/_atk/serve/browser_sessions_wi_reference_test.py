import datetime
import re
from urllib.parse import parse_qs, urlencode, urlsplit

import playwright.async_api
import pytest

from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measure_all
from agent_toolkit._testing.serve_browser_sessions_support import _show_all_events
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _isolate_screen_server,
    assert_screen_layout,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]
_FILENAME = "20260102-030405-001.md"
_BODY = "参照先の作業項目本文"
_LABEL = f"検索用 <b>記録</b> {_FILENAME}"
_PREVIEW = f"<b>抜粋</b> {_FILENAME} / 20260102-030405-00…"


async def _add_session_references(page: playwright.async_api.Page, *, metadata: bool = False) -> None:
    async def listing(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        payload = await response.json()
        for entry in payload["sessions"]:
            if entry["engine"] == "claude" and not entry.get("parent_path"):
                entry["label"] = _LABEL
        await route.fulfill(response=response, json=payload)

    async def detail(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        payload = await response.json()
        if payload.get("engine") == "claude" and payload.get("subagents"):
            payload["events"] = [
                {"kind": "tool_call", "name": "Read", "detail": {"input": {"file_path": _PREVIEW}}},
                {"kind": "tool_result", "text": _PREVIEW},
                {"kind": "injected", "text": _PREVIEW},
                {"kind": "injected", "initial_work": True, "text": f'<atk-auto file="{_FILENAME}">\n配送本文\n</atk-auto>'},
            ]
            if metadata:
                payload["events"][0].update({"line": 1, "ordinal": 0, "timestamp": 1785823210000})
                payload["events"][1].update({"line": 2, "ordinal": 0, "name": "Read"})
                payload["events"].insert(
                    2,
                    {
                        "kind": "user_report",
                        "delivery_status": "delivered",
                        "timestamp": 1785823211000,
                        "line": 3,
                        "ordinal": 0,
                    },
                )
            payload["subagents"][0]["description"] = f"{_PREVIEW} question.md"
            payload["subagents"][1]["description"] = f"記録がない委譲 {_FILENAME}"
        await route.fulfill(response=response, json=payload)

    await page.route("**/api/sessions/list", listing)
    await page.route("**/api/sessions/detail?*", detail)


def _write_reference(harness: _ScreenHarness) -> None:
    wi_entry_files.entry_path(harness.root.parent, _FILENAME).write_text(
        f"---\ntype: awi\nstate: inbox\n---\n\n{_BODY}\n", encoding="utf-8"
    )


async def _open_reference(page: playwright.async_api.Page, link: playwright.async_api.Locator, *, touch: bool = False) -> None:
    expect = playwright.async_api.expect
    await expect(link).to_be_visible()
    if touch:
        await link.tap()
    else:
        await link.click()
    dialog = page.locator(".wi-reference-dialog[open]")
    await expect(dialog).to_contain_text(_BODY)
    await dialog.get_by_role("button", name="閉じる").click()
    await expect(dialog).to_have_count(0)
    assert await link.evaluate("element => !element.parentElement.closest('a, button')")


async def _open_reference_in_new_page(page: playwright.async_api.Page, link: playwright.async_api.Locator) -> None:
    original_url = page.url
    async with page.context.expect_page() as opened:
        await link.click(button="middle")
    popup = await opened.value
    try:
        await playwright.async_api.expect(popup.locator("#detail-dialog")).to_contain_text(_BODY)
        assert parse_qs(urlsplit(popup.url).query)["filename"] == [_FILENAME]
        assert page.url == original_url
        assert await page.locator(".wi-reference-dialog[open]").count() == 0
    finally:
        await popup.close()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(3.0, reason="7箇所のセッション内WI参照リンクの動作を同じサーバーとブラウザーで順に検証する。")
async def test_session_reference_links_keep_their_own_actions(screen_harness: _ScreenHarness) -> None:
    _write_reference(screen_harness)
    page = screen_harness.page
    await _add_session_references(page)
    expect = playwright.async_api.expect

    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator("#sessions-filter").fill("検索用")
    await expect(page.locator('.session-item[data-engine="codex"]')).to_have_count(0)
    row = page.locator(".session-tree-row", has_text=_LABEL)
    assert await row.locator("b").count() == 0
    link = row.get_by_role("link", name=_FILENAME, exact=True)
    original_url = page.url
    await _open_reference(page, link)
    await _open_reference_in_new_page(page, link)
    assert page.url == original_url
    await assert_screen_layout(page)

    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    detail_url = (
        screen_harness.base_url
        + "/sessions?"
        + urlencode({"host": "browser-test", "engine": "claude", "path": record.as_posix(), "view": "all"})
    )
    await page.goto(detail_url)

    initial = page.locator("#detail > .kind-injected[open]")
    await expect(initial.locator(":scope > pre")).to_contain_text(f'<atk-auto file="{_FILENAME}">')
    await expect(initial.locator("details")).to_have_count(0)
    source = initial.locator(":scope > pre").get_by_role("link", name=_FILENAME, exact=True)
    await _open_reference(page, source)
    await _open_reference_in_new_page(page, source)
    await expect(initial).to_have_attribute("open", "")
    await assert_screen_layout(page)

    for surface in ("tool_call", "tool_result", "injected"):
        block = page.locator(f"#detail > .kind-{surface}").first
        summary = block.locator(":scope > summary")
        await expect(summary).to_contain_text(_PREVIEW)
        assert await summary.locator("b").count() == 0
        link = summary.get_by_role("link", name=_FILENAME, exact=True)
        await expect(summary.get_by_role("link", name="20260102-030405-00…")).to_have_count(0)
        assert not await block.evaluate("element => element.open")
        await _open_reference(page, link)
        await _open_reference_in_new_page(page, link)
        assert not await block.evaluate("element => element.open")
        await summary.locator(".event-kind").click()
        await expect(block).to_have_attribute("open", "")
        await assert_screen_layout(page)

    delegates = page.locator("#detail .subagents")
    await delegates.locator(":scope > summary").click()
    rows = delegates.locator(".subagent-reference-row")
    await expect(rows).to_have_count(2)
    await expect(rows.first.get_by_role("link", name="question.md", exact=True)).to_be_visible()
    for surface, subagent_row in (("missing", rows.last), ("delegate", rows.first)):
        description = subagent_row.get_by_role("link", name=_FILENAME, exact=True)
        await _open_reference(page, description)
        await _open_reference_in_new_page(page, description)
        assert await page.locator(".detail-back").count() == 0
        if surface == "missing":
            await expect(subagent_row.get_by_role("button")).to_be_disabled()
            await assert_screen_layout(page)
        else:
            await assert_screen_layout(page)
            await subagent_row.get_by_role("button").click()
            await expect(page.locator(".detail-back")).to_be_visible()
            await expect(page.locator("#detail")).to_contain_text("サブエージェントの発話")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_compact_rows_show_hosts_and_dates_beside_the_same_wi(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.clock.set_fixed_time(datetime.datetime(2026, 12, 3, tzinfo=datetime.UTC))
    entries = [
        {
            "engine": "claude",
            "host": host,
            "cwd": "/work/same",
            "label": _FILENAME,
            "started_at": 1785823210000,
            "path": f"/work/same/{host}.jsonl",
        }
        for host in ("dev-win-laptop-01", "dev-win-laptop-02")
    ]
    entries.append(
        {**entries[0], "host": "host-C", "cwd": "/work/other", "label": "長い作業名" * 30, "path": "/work/other/record.jsonl"}
    )
    entries.extend(
        {**entries[0], "host": host, "started_at": 1754287210000, "path": host + ".jsonl"} for host in ("desk-001", "desk-002")
    )
    entries.extend(
        {**entries[0], "host": "host-C", "label": "", "cwd": f"/home/aki/work/dotfiles-branch-{part}", "path": part + ".jsonl"}
        for part in ("a", "b")
    )

    async def listing(route: playwright.async_api.Route) -> None:
        await route.fulfill(json={"sessions": entries, "warnings": []})

    await page.route("**/api/sessions/list", listing)
    await page.set_viewport_size({"width": 390, "height": 900})
    await page.goto(screen_harness.base_url + "/sessions")
    rows = page.locator("#sessions .session-tree-row")
    await playwright.async_api.expect(rows).to_have_count(7)
    for width in (320, 390, 1440):
        await page.set_viewport_size({"width": width, "height": 900})
        heights = await measure_all(rows, "rows => rows.map(row => row.getBoundingClientRect().height)")
        assert len(set(heights)) == 1
        for suffix, date in (("p-01", "2026-08-04 15:00"), ("p-02", "2026-08-04 15:00"), ("-001", "2025-"), ("-002", "2025-")):
            tail = page.locator(".session-host > :last-child").get_by_text(suffix, exact=True)
            row = rows.filter(has=tail)
            await playwright.async_api.expect(row.locator(".session-meta")).to_be_visible()
            await playwright.async_api.expect(row.locator(".session-meta")).to_contain_text(date)
            bounds = await measure(
                row.locator(".session-host > :last-child"),
                """node => {
                const tail = node.getBoundingClientRect();
                const host = node.closest('.session-meta').getBoundingClientRect();
                return {tail: tail.toJSON(), host: host.toJSON(), text: node.scrollWidth};
            }""",
            )
            assert 0 < bounds["text"] <= bounds["tail"]["width"] + 0.5 and bounds["tail"]["left"] >= bounds["host"]["left"], (
                width,
                suffix,
                bounds,
            )
            assert bounds["tail"]["right"] <= bounds["host"]["right"], (width, suffix, bounds)
            await playwright.async_api.expect(row.get_by_role("link", name=_FILENAME, exact=True)).to_be_in_viewport()
        for suffix in ("branch-a", "branch-b"):
            directory = rows.locator(".session-directory").filter(has_text=suffix)
            assert await measure(
                directory,
                """(node, suffix) => {
                const text = node.firstElementChild.firstChild;
                const range = document.createRange();
                range.setStart(text, text.length - suffix.length);
                range.setEnd(text, text.length);
                const tail = range.getBoundingClientRect();
                const box = node.getBoundingClientRect();
                return tail.left >= box.left && tail.right <= box.right;
            }""",
                suffix,
            )


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_session_reference_links_are_independent_on_touch(screen_harness: _ScreenHarness) -> None:
    _write_reference(screen_harness)
    browser = screen_harness.page.context.browser
    assert browser is not None
    touch = await browser.new_context(has_touch=True, is_mobile=True, viewport={"width": 320, "height": 915})
    try:
        page = await touch.new_page()
        await _add_session_references(page, metadata=True)
        await page.goto(screen_harness.base_url + "/sessions")
        summary = page.locator("#sessions .session-tree-row", has_text=_LABEL)
        await _open_reference(page, summary.get_by_role("link", name=_FILENAME, exact=True), touch=True)
        await summary.get_by_role("link", name=f"セッションを開く: {_LABEL}").tap()
        await _show_all_events(page)
        await page.evaluate(
            "() => document.querySelectorAll('#detail details.event[open]').forEach(node => { node.open = false; })"
        )
        block = page.locator("#detail .kind-tool_call")
        heading = block.locator(":scope > summary")
        await heading.wait_for(state="visible")
        headings = page.locator("#detail .event:not([open]) > summary")
        heights = await measure_all(headings, "nodes => nodes.map(node => node.getBoundingClientRect().height)")
        assert len(heights) > 1
        assert len(set(heights)) == 1
        kind = heading.locator(".event-kind")
        assert await measure(kind, "node => node.scrollWidth <= node.clientWidth")
        permalink = heading.get_by_role("link", name="この発話を開く")
        assert await measure(
            permalink,
            """node => {
            const link = node.getBoundingClientRect();
            const heading = node.closest('summary').getBoundingClientRect();
            return link.width > 0 && link.left >= heading.left && link.right <= heading.right;
        }""",
        )
        await _open_reference(page, heading.get_by_role("link", name=_FILENAME, exact=True), touch=True)
        assert not await block.evaluate("element => element.open")
        result_heading = page.locator("#detail .kind-tool_result > summary")
        await _open_reference(page, result_heading.get_by_role("link", name=_FILENAME, exact=True), touch=True)
        await heading.locator(".event-time").tap()
        await playwright.async_api.expect(block).to_have_attribute("open", "")
        await permalink.tap()
        await playwright.async_api.expect(page).to_have_url(re.compile(r"[?&]line=1(?:&|$)"))
        report = page.locator("#detail .kind-user_report > summary")
        await report.locator(".event-kind").tap()
        await playwright.async_api.expect(report.locator(".event-kind")).to_have_text("ユーザーへの報告（成功）")
        await playwright.async_api.expect(report.locator(".report-recipient")).to_be_hidden()
        report_link = report.get_by_role("link", name="この発話を開く")
        assert await measure(
            report_link,
            """node => {
            const link = node.getBoundingClientRect();
            const heading = node.closest('summary').getBoundingClientRect();
            return link.width > 0 && link.left >= heading.left && link.right <= heading.right;
        }""",
        )
        await report_link.tap()
        await playwright.async_api.expect(page).to_have_url(re.compile(r"[?&]line=3(?:&|$)"))
    finally:
        await touch.close()
