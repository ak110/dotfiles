"""操作の前後で、操作していない要素が動かないことを実ブラウザーで確かめる。  pyfltr: allow-comment

入力・読み込み・更新を画面ごとに行う。

設定画面の入力と保存はbrowser_settings_layout_test.pyが確かめる。
"""

import asyncio
import contextlib
import re

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import (
    TOLERANCE,
    assert_aligned,
    assert_identifiers_unbroken,
    assert_unmoved,
    element_boxes,
)
from agent_toolkit._testing.serve_browser_sessions_support import _show_all_events
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
)

pytestmark = [pytest.mark.browser]

_WIDTHS = (1280, 390)


# pyfltr: allow-comment 検索の遅延（250ms）と一覧の読み直しを待つ時間。
_SETTLE_MS = 800


async def _assert_typing_keeps_in_place(
    search: playwright.async_api.Locator, fixed: playwright.async_api.Locator, text: str, context: str
) -> None:
    """入力した直後と入力を消した後の両方で、操作していない要素が動かないことを確かめる。  pyfltr: allow-comment"""
    before = await element_boxes(fixed)
    await search.press_sequentially(text, delay=30)
    await search.page.wait_for_timeout(_SETTLE_MS)
    assert_unmoved(before, await element_boxes(fixed), context=f"{context}の入力の直後")
    await search.fill("")
    await search.page.wait_for_timeout(_SETTLE_MS)
    assert_unmoved(before, await element_boxes(fixed), context=f"{context}の入力を消した後")


async def _assert_wi_search_loading_keeps_in_place(
    search: playwright.async_api.Locator, fixed: playwright.async_api.Locator, text: str, context: str
) -> None:
    """WI一覧の取得を止めた読み込み中と完了後に、操作していない要素が動かないことを確かめる。  pyfltr: allow-comment"""
    page = search.page
    indicator = page.locator("#loading-indicator")
    before = await element_boxes(fixed)
    held = asyncio.Event()
    release = asyncio.Event()

    async def hold_entries(route: playwright.async_api.Route) -> None:
        held.set()
        await release.wait()
        # pyfltr: allow-comment 入力の続きで取り消された要求は、止めを解いた時点で既に処理済みになっている。
        with contextlib.suppress(playwright.async_api.Error):
            await route.continue_()

    await page.route("**/api/entries?*", hold_entries)
    try:
        await search.press_sequentially(text, delay=30)
        await asyncio.wait_for(held.wait(), timeout=5)
        await playwright.async_api.expect(indicator).to_be_visible()
        await playwright.async_api.expect(page.locator("#wi-state-counts")).to_be_hidden()
        assert_unmoved(before, await element_boxes(fixed), context=f"{context}の入力の読み込み中")
    finally:
        release.set()
    await page.unroute("**/api/entries?*", hold_entries)
    await playwright.async_api.expect(indicator).to_be_hidden()
    assert_unmoved(before, await element_boxes(fixed), context=f"{context}の入力の読み込みの完了後")
    await search.fill("")
    await page.wait_for_timeout(_SETTLE_MS)
    await playwright.async_api.expect(indicator).to_be_hidden()


@pytest.mark.parametrize("width", _WIDTHS)
@pytest.mark.cpu_limit(1.5, reason="WI画面で検索の入力と同期を実ブラウザーで行い、前後の位置を比べる")
@pytest.mark.asyncio(loop_scope="session")
async def test_wi_search_typing_and_sync_keep_controls_in_place(screen_harness: _ScreenHarness, width: int) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.goto(screen_harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    controls = page.locator(
        "#screen-wi :is(#refresh-button, #create-button, .wi-display-mode, #search-input, #copy-all-button, .wi-entry-head)"
    )
    # pyfltr: allow-comment 通常表示での入力（条件検索へ移っても条件の欄は開かない）と、条件検索での入力の両方で確かめる。
    for mode in ("通常表示", "条件検索"):
        await page.get_by_role("radio", name=mode, exact=True).click()
        await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
        if mode == "条件検索":
            await playwright.async_api.expect(page.locator("#wi-filter-options")).to_be_visible()
        await _assert_wi_search_loading_keeps_in_place(
            page.locator("#search-input"), controls, "awi", f"WIの{mode}での検索（幅{width}）"
        )
        await _assert_typing_keeps_in_place(page.locator("#search-input"), controls, "awi", f"WIの{mode}での検索（幅{width}）")
    before = await element_boxes(controls)
    refresh = page.locator("#refresh-button")
    # pyfltr: allow-comment 同期の応答を止めて同期中の表示を測り、止めを解いて一覧の読み直しまで終えた後にも測る。
    release = asyncio.Event()

    async def hold_sync(route: playwright.async_api.Route) -> None:
        await release.wait()
        await route.continue_()

    await page.route("**/api/sync", hold_sync)
    try:
        await refresh.click()
        await playwright.async_api.expect(refresh).to_have_attribute("aria-busy", "true")
        await playwright.async_api.expect(refresh).to_be_focused()
        assert_unmoved(before, await element_boxes(controls), context=f"WIの同期中（幅{width}）")
    finally:
        release.set()
    await playwright.async_api.expect(refresh).to_have_attribute("aria-busy", "false")
    await playwright.async_api.expect(refresh).to_be_focused()
    await page.unroute("**/api/sync", hold_sync)
    assert_unmoved(before, await element_boxes(controls), context=f"WIの同期の完了後（幅{width}）")


@pytest.mark.parametrize("width", _WIDTHS)
@pytest.mark.asyncio(loop_scope="session")
async def test_list_search_typing_keeps_panes_in_place(screen_harness: _ScreenHarness, width: int) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    for path, search, item in (
        ("/wi-processing-lists", "#plans-filter", "#screen-plans .file"),
        ("/sessions", "#sessions-filter", "#screen-sessions .session-item"),
    ):
        await page.goto(screen_harness.base_url + path)
        await page.locator(item).first.wait_for(state="visible")
        fixed = page.locator(f"{search}, .app-header, main h2:not(.visually-hidden)")
        await _assert_typing_keeps_in_place(page.locator(search), fixed, "a", f"{path}の検索（幅{width}）")


@pytest.mark.parametrize("width", _WIDTHS)
@pytest.mark.asyncio(loop_scope="session")
async def test_process_loop_overlays_do_not_push_the_status(screen_harness: _ScreenHarness, width: int) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.goto(screen_harness.base_url + "/process-loop")
    summary = page.locator("#process-loop-status-summary")
    await playwright.async_api.expect(summary).not_to_contain_text("取得中")
    fixed = page.locator("#process-loop-status, #process-loop-status-at, #process-loop-status-summary, #process-loop-overview")
    before = await element_boxes(fixed)
    for toggle in ("#process-loop-intervene > summary", "#process-loop-status-details > summary"):
        await page.locator(toggle).click()
        await page.wait_for_timeout(300)
        assert_unmoved(before, await element_boxes(fixed), context=f"process-loopの{toggle}を開く（幅{width}）")


@pytest.mark.parametrize("width", _WIDTHS)
@pytest.mark.asyncio(loop_scope="session")
async def test_usage_refresh_keeps_toolbar_in_place(screen_harness: _ScreenHarness, width: int) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.goto(screen_harness.base_url + "/usage")
    refresh = page.locator("#usage-refresh")
    await playwright.async_api.expect(refresh).to_be_enabled()
    fixed = page.locator("#usage-refresh, .usage-official-links, #usage-payg-heading")
    before = await element_boxes(fixed)
    await refresh.click()
    await playwright.async_api.expect(refresh).not_to_have_attribute("aria-busy", "true")
    assert_unmoved(before, await element_boxes(fixed), context=f"利用枠の再取得（幅{width}）")


@pytest.mark.parametrize("width", _WIDTHS)
@pytest.mark.asyncio(loop_scope="session")
async def test_body_text_starts_at_one_left_edge(screen_harness: _ScreenHarness, width: int) -> None:
    """同じ画面の本文（見出し・要点・発話・空状態・重ねた欄の中身）の左端が1つにそろうことを確かめる。  pyfltr: allow-comment"""
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.goto(screen_harness.base_url + "/process-loop")
    await playwright.async_api.expect(page.locator("#process-loop-status-summary")).not_to_contain_text("取得中")
    await page.locator("#process-loop-log-button").click()
    await page.locator("#process-loop-transcript > *").first.wait_for(state="visible")
    await page.locator("#process-loop-intervene > summary").click()
    texts = await element_boxes(page.locator("#process-loop-status-summary, #process-loop-transcript > :first-child"))
    # pyfltr: allow-comment 重ねた欄の最初の要素は、文字なら文字の始まり、注意書きの枠なら枠の左端を本文にそろえる。
    first = page.locator("#process-loop-intervene-form > :not([hidden])").first
    framed = await first.evaluate("element => element.classList.contains('notice')")
    overlay = next(iter((await element_boxes(first)).values()))
    texts["介入の欄の最初の要素"] = {**overlay, "contentLeft": overlay["left"] if framed else overlay["contentLeft"]}
    assert_aligned(texts, context=f"process-loopの本文の左端（幅{width}）", check_width=False, edge="contentLeft")

    await page.goto(screen_harness.base_url + "/agents")
    host = page.locator("#agents-hosts > section").first
    await host.locator(".agent-host-heading").wait_for(state="visible")
    await host.locator(".empty-state, .agent-list").first.wait_for(state="visible")
    edges = host.locator(":scope > .agent-host-heading, .empty-state, .agent-list > li:first-child")
    assert_aligned(
        await element_boxes(edges),
        context=f"エージェントのホストの見出しと本文の左端（幅{width}）",
        check_width=False,
        edge="contentLeft",
    )


@pytest.mark.parametrize("width", _WIDTHS)
@pytest.mark.asyncio(loop_scope="session")
async def test_list_rows_place_date_after_host_on_every_screen(screen_harness: _ScreenHarness, width: int) -> None:
    """処理対象WI一覧とセッションの一覧で、2段目の日時をホスト名の直後の同じ間隔に置く。  pyfltr: allow-comment

    片方だけ右寄せにすると、右端の展開ボタンの列の有無で日時の位置が画面ごとに変わる。
    """
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    placements = {}
    for path, item in (
        ("/wi-processing-lists", "#screen-plans .file"),
        ("/sessions", "#screen-sessions .session-item"),
    ):
        await page.goto(screen_harness.base_url + path)
        await page.locator(item).first.wait_for(state="visible")
        placements[path] = await page.locator(f"{item} .pane-item-meta").evaluate_all(
            """metas => metas.map(meta => {
              const [host, date] = [meta.firstElementChild, meta.lastElementChild].map(node => node.getBoundingClientRect());
              const item = meta.closest(".pane-item").getBoundingClientRect();
              return {hostLeft: Math.round(host.left - item.left), gap: Math.round(date.left - host.right)};
            })"""
        )
        assert placements[path], path
    assert {tuple(row.values()) for rows in placements.values() for row in rows} == {
        tuple(placements["/sessions"][0].values())
    }, (width, placements)


# pyfltr: allow-comment 画面ごとの読み込みの完了の目印と、識別子が必ず出る画面の最低件数。
_IDENTIFIER_SCREENS = (
    ("/wi-processing-lists", "#screen-plans .file", 2),
    ("/sessions", "#screen-sessions .session-item", 2),
    ("/process-loop", "#process-loop-status-at:not(:empty)", 1),
    ("/agents", "#agents-hosts .agent-host-heading", 0),
    ("/usage", "#usage-refresh:enabled", 0),
    ("/settings", "#settings-content section", 0),
    ("/", "#entry-list .entry-select", 0),
)


@pytest.mark.parametrize("width", _WIDTHS)
@pytest.mark.cpu_limit(2.0, reason="7画面を順に読み込み、識別子の行数を実ブラウザーで測る")
@pytest.mark.asyncio(loop_scope="session")
async def test_identifiers_are_not_broken_on_any_screen(screen_harness: _ScreenHarness, width: int) -> None:
    """全画面で、識別子（ホスト名・日時・コマンドなど）が行に収まる長さなら途中で折れない。  pyfltr: allow-comment"""
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    for path, ready, minimum in _IDENTIFIER_SCREENS:
        await page.goto(screen_harness.base_url + path)
        await page.locator(ready).first.wait_for(state="visible")
        await assert_identifiers_unbroken(page, context=f"{path}（幅{width}）", minimum=minimum)


@pytest.mark.asyncio(loop_scope="session")
async def test_symbol_only_runs_are_not_identifiers(screen_harness: _ScreenHarness) -> None:
    """英数字を含まない記号だけの連なりは識別子にせず、記号だけが行頭へ送られないようにする。  pyfltr: allow-comment"""
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/process-loop")
    parts = await page.evaluate(
        """async () => {
          const {textWithIdentifiers} = await import("./static/common.js");
          return textWithIdentifiers("未確認: Claudeの停止、要因 - なし（2026-12-09 20:53から）").map(node =>
            typeof node === "string" ? ["text", node] : [node.className, node.textContent]);
        }"""
    )
    assert parts == [
        ["text", "未確認: "],
        ["identifier", "Claude"],
        ["text", "の停止、要因 - なし"],
        ["identifier-unit", "（2026-12-09 20:53"],
        ["text", "から）"],
    ], parts


# pyfltr: allow-comment 各発話を開閉し、開閉した発話とそれより上の発話の見出しの矩形と枠の上端・左右を、開閉の前後で返す。
_TOGGLE_SCRIPT = """events => events.map((event, index) => {
  const boxes = () => events.slice(0, index + 1).map(item => {
    const summary = item.querySelector(':scope > summary').getBoundingClientRect();
    const frame = item.getBoundingClientRect();
    return [summary.left, summary.top, summary.width, summary.height, frame.left, frame.top, frame.width];
  });
  const before = boxes();
  event.open = !event.open;
  const after = boxes();
  event.open = !event.open;
  return {kind: event.className, open: event.open, before, after};
})"""


@pytest.mark.parametrize("width", _WIDTHS)
@pytest.mark.asyncio(loop_scope="session")
async def test_session_event_toggle_keeps_headings_in_place(screen_harness: _ScreenHarness, width: int) -> None:
    """発話の開閉の前後で、その見出しと枠の上端・左右、上の発話が動かない。  pyfltr: allow-comment

    開いた中身の表示と、その高さの分だけ下の発話が動くことは開閉に必要な変化として比べない。
    """
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator('#sessions .session-item[data-engine="codex"]').click()
    await _show_all_events(page)
    events = page.locator("#detail > details.event")
    await playwright.async_api.expect(events.first).to_be_visible()
    results = await events.evaluate_all(_TOGGLE_SCRIPT)
    assert {result["open"] for result in results} == {True, False}, results
    moved = [
        result
        for result in results
        if any(
            abs(before - after) > TOLERANCE
            for row_before, row_after in zip(result["before"], result["after"], strict=True)
            for before, after in zip(row_before, row_after, strict=True)
        )
    ]
    assert not moved, f"幅{width}で開閉により見出しか上の発話が動いた: {moved}"


@pytest.mark.asyncio(loop_scope="session")
async def test_narrow_session_events_show_dates_when_opened(screen_harness: _ScreenHarness) -> None:
    """狭い幅でも、別の日の同じ時刻の発話を、開いた発話の日付で区別できる。  pyfltr: allow-comment"""
    page = screen_harness.page

    async def detail(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        payload = await response.json()
        if payload.get("engine") == "codex":
            day = 86_400_000
            first = 1785823200000
            payload["events"] = [
                {
                    "kind": "tool_result",
                    "text": f"結果 {index}",
                    "timestamp": first + index * day,
                    "line": index + 1,
                    "ordinal": 0,
                }
                for index in range(2)
            ]
        await route.fulfill(response=response, json=payload)

    await page.route("**/api/sessions/detail?*", detail)
    await page.set_viewport_size({"width": 390, "height": 844})
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator('#sessions .session-item[data-engine="codex"]').click()
    await _show_all_events(page)
    events = page.locator("#detail > details.event")
    await playwright.async_api.expect(events).to_have_count(2)
    await playwright.async_api.expect(events.locator(".event-date")).to_have_count(2)
    await events.evaluate_all("rows => rows.forEach(row => { row.open = false; })")
    await playwright.async_api.expect(events.locator(".event-date").first).to_be_hidden()
    await events.evaluate_all("rows => rows.forEach(row => { row.open = true; })")
    dates = events.locator(":scope > .event-date")
    await playwright.async_api.expect(dates.first).to_be_visible()
    shown = await dates.all_inner_texts()
    assert len(set(shown)) == 2, shown
    assert all(re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", text) for text in shown), shown
    await page.set_viewport_size({"width": 1280, "height": 900})
    await playwright.async_api.expect(dates.first).to_be_hidden()
