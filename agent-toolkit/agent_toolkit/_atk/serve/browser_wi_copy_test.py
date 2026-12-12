import asyncio
import re
import urllib.parse

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _BrowserHarness,
    _observe_screen_requests,
    _open_filters,
    _shift_click_default_prevented,
    _wait_screen_requests_consumed,
    _wait_wi_initial_load,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "狭幅・一覧自身の切替境界・広幅で、コピーの前後も題名を読めて横幅を超えない。実ブラウザーの観測と"
        "trace回収が必要（CPU最大実測0.513秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("width", "list_width"),
    [
        (320, None),
        (500, None),
        (501, None),
        (700, None),
        (1024, None),
        (1600, None),
        (1279, None),
        (1280, None),
        (1281, None),
        (1320, None),
        (1920, 1168),
        (1920, 1169),
        (1920, None),
    ],
)
async def test_entry_copy_button_copies_filename_and_summary_without_selecting(
    screen_harness: _ScreenHarness,
    width: int,
    list_width: int | None,
) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 800})
    await page.goto(screen_harness.base_url + "/")
    await playwright.async_api.expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
    if list_width is not None:
        await page.locator(".entry-pane").evaluate(
            "(element, width) => { element.style.boxSizing = 'content-box'; element.style.width = `${width}px`; }",
            list_width,
        )
    row = page.locator('.entry-row:has(.entry-select[data-key="awi.md"])')
    await row.locator(".entry-copy").wait_for(state="visible")
    await row.locator(".entry-copy").scroll_into_view_if_needed()
    filename = await row.locator(".entry-select").inner_text()
    visible_summary = await row.locator(".summary-cell").inner_text()
    entries = await page.evaluate("async () => (await (await fetch('/api/entries?status=active')).json()).entries")
    summary = next(entry.get("summary") or "" for entry in entries if entry["filename"] == filename)
    original_selection = await row.locator(".entry-select").bounding_box()
    original_summary = await row.locator(".summary-cell").bounding_box()

    async def assert_readable() -> None:
        assert await row.locator(".entry-select").bounding_box() == original_selection
        assert await row.locator(".summary-cell").bounding_box() == original_summary
        assert await row.locator(".entry-copy").evaluate("element => element.scrollWidth <= element.clientWidth")
        metrics = await row.evaluate("""row => {
          const summary = row.querySelector('.summary-cell');
          const summaryRect = summary.getBoundingClientRect();
          const statusRect = row.querySelector('.status-cell').getBoundingClientRect();
          const canvas = document.createElement('canvas');
          const context = canvas.getContext('2d');
          context.font = getComputedStyle(summary).font;
          return {
            width: summaryRect.width,
            prefixWidth: context.measureText(summary.textContent.slice(0, 6) + '…').width,
            summaryLeft: summaryRect.left,
            summaryTop: summaryRect.top,
            statusRight: statusRect.right,
            statusBottom: statusRect.bottom
          };
        }""")
        assert metrics["width"] >= metrics["prefixWidth"], metrics
        assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        # pyfltr: allow-comment 題名はラベルの右（広い幅）か、ラベルの段の下（狭い幅の段組み）に置き、ラベルと重ねない。
        assert metrics["summaryLeft"] >= metrics["statusRight"] or metrics["summaryTop"] >= metrics["statusBottom"], metrics

    assert visible_summary
    await assert_readable()

    await row.locator(".entry-copy").click()

    # ボタンの表示が2秒間だけ変わることは確かめない。害の小さい一時的な表示であり、時間に頼る確認は負荷で偶然に失敗する。
    assert await page.evaluate("() => navigator.clipboard.readText()") == f"{filename} {summary}"
    await playwright.async_api.expect(page.locator("#result-status")).to_contain_text("コピーしました")
    await assert_readable()
    assert await page.locator("#detail-dialog").evaluate("element => element.open") is False


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("width", [320, 1280])
async def test_duplicate_titles_are_not_displayed_or_removed_from_copy(browser_harness: _BrowserHarness, width: int) -> None:
    page = browser_harness.page
    samples = {
        "unique-title-none.md": ("", ""),
        "unique-title-same.md": ("# unique-title-same.md", ""),
        "unique-title-other.md": ("# 参照先 awi.md", "参照先 awi.md"),
    }
    for filename, (summary, _) in samples.items():
        _entry_path(browser_harness.root, filename).write_text(
            "---\ntype: awi\nstate: inbox\ntarget_repo: example/item-repo\nimportant: true\n"
            "target_branch: demo\nplan_file: /unused/plan.md\n---\n\n" + summary + "\n",
            encoding="utf-8",
        )
    await page.set_viewport_size({"width": width, "height": 800})
    await page.goto(browser_harness.base_url + "/")
    await page.locator("#search-input").fill("unique-title-")
    expect = playwright.async_api.expect
    await expect(page.locator("#entry-list .entry-row")).to_have_count(3)
    for filename, (summary, displayed) in samples.items():
        link = page.locator(f'.entry-select[data-key="{filename}"]')
        row = page.locator(".entry-row").filter(has=link)
        await expect(link).to_have_text(filename)
        await expect(row.locator(".summary-cell")).to_have_text(displayed)
        await expect(row.locator(".target-repo-cell")).to_have_text("item-repo")
        await expect(row.locator(".entry-kind")).to_have_text("awi")
        await expect(row.locator(".state-badge")).to_have_text("inbox")
        await expect(row.locator(".branch-badge")).to_have_text("demo")
        await expect(row.locator(".plan-badge")).to_have_text("plan")
        await expect(row.locator("time")).to_have_count(0)
        assert (await link.get_attribute("aria-label") or "").count(filename) == 1
        if displayed:
            await expect(row.locator(".summary-cell")).to_have_attribute("title", displayed)
            await expect(row.locator(".summary-cell").get_by_role("link", name="awi.md")).to_have_count(1)
        await row.get_by_role("button", name=f"{filename}の要約をコピー").click()
        assert await page.evaluate("() => navigator.clipboard.readText()") == f"{filename} {summary}"
    await page.locator("#copy-all-button").click()
    await expect(page.locator("#copy-all-announcement")).to_have_text("3件をコピーしました。")
    assert set((await page.evaluate("() => navigator.clipboard.readText()")).splitlines()) == {
        f"{name} {summary}" for name, (summary, _) in samples.items()
    }
    await page.locator('.entry-select[data-key="unique-title-same.md"]').click()
    await expect(page.locator("#detail-filename")).to_have_text("unique-title-same.md")


@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_filename_link_supports_get_and_shift_click(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    link = page.locator('.entry-select[data-key="awi.md"]')
    await link.wait_for(state="visible")
    href = await link.get_attribute("href")
    assert href == "/?filename=awi.md"

    await link.click()
    await page.locator("#detail-dialog").wait_for(state="visible")
    assert urllib.parse.urlsplit(page.url).query == "filename=awi.md"

    await page.go_back()
    await playwright.async_api.expect(page.locator("#detail-dialog")).to_be_hidden()
    await page.go_forward()
    await page.locator("#detail-dialog").wait_for(state="visible")
    assert await page.locator("#detail-filename").inner_text() == "awi.md"
    await page.keyboard.press("Escape")

    assert not await _shift_click_default_prevented(link)


@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_copy_failure_survives_screen_switch(screen_harness: _ScreenHarness) -> None:
    """コピーの失敗は画面を切り替えて戻った後も保存先・対象と理由を保持する。"""
    harness = screen_harness
    page = harness.page
    await page.add_init_script(
        "Object.defineProperty(navigator, 'clipboard', {value: {writeText: async () => {throw new Error('書込拒否')}}})"
    )
    await page.goto(harness.base_url + "/")
    button = page.locator("#entry-list .entry-copy").first
    await button.wait_for(state="visible")
    target = await button.get_attribute("data-key")
    assert target is not None
    await button.click()
    notice = page.locator("#operation-notice")
    await playwright.async_api.expect(notice).to_contain_text(f"WI / ブラウザー / {harness.root.parent}")
    await playwright.async_api.expect(notice).to_contain_text(target)
    await page.locator('#screen-wi nav a[href="/wi-processing-lists"]').click()
    await page.locator('#screen-plans nav a[href="/"]').click()
    await playwright.async_api.expect(notice).to_be_visible()
    await playwright.async_api.expect(notice).to_contain_text("書込拒否")


@pytest.mark.parametrize("width", [320, 1920])
@pytest.mark.asyncio(loop_scope="session")
async def test_copy_all_is_above_individual_copy(browser_harness: _BrowserHarness, width: int) -> None:
    page = browser_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await _observe_screen_requests(page)
    await page.goto(browser_harness.base_url + "/")
    await _wait_screen_requests_consumed(page, ("/api/events",))
    await _wait_wi_initial_load(page)
    button = page.get_by_role("button", name="フィルターに一致する全ページをコピー", exact=True)
    individual = page.locator("#entry-list .entry-copy").first
    await playwright.async_api.expect(button).to_be_visible()
    await playwright.async_api.expect(individual).to_be_visible()
    await playwright.async_api.expect(button.locator("span")).to_have_count(0)
    await playwright.async_api.expect(button).to_have_text("全ページをコピー")
    await playwright.async_api.expect(button).to_have_attribute("title", "フィルターに一致する全ページをコピー")
    await playwright.async_api.expect(button).not_to_have_accessible_description(re.compile(r"^通常表示:"))
    await individual.scroll_into_view_if_needed()
    await playwright.async_api.expect(individual).to_be_in_viewport()
    button_box = await button.bounding_box()
    individual_box = await individual.bounding_box()
    assert button_box is not None and individual_box is not None
    assert button_box["y"] + button_box["height"] <= individual_box["y"]
    assert 0 <= button_box["x"] < width
    assert 0 <= individual_box["x"] < width
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.cpu_limit(
    1.75,
    reason=(
        "検索・対象条件に一致する全ページを取得し、個別コピー形式でコピーする。実ブラウザーの観測と"
        "trace回収が必要（CPU最大実測0.724秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_copy_all_work_items_preserves_filters_across_pages(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    expected = set()
    for index in range(301):
        filename = f"copy-all-{index:03}.md"
        summary = f"コピー対象 {index}"
        expected.add(f"{filename} {summary}")
        path = _entry_path(harness.root, filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        state = "processing" if index == 0 else "inbox"
        path.write_text(f"---\ntype: awi\nstate: {state}\ntarget_repo: copy/repo\n---\n\n{summary}\n", encoding="utf-8")
    _entry_path(harness.root, "copy-excluded.md").write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: copy/repo\n---\n\n検索語に一致しない除外項目\n", encoding="utf-8"
    )
    await harness.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=harness.base_url)
    await page.set_viewport_size({"width": 320, "height": 800})
    await page.goto(harness.base_url + "/")
    await playwright.async_api.expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
    counts = page.locator("#wi-state-counts")
    expect = playwright.async_api.expect
    await expect(counts).to_have_text("着手可能 305件、処理中 1件、冷却中 0件、依存待ち 0件")
    await expect(page.get_by_text(re.compile(r"^表示中: \d+件"))).to_have_count(0)
    await expect(page.locator("#wi-effective-conditions")).to_be_hidden()
    await expect(page.locator("#copy-all-button")).to_have_text("全ページをコピー")
    await page.get_by_role("button", name=re.compile("^次のページ")).click()
    await expect(page.locator("#pagination-status")).to_contain_text("ページ 2 / 2")
    await expect(counts).to_have_text("着手可能 305件、処理中 1件、冷却中 0件、依存待ち 0件")
    await _open_filters(page)
    await page.locator("#screen-wi").get_by_label("target_repo", exact=True).select_option("copy/repo")
    await page.get_by_label("ワークアイテムを検索", exact=True).fill("コピー対象")
    await playwright.async_api.expect(page.locator("#pagination-status")).to_have_text("ページ 1 / 2（全301件）")
    await expect(counts).to_have_text("着手可能 301件、処理中 1件、冷却中 0件、依存待ち 0件")
    await page.get_by_role("button", name=re.compile("^次のページ")).click()
    await playwright.async_api.expect(page.locator("#pagination-status")).to_have_text("ページ 2 / 2（全301件）")
    await expect(counts).to_have_text("着手可能 301件、処理中 1件、冷却中 0件、依存待ち 0件")
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(1)
    started = asyncio.Event()
    release = asyncio.Event()

    async def delay_copy(route: playwright.async_api.Route) -> None:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query)
        if query.get("target_repo") == ["copy/repo"] and "page" not in query:
            started.set()
            await release.wait()
        await route.continue_()

    await page.route("**/api/entries?*", delay_copy)
    try:
        await page.get_by_role("button", name="フィルターに一致する全ページをコピー", exact=True).click()
        await asyncio.wait_for(started.wait(), timeout=5)
        await playwright.async_api.expect(page.locator("#copy-all-button")).to_be_disabled()
        await playwright.async_api.expect(page.locator("#copy-all-button")).to_have_attribute("aria-busy", "true")
        await playwright.async_api.expect(page.locator("#copy-all-button")).to_have_accessible_name(
            "フィルターに一致する全ページをコピー"
        )
        await playwright.async_api.expect(page.locator("#copy-all-status")).to_be_hidden()
    finally:
        release.set()
    await playwright.async_api.expect(page.locator("#copy-all-button use")).to_have_attribute("href", "#icon-check")
    await playwright.async_api.expect(page.locator("#copy-all-announcement")).to_have_text("301件をコピーしました。")
    await playwright.async_api.expect(page.locator("#copy-all-status")).to_be_hidden()
    copied = (await page.evaluate("navigator.clipboard.readText()")).splitlines()
    assert len(copied) == 301
    assert set(copied) == expected
    await playwright.async_api.expect(page.locator("#pagination-status")).to_have_text("ページ 2 / 2（全301件）")
    await playwright.async_api.expect(page.locator("#copy-all-button")).to_be_enabled()
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    await page.unroute("**/api/entries?*", delay_copy)


@pytest.mark.asyncio(loop_scope="session")
async def test_copy_all_work_items_reports_empty_and_clipboard_failure(browser_harness: _BrowserHarness) -> None:
    """0件ではコピーを行わず、権限拒否は再操作できるエラーとして表示する。"""
    page = browser_harness.page
    await page.add_init_script(
        "Object.defineProperty(navigator, 'clipboard', {value: {writeText: async () => {throw new Error('書込拒否')}}})"
    )
    await page.goto(browser_harness.base_url + "/")
    await playwright.async_api.expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
    await _open_filters(page)
    await page.get_by_label("ワークアイテムを検索", exact=True).fill("一致しない検索")
    await playwright.async_api.expect(page.locator("#empty-state")).to_be_visible()
    await page.get_by_role("button", name="フィルターに一致する全ページをコピー", exact=True).click()
    await playwright.async_api.expect(page.locator("#copy-all-status")).to_contain_text("項目は0件")
    await playwright.async_api.expect(page.locator("#operation-notice")).to_be_hidden()
    await page.get_by_role("button", name="条件をクリア", exact=True).first.click()
    await playwright.async_api.expect(page.locator('.entry-select[data-key="awi.md"]')).to_be_visible()
    await page.get_by_role("button", name="フィルターに一致する全ページをコピー", exact=True).click()
    await playwright.async_api.expect(page.locator("#operation-notice")).to_contain_text("書込拒否")
    await playwright.async_api.expect(page.locator("#copy-all-status")).to_be_empty()
    await playwright.async_api.expect(page.locator("#operation-notice")).to_contain_text("再度実行してください")
    await playwright.async_api.expect(page.locator("#copy-all-button")).to_be_enabled()


@pytest.mark.asyncio(loop_scope="session")
async def test_copy_all_feedback_follows_current_filters(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    for suffix, title in (("first", "コピー状態 一番"), ("second", "コピー状態 二番")):
        path = _entry_path(harness.root, f"copy-feedback-{suffix}.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ntype: awi\nstate: inbox\ntarget_repo: copy/repo\n---\n\n{title}\n", encoding="utf-8")
    await harness.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=harness.base_url)
    await page.set_viewport_size({"width": 390, "height": 800})
    await page.goto(harness.base_url + "/")
    await playwright.async_api.expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
    await _open_filters(page)
    search = page.get_by_label("ワークアイテムを検索", exact=True)
    await search.fill("コピー状態")
    rows = page.locator("#entry-list .entry-select")
    await playwright.async_api.expect(rows).to_have_count(2)
    button = page.get_by_role("button", name="フィルターに一致する全ページをコピー", exact=True)
    icon = button.locator("use")
    status = page.locator("#copy-all-announcement")
    await button.click()
    await playwright.async_api.expect(icon).to_have_attribute("href", "#icon-check")
    await playwright.async_api.expect(status).to_have_text("2件をコピーしました。")
    await playwright.async_api.expect(page.locator("#copy-all-status")).to_be_hidden()
    assert set((await page.evaluate("navigator.clipboard.readText()")).splitlines()) == {
        "copy-feedback-first.md コピー状態 一番",
        "copy-feedback-second.md コピー状態 二番",
    }

    await search.fill("コピー状態 一番")
    await playwright.async_api.expect(icon).to_have_attribute("href", "#icon-copy")
    await playwright.async_api.expect(status).to_be_empty()
    await playwright.async_api.expect(rows).to_have_count(1)
    await button.click()
    await playwright.async_api.expect(icon).to_have_attribute("href", "#icon-check")
    await playwright.async_api.expect(status).to_have_text("1件をコピーしました。")
    await playwright.async_api.expect(page.locator("#copy-all-status")).to_be_hidden()
    assert await page.evaluate("navigator.clipboard.readText()") == "copy-feedback-first.md コピー状態 一番"
    await playwright.async_api.expect(icon).to_have_attribute("href", "#icon-copy")
    await playwright.async_api.expect(status).to_be_empty()


@pytest.mark.asyncio(loop_scope="session")
async def test_copy_all_delayed_feedback_does_not_return_to_old_filter(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    path = _entry_path(harness.root, "copy-delayed.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\ntype: awi\nstate: inbox\ntarget_repo: copy/repo\n---\n\nコピー遅延の対象\n", encoding="utf-8")
    await harness.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=harness.base_url)
    await page.goto(harness.base_url + "/")
    await playwright.async_api.expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
    await _open_filters(page)
    search = page.get_by_label("ワークアイテムを検索", exact=True)
    await search.fill("コピー遅延の対象")
    rows = page.locator("#entry-list .entry-select")
    await playwright.async_api.expect(rows).to_have_count(1)
    started, release = asyncio.Event(), asyncio.Event()

    async def delay_copy(route: playwright.async_api.Route) -> None:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query)
        if "page" not in query:
            started.set()
            await release.wait()
        await route.continue_()

    await page.route("**/api/entries?*", delay_copy)
    button = page.locator("#copy-all-button")
    try:
        await button.click()
        await asyncio.wait_for(started.wait(), timeout=5)
        await search.fill("一致しない検索")
        await playwright.async_api.expect(page.locator("#empty-state")).to_be_visible()
        await search.fill("コピー遅延の対象")
        await playwright.async_api.expect(rows).to_have_count(1)
    finally:
        release.set()
    await playwright.async_api.expect(button).to_be_enabled()
    await playwright.async_api.expect(button.locator("use")).to_have_attribute("href", "#icon-copy")
    await playwright.async_api.expect(page.locator("#copy-all-announcement")).to_be_empty()
    assert await page.evaluate("navigator.clipboard.readText()") == "copy-delayed.md コピー遅延の対象"
    await page.unroute("**/api/entries?*", delay_copy)


@pytest.mark.asyncio(loop_scope="session")
async def test_page_and_copy_buttons_keep_keyboard_focus_while_and_after_loading(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    expect = playwright.async_api.expect
    for index in range(601):
        path = _entry_path(harness.root, f"focus-{index:03}.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ntype: awi\nstate: inbox\ntarget_repo: focus/repo\n---\n\n項目 {index}\n", encoding="utf-8")
    await harness.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=harness.base_url)
    await page.goto(harness.base_url + "/")
    status = page.locator("#pagination-status")
    await expect(status).to_contain_text("ページ 1 / 3")
    # pyfltr: allow-comment 新規UWIの通知の基準を取る要求が一覧の表示の後に続くため、初期読み込みを終えてから数える。
    await expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
    release = asyncio.Event()
    requests: list[str] = []

    async def held(route: playwright.async_api.Route) -> None:
        requests.append(route.request.url)
        await release.wait()
        await route.continue_()

    await page.route("**/api/entries?*", held)
    try:
        for button, expected, available in (
            ("#next-page-button", "ページ 2 / 3", True),
            ("#previous-page-button", "ページ 1 / 3", False),
        ):
            release.clear()
            pressed = page.locator(button)
            await pressed.focus()
            await pressed.press("Enter")
            await expect(pressed).to_be_disabled()
            await expect(pressed).to_be_focused()
            await pressed.press("Enter")
            release.set()
            await expect(status).to_contain_text(expected)
            await expect(pressed).to_be_enabled(enabled=available)
            await expect(pressed).to_be_focused()
        assert len(requests) == 2
        release.clear()
        copy = page.locator("#copy-all-button")
        await copy.focus()
        await copy.press("Enter")
        await expect(copy).to_have_attribute("aria-busy", "true")
        await expect(copy).to_be_disabled()
        await expect(copy).to_be_focused()
        await copy.press("Enter")
        release.set()
        await expect(page.locator("#copy-all-announcement")).to_have_text(re.compile(r"^\d+件をコピーしました。$"))
        await expect(copy).to_be_enabled()
        await expect(copy).to_be_focused()
        assert len(requests) == 3
    finally:
        release.set()
        await page.unroute("**/api/entries?*", held)
