import asyncio
import contextlib
import datetime
import json
import re
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen
from agent_toolkit._atk.serve import usage_routes
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import payg_budget
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import (
    TOLERANCE,
    assert_aligned,
    assert_identifiers_unbroken,
    assert_unmoved,
    element_boxes,
    measure,
    measure_all,
    measured_box,
)
from agent_toolkit._testing.serve_browser_sessions_support import _show_all_events
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _CountedRoute,
    _pause_clock,
    _step_read_retry,
    _wait_read_retry,
    assert_screen_layout,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]

_WIDTHS = (1280, 390)
_AWI_ENTRIES = 10
_ALL_ENTRIES = 12


# 測定は検索からやり直すため、作り直しを続けると、検索と測定の間に毎回重なって終わらない。
# pyfltr: allow-comment(判断の理由)
_REBUILD_SCRIPT = """([body, times]) => {
  const build = () => {
    const block = document.createElement("div");
    block.id = "rebuilt";
    block.innerHTML = body;
    document.querySelector("#rebuilt")?.remove();
    document.body.append(block);
  };
  build();
  let left = times;
  const timer = setInterval(() => {
    build();
    left -= 1;
    if (left === 0) clearInterval(timer);
  }, 1);
}"""


async def _rebuild(page: playwright.async_api.Page, body: str) -> None:
    await page.evaluate(_REBUILD_SCRIPT, [body, 10])


@pytest.mark.asyncio(loop_scope="session")
async def test_measurements_see_elements_on_screen_while_they_are_rebuilt(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.set_content("<body></body>")
    body = '<p style="width:50px;height:20px"><span class="identifier">wi-1</span></p>' * 2
    items = page.locator("#rebuilt p")
    for _ in range(5):
        await _rebuild(page, body)
        assert len(await element_boxes(items)) == 2
        await _rebuild(page, body)
        assert await measure(items.first, "(element, scale) => element.offsetWidth * scale", 2) == 100
        await _rebuild(page, body)
        assert await measure_all(items, "(elements, scale) => elements.map(item => item.offsetHeight * scale)", 2) == [40, 40]
        await _rebuild(page, body)
        box = await measured_box(items.first)
        assert box is not None and (box["width"], box["height"]) == (50, 20)
        await _rebuild(page, body)
        await assert_identifiers_unbroken(page, context="作り直し中", minimum=2)


@pytest.mark.asyncio(loop_scope="session")
async def test_broken_identifier_is_found_while_it_is_rebuilt(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.set_content("<body></body>")
    for _ in range(20):
        await _rebuild(page, '<p style="width:400px"><span class="identifier">wi-<br>1</span></p>')
        with pytest.raises(AssertionError, match="識別子が途中で折れた"):
            await assert_identifiers_unbroken(page, context="作り直し中", minimum=1)


@pytest.mark.asyncio(loop_scope="session")
async def test_measured_box_of_a_hidden_element_is_none(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.set_content("<p hidden>1</p>")
    assert await measured_box(page.locator("p")) is None


async def _assert_typing_keeps_in_place(
    search: playwright.async_api.Locator,
    fixed: playwright.async_api.Locator,
    items: playwright.async_api.Locator,
    text: str,
    context: str,
    *,
    found: int,
    cleared: int,
) -> None:
    before = await element_boxes(fixed)
    await search.press_sequentially(text, delay=30)
    await playwright.async_api.expect(items).to_have_count(found)
    assert_unmoved(before, await element_boxes(fixed), context=f"{context}の入力の直後")
    await search.fill("")
    await playwright.async_api.expect(items).to_have_count(cleared)
    assert_unmoved(before, await element_boxes(fixed), context=f"{context}の入力を消した後")


async def _assert_wi_search_loading_keeps_in_place(
    search: playwright.async_api.Locator, fixed: playwright.async_api.Locator, text: str, context: str
) -> None:
    page = search.page
    indicator = page.locator("#loading-indicator")
    before = await element_boxes(fixed)
    held = asyncio.Event()
    release = asyncio.Event()

    async def hold_entries(route: playwright.async_api.Route) -> None:
        held.set()
        await release.wait()
        with contextlib.suppress(playwright.async_api.Error):
            await route.continue_()

    await page.route("**/api/entries?*", hold_entries)
    try:
        await search.press_sequentially(text, delay=30)
        await held.wait()
        await playwright.async_api.expect(indicator).to_be_visible()
        await playwright.async_api.expect(page.locator("#wi-state-counts")).to_be_hidden()
        assert_unmoved(before, await element_boxes(fixed), context=f"{context}の入力の読み込み中")
    finally:
        release.set()
    await page.unroute("**/api/entries?*", hold_entries)
    await playwright.async_api.expect(indicator).to_be_hidden()
    assert_unmoved(before, await element_boxes(fixed), context=f"{context}の入力の読み込みの完了後")
    await search.fill("")
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(_ALL_ENTRIES)
    await playwright.async_api.expect(indicator).to_be_hidden()


@routed_responses
@pytest.mark.cpu_limit(1.5, reason="WI画面で検索の入力と同期を実ブラウザーで行い、前後の位置を比べる")
@pytest.mark.asyncio(loop_scope="session")
async def test_wi_search_typing_and_sync_keep_controls_in_place(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/")
    for width in _WIDTHS:
        async with _at_viewport(page, width, 900):
            await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
            controls = page.locator(
                "#screen-wi :is(#refresh-button, #create-button, .wi-display-mode, #search-input, .wi-entry-head)"
            )
            for mode in ("通常表示", "条件検索"):
                await page.get_by_role("radio", name=mode, exact=True).click()
                await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
                if mode == "条件検索":
                    await playwright.async_api.expect(page.locator("#wi-filter-options")).to_be_visible()
                await _assert_wi_search_loading_keeps_in_place(
                    page.locator("#search-input"), controls, "awi", f"WIの{mode}での検索（幅{width}）"
                )
                await _assert_typing_keeps_in_place(
                    page.locator("#search-input"),
                    controls,
                    page.locator("#entry-list .entry-select"),
                    "awi",
                    f"WIの{mode}での検索（幅{width}）",
                    found=_AWI_ENTRIES,
                    cleared=_ALL_ENTRIES,
                )
            before = await element_boxes(controls)
            refresh = page.locator("#refresh-button")
            async with _held(page, "**/api/sync", method="POST"):
                await refresh.click()
                await playwright.async_api.expect(refresh).to_have_attribute("aria-busy", "true")
                await playwright.async_api.expect(refresh).to_be_focused()
                assert_unmoved(before, await element_boxes(controls), context=f"WIの同期中（幅{width}）")
            await playwright.async_api.expect(refresh).not_to_have_attribute("aria-busy", "true")
            await playwright.async_api.expect(refresh).to_be_focused()
            assert_unmoved(before, await element_boxes(controls), context=f"WIの同期の完了後（幅{width}）")


@pytest.mark.asyncio(loop_scope="session")
async def test_list_search_typing_keeps_panes_in_place(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width in _WIDTHS:
        async with _at_viewport(page, width, 900):
            for path, search, item, text, cleared in (
                ("/wi-processing-lists", "#plans-filter", "#screen-plans .file", "本文", 1),
                ("/sessions", "#sessions-filter", "#screen-sessions .session-item", "needle", 2),
            ):
                await page.goto(screen_harness.base_url + path)
                await page.locator(item).first.wait_for(state="visible")
                fixed = page.locator(f"{search}, .app-header, main h2:not(.visually-hidden)")
                await _assert_typing_keeps_in_place(
                    page.locator(search),
                    fixed,
                    page.locator(item),
                    text,
                    f"{path}の検索（幅{width}）",
                    found=1,
                    cleared=cleared,
                )


@pytest.mark.asyncio(loop_scope="session")
async def test_process_loop_tabs_do_not_push_the_status(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width in _WIDTHS:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/process-loop")
            summary = page.locator("#process-loop-status-summary")
            await playwright.async_api.expect(summary).not_to_contain_text("取得中")
            fixed = page.locator("#process-loop-status, #process-loop-status-summary")
            before = await element_boxes(fixed)
            await page.locator("#process-loop-intervene-button").click()
            await playwright.async_api.expect(page.locator("#process-loop-intervene")).to_be_visible()
            assert_unmoved(before, await element_boxes(fixed), context=f"process-loopの操作のタブを開く（幅{width}）")


@contextlib.asynccontextmanager
async def _held(
    page: playwright.async_api.Page, pattern: str, *, method: str = "GET", fail: bool = False
) -> typing.AsyncGenerator[asyncio.Event]:
    held = asyncio.Event()
    release = asyncio.Event()
    answered = asyncio.Event()

    async def hold(route: playwright.async_api.Route) -> None:
        if route.request.method != method:
            await route.fallback()
            return
        held.set()
        await release.wait()
        with contextlib.suppress(playwright.async_api.Error):
            if fail:
                await route.fulfill(status=400, json={"error": "試験で返した失敗"})
            else:
                await route.continue_()
        answered.set()

    await page.route(pattern, hold)
    try:
        yield held
    finally:
        release.set()
    if held.is_set():
        await answered.wait()
    await page.unroute(pattern, hold)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_usage_refresh_keeps_toolbar_in_place(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width in _WIDTHS:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/usage")
            refresh = page.locator("#usage-refresh")
            await playwright.async_api.expect(refresh).to_be_enabled()
            fixed = page.locator("#usage-refresh, .usage-official-links, #usage-payg-heading")
            before = await element_boxes(fixed)
            async with _held(page, "**/api/usage/refresh", method="POST") as held:
                await refresh.click()
                await held.wait()
                await playwright.async_api.expect(refresh).to_have_attribute("aria-busy", "true")
                await playwright.async_api.expect(refresh).to_be_focused()
                assert await measure(refresh, "node => getComputedStyle(node, '::before').content !== 'none'")
                assert_unmoved(before, await element_boxes(fixed), context=f"利用枠の再取得中（幅{width}）")
            await playwright.async_api.expect(refresh).not_to_have_attribute("aria-busy", "true")
            await playwright.async_api.expect(refresh).to_be_focused()
            assert_unmoved(before, await element_boxes(fixed), context=f"利用枠の再取得の完了後（幅{width}）")


_ROW_BOXES_SCRIPT = """buttons => buttons.filter(button => button.getClientRects().length).map(button => {
  const row = button.closest("footer").getBoundingClientRect();
  const rect = button.getBoundingClientRect();
  return [button.id, {left: rect.left - row.left, top: rect.top - row.top, width: rect.width, height: rect.height}];
})"""


async def _boxes_in_row(buttons: playwright.async_api.Locator) -> dict[str, dict[str, typing.Any]]:
    return dict(await measure_all(buttons, _ROW_BOXES_SCRIPT))


@routed_responses
@pytest.mark.cpu_limit(1.5, reason="WIの追加と詳細の操作を処理中で止め、処理中と完了後のボタンの寸法を実ブラウザーで比べる")
@pytest.mark.asyncio(loop_scope="session")
async def test_wi_pending_buttons_keep_their_size(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width in _WIDTHS:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/")
            await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
            await page.locator("#create-button").click()
            await page.locator("#create-content").fill("# 処理中のボタンの寸法を測る")
            submit = page.locator("#create-submit-button")
            buttons = page.locator("#create-form .dialog-footer button")
            before = await _boxes_in_row(buttons)
            async with _held(page, "**/api/entries", method="POST", fail=True) as held:
                await submit.click()
                await held.wait()
                await playwright.async_api.expect(submit).to_have_attribute("aria-busy", "true")
                assert_unmoved(before, await _boxes_in_row(buttons), context=f"WIの追加の処理中（幅{width}）")
            await playwright.async_api.expect(submit).not_to_have_attribute("aria-busy", "true")
            assert_unmoved(before, await _boxes_in_row(buttons), context=f"WIの追加の完了後（幅{width}）")
            await page.locator("#create-cancel-button").click()

            await page.locator('#entry-list .entry-select[data-key="awi.md"]').click()
            detail = page.locator("#detail-dialog")
            adopt = detail.locator("#adopt-button")
            await playwright.async_api.expect(adopt).to_be_visible()
            buttons = detail.locator(".detail-footer button")
            before = await _boxes_in_row(buttons)
            async with _held(page, "**/api/entries/hold", method="POST", fail=True) as held:
                await detail.locator("#hold-button").evaluate("button => button.click()")
                await held.wait()
                await playwright.async_api.expect(detail.locator("#hold-button")).to_have_attribute("aria-busy", "true")
                assert_unmoved(before, await _boxes_in_row(buttons), context=f"WIの保留の処理中（幅{width}）")
            await playwright.async_api.expect(detail.locator("#hold-button")).not_to_have_attribute("aria-busy", "true")
            assert_unmoved(before, await _boxes_in_row(buttons), context=f"WIの保留の完了後（幅{width}）")
            await page.keyboard.press("Escape")


@routed_responses
@pytest.mark.parametrize("width", _WIDTHS)
@pytest.mark.asyncio(loop_scope="session")
async def test_session_detail_loading_keeps_the_reading_start(screen_harness: _ScreenHarness, width: int) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    fixed = page.locator("#detail-title, #session-record-meta, #session-reading, #detail")
    facts = page.locator("#session-record-facts")
    async with _held(page, "**/api/sessions/cost?*") as held:
        await page.goto(screen_harness.base_url + "/sessions")
        await page.locator('#sessions .session-item[data-engine="claude"]').click()
        await playwright.async_api.expect(facts).to_contain_text("入力 12")
        await playwright.async_api.expect(page.locator("#detail-usage")).to_have_text("推定費用: 算出中")
        await held.wait()
        pending = await element_boxes(fixed, key_attribute="id")
    await playwright.async_api.expect(page.locator("#detail-usage")).to_contain_text("子孫を含む")
    if width == 390:
        await page.locator("#sessions-menu-btn").click()
    else:
        # 狭い幅は値ごとに1行を使い、費用が2行になるのは単価が分からない時だけなので、行を空けて待たない。 pyfltr: allow-comment(判断の理由)
        assert_unmoved(pending, await element_boxes(fixed, key_attribute="id"), context="推定費用が届いた時")
    pattern = "**/api/sessions/detail?*"
    failing = _CountedRoute(lambda route: route.fulfill(status=503, json={"error": "一時失敗"}))
    await page.route(pattern, failing)
    await _pause_clock(page)
    await page.locator('#sessions .session-item[data-engine="codex"]').click()
    await _step_read_retry(page, lambda: failing.count, count=1)
    await playwright.async_api.expect(page.locator("#detail .inline-loading")).to_be_visible()
    await playwright.async_api.expect(page.locator("#session-search")).not_to_be_focused()
    assert not await facts.text_content()
    loading = await element_boxes(fixed, key_attribute="id")
    await _step_read_retry(page, lambda: failing.count)
    alert = page.locator("#update-status")
    await playwright.async_api.expect(alert).to_contain_text("セッションの詳細を取得できません。")
    assert not await facts.text_content()
    await page.unroute(pattern, failing)
    async with _held(page, pattern) as held:
        await alert.get_by_role("button", name="再取得").click()
        await page.clock.run_for(100)
        await held.wait()
        assert not await facts.text_content()
    await playwright.async_api.expect(page.locator("#detail .event").first).to_be_visible()
    await playwright.async_api.expect(facts).not_to_contain_text("入力 12")
    await playwright.async_api.expect(page.locator("#detail .inline-loading")).to_have_count(0)
    await playwright.async_api.expect(page.locator("#session-reading")).to_be_visible()
    loaded = await element_boxes(fixed, key_attribute="id")
    body = {"detail": loading.pop("detail")}
    assert_unmoved(body, {"detail": loaded.pop("detail")}, context=f"記録の本文の始まり（幅{width}）", check_size=False)
    assert_unmoved(loading, loaded, context=f"記録の読み込みの前後（幅{width}）")


@routed_responses
@pytest.mark.cpu_limit(
    3.5, reason="3通りの幅と3通りのcwd長で推定費用到着時の位置不変を同じサーバーとブラウザーで順に検証する。"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_cost_arrival_keeps_the_search_in_place(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    current_length = 55

    async def detail(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        tokens = {"input_tokens": 1_234_567, "output_tokens": 45_678}
        changed = {
            "session_name": "題のある会話",
            "cwd": "/home/aki/".ljust(current_length, "a"),
            "usage": tokens,
            "cost_pending": True,
        }
        await route.fulfill(response=response, json={**await response.json(), **changed})

    await page.route("**/api/sessions/detail?*", detail)
    usage = page.locator("#detail-usage")
    fixed = page.locator("#session-record-meta, #session-reading, #detail")
    for width in (800, 1024, 1280):
        async with _at_viewport(page, width, 900):
            for length in (55, 74, 111):
                current_length = length
                async with _held(page, "**/api/sessions/cost?*") as held:
                    await page.goto(screen_harness.base_url + "/sessions")
                    await playwright.async_api.expect(usage).to_have_text("推定費用: 算出中")
                    await held.wait()
                    pending = await element_boxes(fixed, key_attribute="id")
                await playwright.async_api.expect(usage).to_contain_text("子孫を含む")
                assert_unmoved(
                    pending,
                    await element_boxes(fixed, key_attribute="id"),
                    context=f"推定費用が届いた時（幅{width}・{length}文字）",
                )
                await assert_screen_layout(page)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_wi_reference_loading_keeps_the_frame(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    filename = "question.md"
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    record.write_text(
        json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": f"{filename} を確認"}]}}) + "\n",
        encoding="utf-8",
    )
    for width in _WIDTHS:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/sessions")
            await page.locator('#sessions .session-item[data-engine="claude"]').click()
            await _show_all_events(page)
            link = page.locator("#detail .kind-tool_result summary").get_by_role("link", name=filename).first
            await playwright.async_api.expect(link).to_be_visible()
            dialog = page.locator(".wi-reference-dialog").first
            parts = dialog.locator(":is(.dialog-frame, .dialog-header, .dialog-close, .dialog-body, .dialog-footer)")
            async with _held(page, f"**/api/entries/{filename}*") as held:
                await link.click()
                await held.wait()
                await playwright.async_api.expect(dialog.locator(".inline-loading")).to_be_visible()
                await playwright.async_api.expect(dialog.get_by_role("button", name="このWIを開く")).to_have_count(0)
                loading = await element_boxes(parts)
            await playwright.async_api.expect(dialog.get_by_role("button", name="このWIを開く")).to_be_visible()
            assert_unmoved(loading, await element_boxes(parts), context=f"参照のWIの読み込みの前後（幅{width}）")
            await page.keyboard.press("Escape")


@pytest.mark.asyncio(loop_scope="session")
async def test_body_text_starts_at_one_left_edge(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width in _WIDTHS:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/process-loop")
            await playwright.async_api.expect(page.locator("#process-loop-status-summary")).not_to_contain_text("取得中")
            await page.locator("#process-loop-log-button").click()
            await page.locator("#process-loop-transcript > *").first.wait_for(state="visible")
            texts = await element_boxes(page.locator(".process-loop-status-tools > :not([hidden])").first)
            await page.locator("#process-loop-intervene-button").click()
            first = page.locator("#process-loop-intervene > :visible").first
            framed = await first.evaluate("element => element.classList.contains('ui-notice')")
            box = next(iter((await element_boxes(first)).values()))
            texts["操作のタブの最初の要素"] = {**box, "contentLeft": box["left"] if framed else box["contentLeft"]}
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


@pytest.mark.asyncio(loop_scope="session")
async def test_list_rows_place_date_after_host_on_every_screen(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width in _WIDTHS:
        async with _at_viewport(page, width, 900):
            placements = {}
            for path, item in (
                ("/wi-processing-lists", "#screen-plans .file"),
                ("/sessions", "#screen-sessions .session-item"),
            ):
                await page.goto(screen_harness.base_url + path)
                await page.locator(item).first.wait_for(state="visible")
                placements[path] = await measure_all(
                    page.locator(f"{item} .pane-item-meta"),
                    """metas => metas.map(meta => {
                      const [host, date] = [meta.firstElementChild, meta.lastElementChild]
                        .map(node => node.getBoundingClientRect());
                      const item = meta.closest(".pane-item").getBoundingClientRect();
                      return {hostLeft: Math.round(host.left - item.left), gap: Math.round(date.left - host.right)};
                    })""",
                )
                assert placements[path], path
            assert {tuple(row.values()) for rows in placements.values() for row in rows} == {
                tuple(placements["/sessions"][0].values())
            }, (width, placements)


_IDENTIFIER_SCREENS = (
    ("/wi-processing-lists", "#screen-plans .file", 2),
    ("/sessions", "#screen-sessions .session-item", 2),
    ("/process-loop", "#process-loop-status-at .identifier", 1),
    ("/agents", "#agents-hosts .agent-host-heading", 0),
    ("/usage", "#usage-refresh:enabled", 0),
    ("/settings", "#settings-content section", 0),
    ("/", "#entry-list .entry-select", 0),
)


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="7画面を順に読み込み、識別子の行数を実ブラウザーで測る")
@pytest.mark.asyncio(loop_scope="session")
async def test_identifiers_are_not_broken_on_any_screen(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page

    async def stale_status(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        await route.fulfill(response=response, json={**await response.json(), "stale": True})

    await page.route("**/api/process-loop/status*", stale_status)
    for width in _WIDTHS:
        async with _at_viewport(page, width, 900):
            for path, ready, minimum in _IDENTIFIER_SCREENS:
                await page.goto(screen_harness.base_url + path)
                await page.locator(ready).first.wait_for(state="visible")
                await assert_identifiers_unbroken(page, context=f"{path}（幅{width}）", minimum=minimum)


@pytest.mark.asyncio(loop_scope="session")
async def test_symbol_only_runs_are_not_identifiers(screen_harness: _ScreenHarness) -> None:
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


@pytest.mark.asyncio(loop_scope="session")
async def test_session_event_toggle_keeps_headings_in_place(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width in _WIDTHS:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/sessions")
            await page.locator('#sessions .session-item[data-engine="codex"]').click()
            await _show_all_events(page)
            events = page.locator("#detail > details.event")
            await playwright.async_api.expect(events.first).to_be_visible()
            results = await measure_all(events, _TOGGLE_SCRIPT)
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


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_narrow_session_events_show_dates_when_opened(screen_harness: _ScreenHarness) -> None:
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
    clocks = await events.locator("summary time").all_inner_texts()
    assert len(set(clocks)) == 1 and re.fullmatch(r"\d{2}:\d{2}", clocks[0])
    await events.evaluate_all("rows => rows.forEach(row => { row.open = true; })")
    dates = events.locator(":scope > .event-date")
    await playwright.async_api.expect(dates.first).to_be_visible()
    shown = await dates.all_inner_texts()
    assert len(set(shown)) == 2, shown
    assert all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", text) for text in shown), shown
    assert all(text.count(clocks[0]) == 1 for text in await events.all_inner_texts())
    await page.set_viewport_size({"width": 1280, "height": 900})
    await playwright.async_api.expect(dates.first).to_be_hidden()


@pytest.mark.cpu_limit(4.0, reason="7画面の縦スクロールバー有無による操作位置の不変を同じサーバーとブラウザーで順に検証する。")
@pytest.mark.asyncio(loop_scope="session")
async def test_vertical_scroll_does_not_move_controls(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": 1280, "height": 900})
    screens = (
        ("/", "#entry-list .entry-select", ".wi-screen-scroll", "#refresh-button, #create-button"),
        ("/wi-processing-lists", "#files .file", "#screen-plans main", "#plan-title, #copy-btn"),
        ("/sessions", "#sessions .session-item", "#screen-sessions main", "#detail-title, #session-search"),
        ("/settings", "#settings-content section", "#settings-app", "#settings-search"),
        ("/usage", "#usage-refresh:enabled", "#usage-workspace", "#usage-refresh"),
        ("/agents", ".agent-host-heading", "#agents-app", ".agent-host-heading"),
        ("/process-loop", "#process-loop-status-summary > div:nth-child(2)", "#process-loop-app", "#process-loop-log-button"),
    )
    for path, ready, pane, controls in screens:
        await page.goto(screen_harness.base_url + path)
        await page.locator(ready).first.wait_for(state="visible")
        if path == "/sessions":
            await page.locator('#sessions .session-item[data-engine="claude"]').click()
            await page.locator("#detail .event").first.wait_for(state="visible")
        targets = page.locator(controls)
        before = await element_boxes(targets)
        assert before
        await page.reload()
        await page.locator(ready).first.wait_for(state="visible")
        if path == "/sessions":
            await page.locator('#sessions .session-item[data-engine="claude"]').click()
            await page.locator("#detail .event").first.wait_for(state="visible")
        assert_unmoved(before, await element_boxes(targets), context=f"{path}を再読み込み")
        scroll = page.locator(pane).first
        if path == "/agents":
            root = await page.evaluate(
                "() => { const css = getComputedStyle(document.documentElement); return [css.overflowY, css.scrollbarGutter]; }"
            )
            assert root[0] == "scroll" and "stable" in root[1].split(), root
            assert await measure(scroll, "el => getComputedStyle(el).scrollbarGutter") == "auto"
            await assert_screen_layout(page)
            continue
        assert "stable" in (await measure(scroll, "el => getComputedStyle(el).scrollbarGutter")).split()
        await measure(
            scroll,
            """el => {
          const height = el.scrollHeight + 50 + 'px';
          el.style.flex = 'none';
          el.style.height = height;
          el.style.minHeight = height;
        }""",
        )
        assert await measure(scroll, "el => el.scrollHeight <= el.clientHeight + 1")
        short = await element_boxes(targets)
        await scroll.evaluate("""el => {
          const extra = document.createElement('div');
          extra.style.minHeight = '3000px';
          el.append(extra);
        }""")
        assert await measure(scroll, "el => el.scrollHeight > el.clientHeight")
        assert_unmoved(short, await element_boxes(targets), context=f"{path}に縦スクロールバーを表示")
        await assert_screen_layout(page)


@pytest.mark.asyncio(loop_scope="session")
async def test_session_edges_do_not_move(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": 1280, "height": 1200})
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator('#sessions .session-item[data-engine="claude"]').click()
    await page.locator("#detail .event").first.wait_for(state="visible")
    buttons = page.locator("#session-reading .reading-options .ui-actions button")
    expect = playwright.async_api.expect
    await expect(buttons).to_have_count(2)
    for button in await buttons.all():
        await expect(button).to_be_visible()
        await expect(button).to_be_disabled()
    short = await element_boxes(buttons)
    await page.locator("#detail").evaluate(
        "node => node.insertAdjacentHTML('beforeend', '<div style=\"height:3000px\"></div>')"
    )
    for button in await buttons.all():
        await expect(button).to_be_enabled()
    assert_unmoved(short, await element_boxes(buttons), context="短い記録に長い発話が加わったとき")


@pytest.mark.asyncio(loop_scope="session")
async def test_session_search_does_not_move_the_other_controls(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width in [1280, 320]:
        async with _at_viewport(page, width, 800):
            await page.goto(screen_harness.base_url + "/sessions")
            await page.locator('#sessions .session-item[data-engine="claude"]').click()
            await page.locator("#detail .event").first.wait_for(state="visible")
            controls = page.locator(
                "#session-search, .reading-navigation button, .reading-options button, .reading-options label"
            )
            # 帯は画面の上端に留まるため、帯の左上からの位置で比べる。 pyfltr: allow-comment(判断の理由)
            places = """nodes => {
              const bar = document.querySelector("#session-reading").getBoundingClientRect();
              return nodes.map(node => {
                const box = node.getBoundingClientRect();
                return [box.x - bar.x, box.y - bar.y, box.width, box.height].map(Math.round);
              });
            }"""
            before = await measure_all(controls, places)
            await page.locator("#session-search").fill("発話")
            await playwright.async_api.expect(page.locator("#session-search-count")).to_have_text(re.compile("件"))
            assert await measure_all(controls, places) == before


@pytest.mark.parametrize("width", [1280, 360])
@pytest.mark.asyncio(loop_scope="session")
async def test_retained_host_order_and_late_update(
    screen_harness: _ScreenHarness, width: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    hosts = ("zeta", "alpha")
    config_screen.update_settings({"action": "set", "key": "serve_host", "value": "local-host"})
    config_screen.update_settings({"action": "set", "key": "claude_payg_weekly_budget_usd", "value": "100"})
    page = screen_harness.page
    expect = playwright.async_api.expect
    store = screen_harness.observations
    calls = []
    release = asyncio.Event()
    amount = 10
    week_start = payg_budget.week_start_jst()
    now = week_start + datetime.timedelta(hours=40)
    week = week_start.isoformat()
    monkeypatch.setattr(config_access, "remote_hosts", lambda: hosts)
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: hosts)

    async def ssh(_host, _op, _args):
        return json.dumps({"sessions": []})

    screen_harness.sessions_context.runner = ssh
    screen_harness.sessions_context.remote_hosts = hosts

    async def sample(host: str):
        calls.append(host)
        if host == "zeta" and amount != 10:
            await release.wait()
        budget = {"week_start": week, "budget_usd": 100, "used_usd": amount}
        return {
            "settings": {"serve_host": {"saved": host, "effective": host}},
            "fetched_at": now.isoformat(),
            "payg_budget": {"claude": budget, "codex": budget},
        }

    async def usage(host: str):
        calls.append(host)
        return {"usage": {"windows": [], "metadata": {}, "accounts": {}}}

    async def agents(host: str):
        calls.append(host)
        return {"roots": [], "records": {}}

    for source, reader, seconds in (
        ("usage", usage, 300),
        ("settings", sample, 60),
        ("agents-list", agents, 10),
    ):
        store.register(source, reader, seconds, lambda: hosts)
    await screen_harness.prepare_values()
    await page.clock.set_fixed_time(now)
    await page.set_viewport_size({"width": width, "height": 900})
    await page.goto(screen_harness.base_url + "/settings")
    summary = page.locator('[data-setting="serve_host"] > summary')
    await expect(summary).to_contain_text(re.compile(r"browser-test.*zeta.*alpha", re.DOTALL))
    await expect(page.locator(".agent-host-heading")).to_have_text(["browser-test", *hosts])
    rows = page.locator('[data-payg-engine="claude"] .payg-host-row')
    await expect(rows.locator("h6")).to_have_text(["browser-test", *hosts])
    before = list(calls)
    await page.goto(screen_harness.base_url + "/usage")
    await expect(rows.locator("h6")).to_have_text(["browser-test", *hosts])
    fixed = page.locator("#usage-refresh, #usage-payg-heading, .payg-host-row h6")
    original = await element_boxes(fixed)
    await page.reload()
    await expect(rows.locator("h6")).to_have_text(["browser-test", *hosts])
    assert_unmoved(original, await element_boxes(fixed), context="保持値の再表示")
    assert before == calls
    amount = 20
    store.request("settings")
    try:
        await expect(rows.last).to_contain_text("20%")
        await expect(rows.nth(1)).to_contain_text("10%")
        assert_unmoved(original, await element_boxes(fixed), context="先に届いたalpha")
    finally:
        release.set()
    await expect(rows.nth(1)).to_contain_text("20%")
    assert_unmoved(original, await element_boxes(fixed), context="後から届いたzeta")
    await expect(page.locator(".payg-host-row .metric-warning")).to_have_count(0)
