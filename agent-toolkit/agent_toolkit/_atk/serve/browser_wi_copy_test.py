import asyncio
import urllib.parse

import playwright.async_api
import pytest

from agent_toolkit._atk.serve.browser_settings_test import _screenshot
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _observe_screen_requests,
    _open_filters,
    _shift_click_default_prevented,
    _wait_screen_requests_consumed,
    _wait_wi_initial_load,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path
from agent_toolkit._testing.serve_layout_guard import ACTION_GAPS_SCRIPT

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
async def test_entry_copy_button_copies_filename_without_selecting(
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
    assert await page.evaluate("() => navigator.clipboard.readText()") == filename
    await playwright.async_api.expect(page.locator("#result-status")).to_contain_text("コピーしました")
    await assert_readable()
    assert await page.locator("#detail-dialog").evaluate("element => element.open") is False


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("width", [320, 1280])
async def test_duplicate_titles_are_not_displayed_or_copied(browser_harness: _BrowserHarness, width: int) -> None:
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
    for filename, (_, displayed) in samples.items():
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
        await row.get_by_role("button", name=f"{filename}のファイル名をコピー").click()
        assert await page.evaluate("() => navigator.clipboard.readText()") == filename
    await page.locator('.entry-select[data-key="unique-title-same.md"]').click()
    await expect(page.locator("#detail-filename")).to_have_text("unique-title-same.md")
    await page.locator("#detail-copy").click()
    await expect(page.locator("#detail-announcement")).to_contain_text("コピーしました")
    assert await page.evaluate("navigator.clipboard.readText()") == "unique-title-same.md"
    await page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: null})")
    await page.locator("#detail-copy").click()
    await expect(page.locator("#detail-alert")).to_contain_text("クリップボード権限")
    await expect(page.locator("#detail-announcement")).to_have_text("")
    await expect(page.locator("#detail-copy")).to_have_attribute("data-copied", "false")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(("width", "height"), [(1280, 800), (320, 640)])
async def test_detail_header_actions_are_one_evenly_spaced_group(
    screen_harness: _ScreenHarness, width: int, height: int
) -> None:
    """コピーと、共通関数が足す「先頭へ」「末尾へ」は1つの操作群として間を空けずに同じ高さで並ぶ。 pyfltr: allow-comment"""
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": height})
    await page.goto(screen_harness.base_url + "/?filename=awi.md")
    header = page.locator("#detail-dialog .dialog-header")
    await playwright.async_api.expect(header.get_by_role("button", name="末尾へ")).to_be_visible()
    groups = await header.evaluate(ACTION_GAPS_SCRIPT)
    assert [group["labels"] for group in groups] == [["ファイル名をコピー", "先頭へ", "末尾へ"]]
    gaps = groups[0]["gaps"]
    assert len(gaps) == 2 and gaps[0] == gaps[1] == 0, groups
    assert len(set(groups[0]["tops"])) == 1, groups
    close = await header.get_by_role("button", name="閉じる").bounding_box()
    last = await header.get_by_role("button", name="末尾へ").bounding_box()
    assert close is not None and last is not None
    # 広い幅では閉じる操作と同じ行に、群から離して続く。狭い幅では群だけが次の行へ回る。 pyfltr: allow-comment
    if width >= 1280:
        assert close["x"] - (last["x"] + last["width"]) > gaps[0]
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    await _screenshot(page, f"wi-detail-actions-{width}")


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
    """コピーの失敗は画面を切り替えて戻った後も対象と次の操作を保持する。  pyfltr: allow-comment"""
    harness = screen_harness
    page = harness.page
    await page.add_init_script(
        "Object.defineProperty(navigator, 'clipboard', {value: {writeText: async () => {throw new Error('書込拒否')}}})"
    )
    await page.goto(harness.base_url + "/")
    button = page.locator("#entry-list .entry-copy").first
    await button.wait_for(state="visible")
    target = await page.locator("#entry-list .entry-select").first.get_attribute("data-key")
    assert target is not None
    await button.click()
    notice = page.locator("#operation-notice")
    await playwright.async_api.expect(notice).to_contain_text(target)
    await page.locator('#screen-wi nav a[href="/wi-processing-lists"]').click()
    await page.locator('#screen-plans nav a[href="/"]').click()
    await playwright.async_api.expect(notice).to_be_visible()
    await playwright.async_api.expect(notice).to_contain_text("クリップボード権限")
    # pyfltr: allow-comment 押し直して成功したら失敗の通知を消し、コピーと関係のない通知は残す。
    await page.evaluate("() => { navigator.clipboard.writeText = async () => {}; }")
    await button.click()
    await playwright.async_api.expect(button).to_have_attribute("data-copied", "true")
    await playwright.async_api.expect(notice).to_be_hidden()
    await page.route("**/api/sync", lambda route: route.fulfill(status=500, json={"error": "同期の失敗"}))
    await page.locator("#refresh-button").click()
    await playwright.async_api.expect(notice).to_contain_text("同期の失敗")
    await button.click()
    await playwright.async_api.expect(page.locator("#result-status")).to_contain_text("コピーしました")
    await playwright.async_api.expect(notice).to_contain_text("同期の失敗")


@pytest.mark.asyncio(loop_scope="session")
async def test_page_buttons_keep_keyboard_focus_while_and_after_loading(browser_harness: _BrowserHarness) -> None:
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
    finally:
        release.set()
        await page.unroute("**/api/entries?*", held)
