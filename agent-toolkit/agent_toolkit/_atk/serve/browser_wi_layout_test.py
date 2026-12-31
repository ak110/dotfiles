import datetime
import json

import playwright.async_api
import pytest

from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.serve_browser_harness_support import _LONG_UNKNOWN_FRONTMATTER_KEY, _ScreenHarness
from agent_toolkit._testing.serve_browser_layout_support import (
    SHORT_CELLS,
    SHORT_COLUMN_TABLES,
    measure,
    measure_all,
    measured_box,
    short_cell_lines,
)
from agent_toolkit._testing.serve_browser_support import (
    _at_viewport,
    _BrowserHarness,
    _open_filters,
    _open_question,
    _wait_connected,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.asyncio(loop_scope="session")
async def test_narrow_work_items_keep_unique_identifiers_visible(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    names = [f"same-prefix-unique-00{index}.md" for index in (1, 2)]
    for index, name in enumerate(names):
        (_entry_path(browser_harness.root, name)).write_text(
            f"---\ntype: awi\nstate: inbox\ntarget_repo: example/repo-{index}\n---\n\n" + "同じ要約の接頭辞" * 30 + "\n",
            encoding="utf-8",
        )
    for width in [320, 1280]:
        async with _at_viewport(page, width, 800):
            await page.goto(browser_harness.base_url + "/")
            for name in names:
                row = page.locator(".entry-row").filter(has=page.locator(".entry-select", has_text=name))
                for selector in (".filename-cell", ".target-repo-cell"):
                    cell = row.locator(selector)
                    await playwright.async_api.expect(cell).to_be_visible()
                    assert await measure(cell, "element => element.scrollWidth <= element.clientWidth")
                await row.click()
                await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(name)
                await page.locator("#detail-close-button").click()
            assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_shows_cooldown_but_opens_detail_for_deadline(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    filename = "20251201-235500-004.md"
    _entry_path(browser_harness.root, filename).write_text(
        "---\ntype: awi\nstate: inbox\ncooldown_until: '2099-01-02T00:00:10+00:00'\n---\n\n# 冷却中の項目\n",
        encoding="utf-8",
    )
    for width in [320, 1280]:
        async with _at_viewport(page, width, 840):
            await page.goto(browser_harness.base_url + "/")
            row = page.locator(".entry-row").filter(has=page.get_by_text(filename, exact=True))
            await playwright.async_api.expect(row.locator(".state-badge")).to_have_text("cooldown")
            expect = playwright.async_api.expect
            await expect(row.locator("time")).to_have_count(0)
            await expect(row).not_to_contain_text("2099-01-02 09:00")
            assert await row.locator(".state-badge").get_attribute("title") is None
            assert "2099-01-02 09:00" not in (await row.locator(".entry-select").get_attribute("aria-label") or "")
            geometry = await measure(
                row,
                """row => {
                const scroller = row.closest('.wi-table-scroll');
                const clip = scroller.getBoundingClientRect();
                const bounds = ['.entry-select', '.state-badge'].map(selector => {
                    const range = document.createRange();
                    range.selectNodeContents(row.querySelector(selector));
                    return [...range.getClientRects()].map(rect => [rect.left, rect.right]);
                });
                return {left: clip.left, right: clip.right, scroll: scroller.scrollLeft, bounds};
            }""",
            )
            assert geometry["scroll"] == 0
            assert all(
                fragments and all(geometry["left"] <= left < right <= geometry["right"] for left, right in fragments)
                for fragments in geometry["bounds"]
            ), geometry
            await row.locator(".entry-select").click()
            await expect(page.locator("#detail-metadata")).to_contain_text("cooldown_until2099-01-02T00:00:10+00:00")


@pytest.mark.cpu_limit(
    1.75,
    reason=(
        "カード・列表示の画面幅で横overflow、固定領域、タッチ寸法、Markdown表示を検証する"
        "。実ブラウザーの観測とトレース回収が必要（CPU最大実測0.669秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_responsive_layout_dialog_scroll_and_markdown(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    await _open_filters(page)

    for width, height in [(390, 844), (768, 1024), (1280, 800), (1920, 800)]:
        await page.set_viewport_size({"width": width, "height": height})
        assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert await measure(page.locator(".entry-copy").first, "element => element.scrollWidth <= element.clientWidth")
        row = await _open_question(page)
        dialog = page.locator("#detail-dialog")
        await playwright.async_api.expect(dialog.locator("#detail-metadata")).to_contain_text("priority")
        await playwright.async_api.expect(dialog.locator("#detail-metadata")).to_contain_text('"branch": "main"')
        assert await dialog.locator("#detail-metadata dt").filter(has_text=_LONG_UNKNOWN_FRONTMATTER_KEY).count() == 1
        metadata_labels = await dialog.locator("#detail-metadata dt").all_text_contents()
        assert metadata_labels.index("z_key") < metadata_labels.index("int: 1")
        assert metadata_labels.index("int: 1") < metadata_labels.index("1")
        assert metadata_labels.index("1") < metadata_labels.index("a_key")
        metadata_columns = await measure(
            dialog.locator("#detail-metadata"),
            "element => getComputedStyle(element).gridTemplateColumns.trim().split(/\\s+/).length",
        )
        assert metadata_columns == (1 if width <= 608 else 2)
        assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        close_button = dialog.get_by_role("button", name="閉じる")
        close_box = await measured_box(close_button)
        assert close_box is not None
        assert close_box["width"] >= 44
        assert close_box["height"] >= 40

        body = dialog.locator(".dialog-body")
        scroll_metrics = await measure(body, "element => ({client: element.clientHeight, scroll: element.scrollHeight})")
        assert scroll_metrics["scroll"] > scroll_metrics["client"]
        header_before = await measured_box(dialog.locator(".dialog-header"))
        footer_before = await measured_box(dialog.locator(".dialog-footer"))
        await body.evaluate("element => { element.scrollTop = 300; }")
        header_after = await measured_box(dialog.locator(".dialog-header"))
        footer_after = await measured_box(dialog.locator(".dialog-footer"))
        assert header_before == header_after
        assert footer_before == footer_after
        assert await measure(dialog.locator("pre"), "element => getComputedStyle(element).whiteSpace") == "pre-wrap"
        inline_background = await measure(
            dialog.locator("p code").first, "element => getComputedStyle(element).backgroundColor"
        )
        assert inline_background not in {"rgba(0, 0, 0, 0)", "transparent"}
        await page.keyboard.press("Escape")
        await playwright.async_api.expect(row).to_be_focused()
        await row.click()
        await playwright.async_api.expect(dialog).to_be_visible()
        assert await measure(body, "element => element.scrollTop") == 0
        await page.keyboard.press("Escape")
        await playwright.async_api.expect(row).to_be_focused()


@pytest.mark.asyncio(loop_scope="session")
async def test_mobile_wi_list_starts_with_identifiable_entries(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.set_viewport_size({"width": 390, "height": 844})
    await page.goto(browser_harness.base_url + "/")
    row = page.locator("#entry-list .entry-row").first
    await row.wait_for(state="visible")
    await _wait_connected(page)

    await playwright.async_api.expect(page.locator("#wi-filter-options")).to_be_hidden()
    table = page.get_by_role("table", name="ワークアイテム一覧", exact=True)
    expect = playwright.async_api.expect
    await expect(page.locator("#clear-filters-button")).to_be_hidden()
    await expect(table.get_by_role("columnheader")).to_have_text(["filename", "labels", "type", "target_repo", "title", "操作"])
    await expect(row.get_by_role("cell")).to_have_count(6)
    await expect(row.locator("time.row-update-time")).to_have_count(0)
    assert await measure(row.locator(".entry-select"), "node => parseInt(getComputedStyle(node).fontWeight)") == await measure(
        row.locator(".summary-cell"), "node => parseInt(getComputedStyle(node).fontWeight)"
    )
    summary_box = await measured_box(row.locator(".summary-cell"))
    status_box = await measured_box(row.locator(".status-cell"))
    filename_box = await measured_box(row.locator(".filename-cell"))
    target_box = await measured_box(row.locator(".target-repo-cell"))
    row_box = await measured_box(row)
    assert summary_box is not None
    assert status_box is not None
    assert filename_box is not None
    assert target_box is not None
    assert row_box is not None
    kind_box = await measured_box(row.locator(".entry-kind"))
    assert kind_box is not None
    assert filename_box["y"] < status_box["y"] < summary_box["y"]
    assert abs(status_box["y"] - kind_box["y"]) < status_box["height"]
    assert abs(status_box["y"] - target_box["y"]) < status_box["height"]
    assert status_box["x"] < kind_box["x"] < target_box["x"]
    assert all(
        row_box["x"] <= box["x"] and box["x"] + box["width"] <= row_box["x"] + row_box["width"] + 1
        for box in (filename_box, kind_box, status_box, target_box, summary_box)
    )
    await expect(row.locator(".state-badge")).to_be_in_viewport(ratio=1)
    assert all(
        row_box["y"] <= box["y"] < row_box["y"] + row_box["height"]
        for box in (filename_box, kind_box, status_box, target_box, summary_box)
    )
    for cell in (".filename-cell", ".summary-cell", ".target-repo-cell"):
        await playwright.async_api.expect(row.locator(cell)).to_be_in_viewport()
    assert row_box["y"] >= 0
    assert row_box["y"] + row_box["height"] <= 844

    summary = page.get_by_role("alert").locator("summary")
    await playwright.async_api.expect(summary).to_be_visible()
    await playwright.async_api.expect(summary).to_contain_text("一覧から除外したファイルの警告: 1件")
    full_text = page.locator("#list-warning")
    await playwright.async_api.expect(full_text).to_be_hidden()
    await summary.click()
    await playwright.async_api.expect(full_text).to_be_visible()
    for expected in (
        str(_entry_path(browser_harness.root, "invalid.md")),
        "UTF-8として読み取れません",
        "UTF-8として保存し直す",
    ):
        await playwright.async_api.expect(full_text).to_contain_text(expected, use_inner_text=True)
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_global_error_can_be_closed_and_redisplayed_on_narrow_screen(
    browser_harness: _BrowserHarness,
) -> None:
    page = browser_harness.page
    await page.set_viewport_size({"width": 390, "height": 844})
    await page.goto(browser_harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    await _wait_connected(page)
    error_region = page.locator("#operation-notice")
    error_message = page.locator("#operation-notice-message")
    close_button = page.get_by_role("button", name="操作通知を閉じる")
    sync_context = f"［WI / browser-test / {browser_harness.root}］"

    async def fail_first_list_request(route: playwright.async_api.Route) -> None:
        await route.fulfill(
            status=500,
            content_type="application/json",
            body='{"error":"一覧取得失敗"}',
        )

    await page.route("**/api/sync", fail_first_list_request)
    await page.locator("#refresh-button").click()
    await playwright.async_api.expect(error_message).to_contain_text(f"Git同期に失敗しました。一覧取得失敗 {sync_context}")
    await playwright.async_api.expect(error_region).to_be_visible()
    await page.unroute("**/api/sync", fail_first_list_request)
    await close_button.focus()
    await playwright.async_api.expect(close_button).to_be_focused()
    await page.keyboard.press("Enter")
    await playwright.async_api.expect(error_region).to_be_hidden()
    await playwright.async_api.expect(page.locator("#refresh-button")).to_be_focused()

    async def fail_second_list_request(route: playwright.async_api.Route) -> None:
        await route.fulfill(
            status=500,
            content_type="application/json",
            body='{"error":"後続のエラー"}',
        )

    await page.route("**/api/sync", fail_second_list_request)
    await page.locator("#refresh-button").click()
    await playwright.async_api.expect(error_message).to_contain_text(f"Git同期に失敗しました。後続のエラー {sync_context}")
    await playwright.async_api.expect(error_region).to_be_visible()

    metrics = await measure(
        error_region,
        """element => {
          const message = element.querySelector('.ui-toast-text').getBoundingClientRect();
          const close = element.querySelector('.ui-toast-close').getBoundingClientRect();
          return {
            scrollWidth: document.documentElement.scrollWidth,
            viewportWidth: window.innerWidth,
            regionRight: element.getBoundingClientRect().right,
            messageRight: message.right,
            closeLeft: close.left,
            closeRight: close.right,
            closeWidth: close.width,
            closeHeight: close.height
          };
        }""",
    )
    assert metrics["scrollWidth"] <= metrics["viewportWidth"]
    assert metrics["regionRight"] <= metrics["viewportWidth"]
    assert metrics["messageRight"] <= metrics["closeLeft"]
    assert metrics["closeRight"] <= metrics["viewportWidth"]
    assert metrics["closeWidth"] >= 44
    assert metrics["closeHeight"] >= 40
    await page.unroute("**/api/sync", fail_second_list_request)


_NOTICE_REACH_SCRIPT = """button => {
  const scrollArea = button.closest('.wi-screen-scroll');
  const noticeTop = document.getElementById('operation-notice').getBoundingClientRect().top;
  scrollArea.scrollTop += button.getBoundingClientRect().bottom - noticeTop + 1;
  const rect = button.getBoundingClientRect();
  const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
  return Boolean(hit && button.contains(hit));
}"""


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("long_error", "sizes"), [(False, ((390, 700), (320, 720))), (True, ((320, 720),))], ids=["short", "long"]
)
async def test_sync_error_notice_does_not_block_list_controls_on_narrow_screen(
    browser_harness: _BrowserHarness, long_error: bool, sizes: tuple[tuple[int, int], ...]
) -> None:
    page = browser_harness.page
    rows = page.locator("#entry-list .entry-select")
    controls = ["#refresh-button", "#create-button", "#search-input"]

    async def control_positions() -> list[dict[str, float]]:
        return [await measure(page.locator(selector), "e => e.getBoundingClientRect().toJSON()") for selector in controls]

    async def fail_sync(route: playwright.async_api.Route) -> None:
        await route.fulfill(status=500, json={"error": error})

    for width, height in sizes:
        async with _at_viewport(page, width, height):
            await page.goto(browser_harness.base_url + "/")
            await rows.first.wait_for(state="visible")
            await _wait_connected(page)
            await page.locator("#search-input").fill("編集対象")
            await playwright.async_api.expect(rows).to_have_count(1)
            await playwright.async_api.expect(page.locator("#result-status")).to_have_text("1件を表示")
            before = await control_positions()

            error = "同期失敗"
            if long_error:
                error += " /" + "private-notes/work-items/" * 10 + "診断の末尾"

            await page.route("**/api/sync", fail_sync)
            await page.locator("#refresh-button").click()
            notice = page.locator("#operation-notice")
            message = page.locator("#operation-notice-message")
            await playwright.async_api.expect(notice).to_be_visible()
            await playwright.async_api.expect(message).to_contain_text(error)
            assert await control_positions() == before
            await playwright.async_api.expect(page.locator("#refresh-button")).to_be_focused()
            copy_button = page.locator("#entry-list .entry-copy").first
            assert await measure(rows.first, _NOTICE_REACH_SCRIPT), "先頭行が通知に覆われる"
            assert await measure(copy_button, _NOTICE_REACH_SCRIPT), "コピーが通知に覆われる"
            await browser_harness.context.grant_permissions(
                ["clipboard-read", "clipboard-write"], origin=browser_harness.base_url
            )
            box = await measured_box(copy_button)
            assert box is not None
            await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            await playwright.async_api.expect(page.locator("#result-status")).to_contain_text("コピーしました")

            copied = await page.evaluate("navigator.clipboard.readText()")
            assert await copy_button.get_attribute("data-copy-key") == f"entry:{copied}"
            if long_error:
                await playwright.async_api.expect(message).to_contain_text("Git同期に失敗しました。")
                assert await measure(message, "e => e.scrollTop === 0")
                await message.hover()
                await page.mouse.wheel(0, 5000)
                await page.wait_for_function(
                    """() => {
                      const e = document.getElementById('operation-notice-message');
                      return e.scrollTop > 0 && e.scrollHeight - e.scrollTop <= e.clientHeight + 1;
                    }"""
                )
                error += "（再試行）"
                # 読み込み中で押せない間に押すと、Playwrightが画面を送りながら押し直し、位置がずれる。 pyfltr: allow-comment(外部制約)
                await playwright.async_api.expect(page.locator("#refresh-button")).to_be_enabled()
                await page.locator("#refresh-button").click()
                await playwright.async_api.expect(message).to_contain_text(error)
                assert await measure(message, "e => e.scrollTop === 0")

            await page.unroute("**/api/sync", fail_sync)
            await page.get_by_role("button", name="操作通知を閉じる").click()
            await playwright.async_api.expect(notice).to_be_hidden()
            pressed = page.locator("#refresh-button") if long_error else copy_button
            await playwright.async_api.expect(pressed).to_be_focused()
            assert await control_positions() == before

            await page.route("**/api/sync", fail_sync)
            await page.locator("#refresh-button").click()
            await playwright.async_api.expect(notice).to_be_visible()
            await page.unroute("**/api/sync", fail_sync)
            if long_error:
                await page.locator("#search-input").clear()
                await playwright.async_api.expect(rows.nth(1)).to_be_visible()
                for row in await rows.all():
                    await playwright.async_api.expect(notice).to_be_visible()
                    assert await measure(row, _NOTICE_REACH_SCRIPT), f"{await row.inner_text()}が通知に覆われる"
                    await row.click()
                    await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(await row.inner_text())
                    await page.locator("#detail-close-button").click()
                await playwright.async_api.expect(notice).to_be_visible()
            scroll_area = page.locator("#screen-wi .wi-screen-scroll")
            last_row = rows.last
            await scroll_area.evaluate("e => { e.scrollTop = e.scrollHeight; }")
            scrolled = (await measure(scroll_area, "e => e.scrollTop"), await measured_box(last_row))
            await notice.get_by_role("button", name="操作通知を閉じる").click()
            await playwright.async_api.expect(notice).to_be_hidden()
            await page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            assert (await measure(scroll_area, "e => e.scrollTop"), await measured_box(last_row)) == scrolled
            await scroll_area.evaluate("e => { e.scrollTop = 0; }")
            await playwright.async_api.expect(notice).to_have_attribute("hidden", "")


@pytest.mark.asyncio(loop_scope="session")
async def test_entry_counts_scroll_with_the_list(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.set_viewport_size({"width": 1280, "height": 360})
    await page.goto(browser_harness.base_url + "/")
    last = page.locator("#entry-list .entry-select").last
    counts = page.locator("#screen-wi .entry-columns")
    await playwright.async_api.expect(counts).to_be_in_viewport()
    await last.scroll_into_view_if_needed()
    await playwright.async_api.expect(last).to_be_in_viewport()
    await playwright.async_api.expect(counts).not_to_be_in_viewport()
    await playwright.async_api.expect(page.get_by_role("navigation", name="画面")).to_be_in_viewport()


@pytest.mark.asyncio(loop_scope="session")
async def test_long_unknown_metadata_key_wraps_at_narrow_viewport(
    browser_harness: _BrowserHarness,
) -> None:
    page = browser_harness.page
    await page.set_viewport_size({"width": 390, "height": 844})
    await page.goto(browser_harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    await _open_question(page)

    dialog = page.locator("#detail-dialog")
    long_key_term = dialog.locator("#detail-metadata dt").filter(has_text=_LONG_UNKNOWN_FRONTMATTER_KEY)
    await playwright.async_api.expect(long_key_term).to_have_count(1)

    metrics_handle = await page.wait_for_function(
        """key => {
          const metadata = document.querySelector('#detail-metadata');
          const terms = [...(metadata?.querySelectorAll('dt') ?? [])]
            .filter(element => element.textContent === key);
          if (terms.length !== 1) return false;
          const term = terms[0];
          if (!term.checkVisibility()) return false;
          return {
            termWidth: term.getBoundingClientRect().width,
            metadataWidth: metadata.getBoundingClientRect().width,
            termScrollWidth: term.scrollWidth,
            termClientWidth: term.clientWidth,
            documentScrollWidth: document.documentElement.scrollWidth,
            viewportWidth: window.innerWidth
          };
        }""",
        arg=_LONG_UNKNOWN_FRONTMATTER_KEY,
    )
    metrics = await metrics_handle.json_value()
    await metrics_handle.dispose()
    assert metrics["termWidth"] <= metrics["metadataWidth"]
    assert metrics["termScrollWidth"] <= metrics["termClientWidth"]
    assert metrics["documentScrollWidth"] <= metrics["viewportWidth"]


@pytest.mark.cpu_limit(
    1.75,
    reason=(
        "最長の状態表示を含む一覧でも固定列を折り返さず、全行を同じ高さで描画する。実ブラウザーの観測とt"
        "race回収が必要（CPU最大実測0.632秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_rows_keep_fixed_columns_and_equal_heights(screen_harness: _ScreenHarness) -> None:

    _entry_path(screen_harness.plan_path.parent.parent, f"{datetime.datetime.now():%Y%m%d}-123456-001.md").write_text(
        "---\ntype: uwi\nstate: processing\ntarget_repo: example/long-repository\nsource: human\n"
        "plan_file: /tmp/plan.md\n---\n\n長い要約を持つ確認事項 "
        + "要約" * 80
        + "\n\n<!-- ユーザーはこの行以降に回答を追記する -->\n",
        encoding="utf-8",
    )
    page = screen_harness.page
    await page.set_viewport_size({"width": 1920, "height": 800})
    await page.goto(screen_harness.base_url + "/")
    rows = page.locator("#entry-list .entry-row")
    await playwright.async_api.expect(rows).to_have_count(5)
    await playwright.async_api.expect(page.locator(".entry-columns")).to_be_visible()

    metrics = await measure_all(
        rows,
        """rows => rows.map(row => {
          const filename = row.querySelector('.filename-cell');
          const status = row.querySelector('.status-cell');
          const childHeights = Array.from(status.children).filter(child => !child.hidden)
            .map(child => child.getBoundingClientRect().height);
          return {
            height: row.getBoundingClientRect().height,
            filenameClientWidth: filename.clientWidth,
            filenameScrollWidth: filename.scrollWidth,
            statusHeight: status.getBoundingClientRect().height,
            tallestStatusChild: Math.max(...childHeights)
          };
        })""",
    )
    assert len({round(metric["height"], 1) for metric in metrics}) == 1
    assert all(metric["filenameScrollWidth"] <= metric["filenameClientWidth"] for metric in metrics)
    assert all(metric["statusHeight"] <= metric["tallestStatusChild"] + 1 for metric in metrics)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(0.75, reason="WIの表示を実ブラウザーで計測し、本文のみの更新前後を照合する。CI実測は0.530秒。")
async def test_wi_rows_are_readable_and_keep_geometry_on_text_only_update(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    prefix = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d")
    heading = "# 確認する項目"
    for index in range(1, 34):
        name = f"{prefix}-120000-{index:03d}.md"
        _entry_path(harness.root, name).write_text(
            f"---\ntype: awi\nstate: inbox\ntarget_repo: github.com/owner/project\n---\n\n{heading} {index}\n",
            encoding="utf-8",
        )
    await page.goto(harness.base_url + "/")
    rows = page.locator("#entry-list .entry-row")
    await playwright.async_api.expect(rows.filter(has_text="確認する項目")).to_have_count(33)
    summary = rows.filter(has_text="確認する項目").first.locator(".summary-cell")
    style = await measure(
        summary,
        "element => ({size: parseFloat(getComputedStyle(element).fontSize), "
        "line: parseFloat(getComputedStyle(element).lineHeight)})",
    )
    assert style["size"] >= 16
    assert style["line"] >= 1.5 * style["size"]
    await rows.last.scroll_into_view_if_needed()
    await playwright.async_api.expect(rows.last.locator(".entry-select")).to_be_in_viewport()
    entry = rows.filter(has=page.locator(f'.entry-select[data-key="{prefix}-120000-033.md"]'))
    await playwright.async_api.expect(entry.locator(".summary-cell")).to_have_text("確認する項目 33")
    await playwright.async_api.expect(entry.locator(".target-repo-cell")).to_have_text("project")
    await playwright.async_api.expect(entry.locator(".target-repo-cell")).to_have_attribute("title", "github.com/owner/project")
    geometry = "rows => rows.map(row => [row.offsetTop, row.offsetHeight])"
    before = await measure_all(rows, geometry)
    await _wait_connected(page)
    path = _entry_path(harness.root, f"{prefix}-120000-033.md")
    original = path.read_text(encoding="utf-8")
    for title in ("長い要約" * 80, "短い要約", "さらに長い要約" * 60, "さらに短い要約"):
        path.write_text(original.replace(heading, "# " + title), encoding="utf-8")
        harness.current_state.publish()
        await playwright.async_api.expect(entry.locator(".summary-cell")).to_contain_text(title[:30])
        assert await measure_all(rows, geometry) == before
    additional = _entry_path(harness.root, f"{prefix}-120000-034.md")
    additional.write_text(original.replace(heading, "# 新規行"), encoding="utf-8")
    harness.current_state.publish()
    await playwright.async_api.expect(rows.filter(has_text="新規行")).to_have_count(1)
    additional.unlink()
    harness.current_state.publish()
    await playwright.async_api.expect(rows.filter(has_text="新規行")).to_have_count(0)
    assert await measure_all(rows, geometry) == before


@pytest.mark.asyncio(loop_scope="session")
async def test_processing_state_remains_readable_with_long_repository_on_narrow_screen(
    browser_harness: _BrowserHarness, browser: playwright.async_api.Browser
) -> None:
    prefix = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d")
    name = f"{prefix}-120500-001.md"
    _entry_path(browser_harness.root, name).write_text(
        "---\ntype: awi\nstate: processing\nimportant: true\ntarget_repo: github.com/example/a-very-long-repository-name\n"
        "---\n\n# 現在の状態を確認する\n",
        encoding="utf-8",
    )
    context = await browser.new_context(
        viewport={"width": 320, "height": 844}, is_mobile=True, has_touch=True, color_scheme="dark"
    )
    try:
        page = await context.new_page()
        for width in (320, 390):
            async with _at_viewport(page, width, 844):
                await page.goto(browser_harness.base_url + "/")
                row = page.locator("#entry-list .entry-row").filter(has_text=name)
                badge = row.locator(".state-badge")
                await playwright.async_api.expect(badge).to_have_text("processing")
                assert await page.evaluate("matchMedia('(any-pointer: coarse)').matches")
                limits = await measure(
                    row,
                    """row => {
                      const badge = row.querySelector('.state-badge');
                      const filename = row.querySelector('.filename-cell');
                      const copy = row.querySelector('.entry-copy').getBoundingClientRect();
                      return {
                        afterBadge: Math.min(copy.left, row.getBoundingClientRect().right)
                          - badge.getBoundingClientRect().right,
                        overflowBadge: badge.scrollWidth - badge.clientWidth,
                        overflowFilename: filename.scrollWidth - filename.clientWidth,
                      };
                    }""",
                )
                assert await page.evaluate("document.documentElement.scrollWidth === innerWidth")
                target = row.locator(".target-repo-cell")
                await playwright.async_api.expect(target).to_have_text("a-very-long-repository-name")
                await target.scroll_into_view_if_needed()
                await playwright.async_api.expect(target).to_be_in_viewport()
                assert await measure(target, "node => node.scrollWidth <= node.clientWidth")
                assert limits["afterBadge"] >= 0, limits
                assert limits["overflowBadge"] <= 0 and limits["overflowFilename"] <= 0, limits

                question = page.locator("#entry-list .entry-row").filter(
                    has=page.locator('.entry-select[data-key="question.md"]')
                )
                unanswered = question.locator(".unanswered-badge")
                await playwright.async_api.expect(unanswered).to_have_text("unanswered")
                assert await measure(
                    unanswered,
                    """badge => {
                      const box = badge.getBoundingClientRect();
                      const status = badge.parentElement.getBoundingClientRect();
                      const copy = badge.closest('.entry-row').querySelector('.entry-copy').getBoundingClientRect();
                      return badge.scrollWidth <= badge.clientWidth &&
                        box.right <= Math.min(status.right, copy.left);
                    }""",
                )
    finally:
        await context.close()


@pytest.mark.asyncio(loop_scope="session")
async def test_detail_header_icons_show_no_labels_on_a_phone_as_the_user_asked(
    browser_harness: _BrowserHarness, browser: playwright.async_api.Browser
) -> None:
    # ユーザーの指定（20261224-204314-269.md）。 pyfltr: allow-comment(判断の理由)
    context = await browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    try:
        page = await context.new_page()
        await page.goto(browser_harness.base_url + "/")
        await page.locator('.entry-select[data-key="awi.md"]').tap()
        assert await page.evaluate("matchMedia('(hover: none)').matches")
        actions = page.locator("#detail-scroll-actions")
        for name in ("ファイル名をコピー", "先頭へ", "末尾へ"):
            button = actions.get_by_role("button", name=name, exact=True)
            await playwright.async_api.expect(button).to_be_visible()
            assert await measure(button, "node => getComputedStyle(node, '::after').content") == "none"
            assert await measure(button, "node => node.getBoundingClientRect().width") <= 48
    finally:
        await context.close()


@pytest.mark.asyncio(loop_scope="session")
async def test_active_awi_detail_highlights_edit_without_highlighting_adoption(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    await page.locator('.entry-select[data-key="awi.md"]').click()
    dialog = page.locator("#detail-dialog")
    expected = playwright.async_api.expect
    adopt = dialog.get_by_role("button", name="採用", exact=True)
    edit = dialog.get_by_role("button", name="編集", exact=True)
    await expected(adopt).to_have_class("button-secondary")
    await expected(edit).to_have_class("button-primary")
    await edit.click()
    await expected(dialog.get_by_role("button", name="保存", exact=True)).to_have_class("button-primary")


_FOOTER_ORDER_SCRIPT = """footer => {
  const buttons = [...footer.querySelectorAll('button')].filter(button => button.checkVisibility());
  const boxes = buttons.map(button => button.getBoundingClientRect());
  const end = Math.max(...boxes.map(box => box.right));
  const last = Math.max(...boxes.map(box => box.top));
  return {
    names: buttons.map(button => button.textContent.trim()),
    atEnd: buttons.filter((button, index) => boxes[index].right === end && boxes[index].top === last)
      .map(button => button.className),
    rows: new Set(boxes.map(box => box.top)).size,
  };
}"""


@pytest.mark.cpu_limit(2.0, reason="WIの詳細を状態ごとに2つの幅で開いて、操作の並びを測る")
@pytest.mark.asyncio(loop_scope="session")
async def test_the_main_action_of_the_detail_is_at_the_end(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    detail = page.locator("#detail-dialog")
    footer = detail.locator("#detail-footer")
    head = "target_repo: example/repo\nsource: agent\n---\n\n# 並びの確認\n"
    for name, kind in (("held.md", "type: awi\nstate: hold"), ("closed-uwi.md", "type: uwi\nstate: adopted")):
        _entry_path(browser_harness.root, name).write_text(f"---\n{kind}\n{head}", encoding="utf-8")
    for width in (1280, 320):
        async with _at_viewport(page, width, 800):
            for filename, names in (
                ("awi.md", ["ユーザーコメント", "採用", "編集"]),
                ("held.md", ["ユーザーコメント", "採用", "編集"]),
                ("unknown.md", ["採用", "編集"]),
                ("adopted.md", ["編集"]),
                ("closed-uwi.md", ["編集"]),
            ):
                await page.goto(f"{browser_harness.base_url}/?filename={filename}")
                await playwright.async_api.expect(detail.locator("#edit-button")).to_be_visible()
                order = await measure(footer, _FOOTER_ORDER_SCRIPT)
                assert order == {"names": names, "atEnd": ["button-primary"], "rows": 1}, (filename, width)
            await page.goto(f"{browser_harness.base_url}/?filename=awi.md")
            for opener, names in (("編集", ["キャンセル", "保存"]), ("採用", ["キャンセル", "採用を確定"])):
                await footer.get_by_role("button", name=opener, exact=True).click()
                await playwright.async_api.expect(footer.get_by_role("button", name=names[-1])).to_be_visible()
                order = await measure(footer, _FOOTER_ORDER_SCRIPT)
                assert order == {"names": names, "atEnd": ["button-primary"], "rows": 1}, (opener, width)
                await footer.get_by_role("button", name="キャンセル").click()


@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_filename_is_a_readable_title_in_both_dialogs(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    filename = "旧形式で保存された長いファイル名-0123456789-0123456789-0123456789.md"
    _entry_path(screen_harness.root.parent, filename).write_text(
        "---\ntype: awi\nstate: inbox\n---\n\n題名の大きさと閉じる操作を確認する。\n",
        encoding="utf-8",
    )
    screen_harness.plan_path.write_text(f"# 参照の確認\n\n本文から `{filename}` を開く。\n", encoding="utf-8")
    expect = playwright.async_api.expect

    async def check_title(dialog: playwright.async_api.Locator) -> None:
        heading = dialog.get_by_role("heading", name=f"{filename} inbox", exact=True)
        title = heading.get_by_text(filename, exact=True)
        body = dialog.get_by_text("題名の大きさと閉じる操作を確認する。", exact=True)
        await expect(body).to_be_visible()
        assert await measure(title, "node => parseFloat(getComputedStyle(node).fontSize)") >= await measure(
            body, "node => parseFloat(getComputedStyle(node).fontSize)"
        )
        assert await measure(title, "node => parseInt(getComputedStyle(node).fontWeight)") == 400
        assert await measure(heading, "node => node.scrollWidth <= node.clientWidth")
        close = dialog.get_by_role("button", name="閉じる", exact=True)
        await expect(close).to_be_in_viewport(ratio=1)
        await expect(heading.get_by_text("inbox", exact=True)).to_be_visible()
        await close.click()
        await expect(dialog).to_be_hidden()

    for width in [360, 1440]:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/?filename=" + filename)
            await check_title(page.locator("#detail-dialog"))
            await page.goto(screen_harness.base_url + "/plans")
            await page.locator("#files .pane-item").filter(has_text=screen_harness.plan_path.name).click()
            await page.locator("#preview").get_by_role("link", name=filename, exact=True).click()
            await check_title(page.locator(".wi-reference-dialog"))


@pytest.mark.asyncio(loop_scope="session")
async def test_row_link_reads_out_the_shown_repository_name(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    _entry_path(browser_harness.root, "20251201-235500-009.md").write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example.test/team/solo\n---\n\n# 略称だけの行\n", encoding="utf-8"
    )
    await page.set_viewport_size({"width": 1280, "height": 840})
    await page.goto(browser_harness.base_url + "/")
    row = page.locator(".entry-row").filter(has=page.get_by_text("20251201-235500-009.md", exact=True))
    cell = row.locator(".target-repo-cell")
    await playwright.async_api.expect(cell).to_have_text("solo")
    label = await row.locator(".entry-select").get_attribute("aria-label") or ""
    assert "solo" in label.split("、"), label
    assert "example.test" not in label, label
    assert await cell.get_attribute("aria-label") == "target_repo: solo"


_WIDE_TABLE = """\
| 節（確かめたcommit） | ファイルの週コスト | 削れる見込みの理由 | 使えそうな題材 | 過去の結果 |
| --- | ---: | --- | --- | --- |
| `agent-toolkit/skills/work-contract/SKILL.md`の「復元」 | 19.0ドル | 起動し直しの定めと重なる | 小さな実装の委譲 | 未試行 |
"""
_FITTING_TABLE = """\
| dotfilesのMarkdownでの回数 | 9月1日 | 12月1日 | 12月24日 |
| --- | --- | --- | --- |
| 正本 | 259 | 6 | 1 |
"""


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("place", ["wi", "wi-thread", "review"])
async def test_tables_on_a_phone_keep_words_together_and_scroll_only_themselves(
    screen_harness: _ScreenHarness, place: str
) -> None:
    text = f"{_FITTING_TABLE}\n段落\n\n{SHORT_COLUMN_TABLES}\n段落\n\n{_WIDE_TABLE}"
    page = screen_harness.page
    if place == "review":
        screen_harness.plan_path.write_text(f"# 記録\n\n{text}", encoding="utf-8")
        address, body = "/plans?host=browser-test&path=plan.md", page.locator("#preview")
    else:
        kind, name, document = "awi", "awi.md", f"# 表\n\n{text}"
        if place == "wi-thread":
            choices = [{"label": label, "description": "説明"} for label in ("可", "不可")]
            post = {"question": "可否", "choices": choices, "body": text}
            question, _extra, _type = uwi_thread.question_input_from_json(json.dumps(post, ensure_ascii=False))
            kind, name, document = "uwi", "question.md", uwi_thread.new_question_thread(question).render()
        path = _entry_path(screen_harness.root.parent, name)
        path.write_text(
            f"---\ntype: {kind}\nstate: inbox\ntarget_repo: example/repo\nsource: agent\n---\n\n{document}", encoding="utf-8"
        )
        address, body = f"/?filename={path.name}", page.locator("#detail-content")
    await page.set_viewport_size({"width": 390, "height": 844})
    await page.goto(screen_harness.base_url + address)
    fitting, wide = body.locator(".table-scroll").first, body.locator(".table-scroll").last
    await playwright.async_api.expect(wide).to_be_visible()
    await playwright.async_api.expect(body.locator(".uwi-thread")).to_have_count(1 if place == "wi-thread" else 0)
    for width in (390, 320):
        async with _at_viewport(page, width, 844):
            assert min(await measure_all(wide.locator("th"), "cells => cells.map(cell => cell.clientWidth)")) >= 80
            assert await measure(wide, "element => element.scrollWidth > element.clientWidth")
            assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert await measure(body, "element => element.scrollWidth <= element.clientWidth")
            await wide.evaluate(
                "element => { element.scrollIntoView({block: 'start'}); element.scrollLeft = element.scrollWidth; }"
            )
            await playwright.async_api.expect(wide.get_by_role("columnheader").last).to_be_in_viewport(ratio=1)
            if width == 390:
                assert await measure(fitting, "element => element.scrollWidth <= element.clientWidth")
    async with _at_viewport(page, 1280, 800):
        assert await measure(wide, "element => element.scrollWidth <= element.clientWidth")
        assert await short_cell_lines(body) == [(word, 1) for word in SHORT_CELLS]
        scrolls = await measure_all(
            body.locator(".table-scroll"), "all => all.filter(e => e.scrollWidth > e.clientWidth).length"
        )
        assert scrolls == 0
    async with _at_viewport(page, 853, 800):
        assert {word for word, lines in await short_cell_lines(body) if lines > 1} <= {"dd9e975b"}
        assert await measure(body, "element => element.scrollWidth <= element.clientWidth")


@pytest.mark.asyncio(loop_scope="session")
async def test_tab_keeps_work_item_controls_in_view(browser_harness: _BrowserHarness) -> None:
    prefix = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d")
    ref = f"{prefix}-113139-025.md"
    titles = (f"{ref}の続き", f"対象は{ref}です", f"一覧の表示を直した{ref}の続きを行い、残りの部品も同じ形にそろえる")
    repositories = ("ak110/dotfiles", "example/warehouse-inventory-synchronizer", "ak110/dotfiles")
    for i, (title, repository) in enumerate(zip(titles, repositories, strict=True)):
        _entry_path(browser_harness.root, f"{prefix}-21545{i}-201.md").write_text(
            f"---\ntype: awi\nstate: inbox\ntarget_repo: github.com/{repository}\n---\n\n# {title}\n", encoding="utf-8"
        )
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    await page.locator(".entry-select").first.wait_for()
    await _wait_connected(page)
    table = page.locator(".wi-table-scroll")
    controls = table.locator(".entry-row :is(a[href], button, input, select, textarea, summary, [tabindex='0']):visible")
    await playwright.async_api.expect(table.locator(".summary-cell a")).to_have_count(len(titles))
    count = await controls.count()
    assert count >= 3 * len(titles)
    for width in (609, 768, 769, 960, 1280, 320):
        async with _at_viewport(page, width, 800):
            linked = table.locator(".summary-cell:has(a)")
            heights = await measure_all(linked, "cells => cells.map(cell => cell.getBoundingClientRect().height)")
            assert await measure_all(linked, "cells => cells.every(cell => getComputedStyle(cell).overflowX === 'hidden')")
            assert await measure(table, "table => table.scrollWidth <= table.clientWidth"), width
            await table.focus()
            for key, indices in (("Tab", range(count)), ("Shift+Tab", range(count - 2, -1, -1))):
                for index in indices:
                    await page.keyboard.press(key)
                    measured = await measure(
                        controls.nth(index),
                        """element => {
                        if (document.activeElement !== element) return null;
                        const box = element.getBoundingClientRect();
                        const screen = element.closest(".wi-screen-scroll").getBoundingClientRect();
                        const style = getComputedStyle(element);
                        const reach = parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset);
                        let cut = Math.max(screen.top - box.top, box.bottom - screen.bottom);
                        const summary = element.closest(".summary-cell");
                        if (summary && innerWidth === 1280 && style.position === "absolute"
                            && summary.textContent.startsWith(element.textContent)) return null;
                        const start = style.position === "absolute" ? element.offsetParent : element.parentElement;
                        for (const part of element.getClientRects()) {
                            if (!part.width || !part.height) continue;
                            const hit = document.elementFromPoint(part.x + part.width / 2, part.y + part.height / 2);
                            if (!element.contains(hit)) return null;
                        }
                        for (let p = start; p; p = p.parentElement) {
                            if (getComputedStyle(p).overflowX === "visible") continue;
                            const view = p.getBoundingClientRect();
                            const margin = parseFloat(getComputedStyle(p).overflowClipMargin) || 0;
                            cut = Math.max(cut, view.left - box.left - margin, box.right - view.right - margin);
                        }
                        const linkedHeights = summary
                            ? [...element.closest(".wi-table-scroll").querySelectorAll(".summary-cell:has(a)")]
                                .map(cell => cell.getBoundingClientRect().height)
                            : null;
                        return {cut: cut + reach, linkedHeights};
                    }""",
                    )
                    assert measured is not None and measured["cut"] <= 0.6, (width, key, index, measured)
                    if measured["linkedHeights"] is not None:
                        assert measured["linkedHeights"] == heights


@pytest.mark.asyncio(loop_scope="session")
async def test_many_labels_do_not_push_columns_out_of_view(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, f"{datetime.datetime.now(datetime.UTC):%Y%m%d}-215450-201.md")
    (first := _entry_path(browser_harness.root, "20260101-000000-001.md")).write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/warehouse-inventory-synchronizer\n---\n\n# 先行の項目\n",
        encoding="utf-8",
    )
    for extra, labels in (
        ("state: processing\n", ["processing", "取り込み待ち"]),
        ("state: processing\npriority: high\n", ["processing", "取り込み待ち", "high"]),
        (f"state: inbox\npriority: low\ndepends_on:\n- {first.name}\n", ["inbox", "取り込み待ち", "一括着手可", "low"]),
        (
            "state: processing\npriority: low\ntarget_branch: release-candidate-branch\n",
            ["processing", "取り込み待ち", "release-candidate-branch", "low"],
        ),
    ):
        path.write_text(
            f"---\ntype: awi\nmerge_branch: handoff/lane\n{extra}"
            "target_repo: github.com/example/warehouse-inventory-synchronizer\n---\n\n# 取り込み待ちの長い題名の項目\n",
            encoding="utf-8",
        )
        await page.goto(browser_harness.base_url + "/")
        row = page.locator(".entry-row").filter(has=page.get_by_text(path.name, exact=True))
        await playwright.async_api.expect(row.locator(".status-chip")).to_have_text(labels)
        for width in (769, 800, 850, 961, 1280):
            async with _at_viewport(page, width, 800):
                hidden = await measure(page.locator(".wi-table-scroll"), "table => table.scrollWidth - table.clientWidth")
                assert hidden <= 0, (extra, width, hidden)
                if width == 1280 and "target_branch" not in extra:
                    tops = await measure_all(
                        row.locator(".status-chip"), "chips => chips.map(chip => chip.getBoundingClientRect().top)"
                    )
                    assert len(set(tops)) == 1, (labels, tops)

    path.unlink()
    _entry_path(browser_harness.root, "question.md").unlink()
    await page.goto(browser_harness.base_url + "/")
    await playwright.async_api.expect(page.locator(".entry-row").first).to_be_visible()
    await playwright.async_api.expect(page.locator(".merge-pending-badge, .unanswered-badge")).to_have_count(0)
    # labelsの列を狭く保つのはユーザーの指定。 pyfltr: allow-comment(判断の理由)
    widths = await measure_all(
        page.locator(".entry-row .status-cell"),
        """cells => cells.map(cell => [cell.offsetWidth,
          cell.lastElementChild.getBoundingClientRect().right - cell.getBoundingClientRect().left])""",
    )
    assert max(cell for cell, _ in widths) <= max(content for _, content in widths) + 1, widths


@pytest.mark.asyncio(loop_scope="session")
async def test_entry_focus_preserves_reading_and_click_positions(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    prefix = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d")
    names = [f"{prefix}-2154{i:02}-201.md" for i in range(24)]
    for name in names:
        title = f"一覧の表示を直した{names[0]}の続きを行い、残りの部品も同じ形にそろえる" if name == names[-1] else "対象"
        _entry_path(browser_harness.root, name).write_text(
            f"---\ntype: awi\nstate: inbox\ntarget_repo: github.com/ak110/dotfiles\n---\n\n# {title}\n", encoding="utf-8"
        )
    screen = page.locator(".wi-screen-scroll")
    table = page.locator(".wi-table-scroll")
    for width in (800, 1280):
        async with _at_viewport(page, width, 800):
            await page.goto(browser_harness.base_url + "/")
            rows = page.locator(".entry-row")
            row = rows.filter(has=page.locator(".summary-cell a"))
            await row.wait_for()
            await _wait_connected(page)
            await row.locator(".entry-select").focus()
            await screen.evaluate("e => { e.scrollTop = e.scrollHeight; }")
            await table.evaluate("e => { e.scrollLeft = e.scrollWidth; }")
            before = await measure(screen, "e => e.scrollTop"), await measure(table, "e => e.scrollLeft")
            path = _entry_path(browser_harness.root, names[-1])
            path.write_text(path.read_text(encoding="utf-8").replace("そろえる", f"そろえる{width}"), encoding="utf-8")
            await page.evaluate("async () => (await import('/static/wi_list.js')).loadEntries({showLoading: false})")
            await playwright.async_api.expect(row.locator(".summary-cell")).to_contain_text(str(width))
            await playwright.async_api.expect(row.locator(".entry-select")).to_be_focused()
            assert before == (await measure(screen, "e => e.scrollTop"), await measure(table, "e => e.scrollLeft"))
            await row.locator(".entry-select").focus()
            await page.keyboard.press("Tab")
            await playwright.async_api.expect(row.locator(".summary-cell a")).to_be_focused()
            target = rows.filter(has=page.locator(f'.entry-select[data-key="{names[-3]}"]'))
            await target.locator(".entry-kind").scroll_into_view_if_needed()
            box = await measured_box(target.locator(".entry-kind"))
            assert box
            await page.mouse.click(box["x"] + 5, box["y"] + box["height"] / 2)
            await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(names[-3])
