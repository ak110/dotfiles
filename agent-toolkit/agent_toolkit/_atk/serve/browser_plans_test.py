"""`atk serve`の計画ファイル画面の実ブラウザー統合テスト（一覧・本文・複写・失敗の表示）。"""

import asyncio
import datetime
import functools
import json
import os
import urllib.parse
from pathlib import Path

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._testing import plan_fixture
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
    _valid_diagram_markdown,
    _write_entries,
)
from agent_toolkit._testing.serve_browser_mermaid_support import route_mermaid

# pytestがテストの引数名で参照するfixtureを、このモジュールへ登録する。
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserOperations,
    _CountedRoute,
    _hold_event_subscription,
    _hold_route,
    _isolate_screen_server,
    _observe_screen_requests,
    _pause_clock,
    _serve,
    _shift_click_default_prevented,
    _step_read_retry,
    _wait_read_retry,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path
from agent_toolkit._testing.serve_layout_guard import UNLAYERED_RULES_SCRIPT

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("width", [320, 1280])
@pytest.mark.parametrize("failure", [False, True])
async def test_plan_copy_feedback_preserves_toolbar_positions(
    screen_harness: _ScreenHarness, width: int, failure: bool
) -> None:
    """本文・パスのコピー成功と失敗の表示で、ボタン幅と隣接操作の位置が変わらない。"""
    page = screen_harness.page
    await page.route("https://cdn.jsdelivr.net/**", lambda route: route.abort())
    await page.set_viewport_size({"width": width, "height": 800})
    await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
    await page.locator("#preview h1").wait_for(state="visible")
    if failure:
        await page.evaluate(
            "() => { navigator.clipboard.writeText = async () => { throw new Error('clipboard unavailable'); }; }"
        )
    buttons = page.locator("#screen-plans .browse-detail").get_by_role("button")
    used_buttons = await buttons.evaluate_all("elements => elements.map(element => element.getBoundingClientRect().toJSON())")
    for selector, label in (("#copy-btn", "本文"), ("#copy-path-btn", "パス")):
        button = page.locator(selector)
        await button.click()
        if failure:
            await playwright.async_api.expect(page.locator("#plan-copy-alert")).to_contain_text(
                f"{label}をコピーできません。ブラウザーのクリップボード権限"
            )
        else:
            await playwright.async_api.expect(page.locator("#plan-copy-status")).to_have_text(f"{label}をコピーしました。")
        after = await buttons.evaluate_all("elements => elements.map(element => element.getBoundingClientRect().toJSON())")
        assert [rect for rect, before in zip(after, used_buttons, strict=True) if before["width"]] == [
            rect for rect in used_buttons if rect["width"]
        ]
        assert await button.evaluate("element => element.scrollWidth <= element.clientWidth")
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(("width", "height"), [(1280, 800), (320, 640)])
async def test_copy_failure_is_visible_after_reading_on(screen_harness: _ScreenHarness, width: int, height: int) -> None:
    page = screen_harness.page
    screen_harness.plan_path.write_text("# 初回\n\n" + "段落\n\n" * 200, encoding="utf-8")
    await page.set_viewport_size({"width": width, "height": height})
    await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
    await page.locator("#preview p").last.scroll_into_view_if_needed()
    await page.evaluate("() => { navigator.clipboard.writeText = async () => { throw new Error('拒否'); }; }")
    await page.locator("#copy-btn").click()
    await playwright.async_api.expect(page.locator("#plan-copy-alert")).to_be_in_viewport(ratio=1)


@pytest.mark.asyncio(loop_scope="session")
async def test_plan_filename_link_supports_get_and_shift_click(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    page = harness.page
    await page.goto(harness.base_url + "/plans")
    link = page.locator("#files .file").first
    await link.wait_for(state="visible")
    href = await link.get_attribute("href")
    assert href is not None
    parsed = urllib.parse.urlsplit(href)
    query = urllib.parse.parse_qs(parsed.query)
    assert parsed.path == "/wi-processing-lists"
    assert query["host"] == ["browser-test"]
    assert query["path"] == ["plan.md"]

    assert not await _shift_click_default_prevented(link)


@pytest.mark.asyncio(loop_scope="session")
async def test_plan_list_shows_the_distinguishing_end_of_long_filenames(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    prefix = "serve-implementation-plan-with-a-common-prefix-"
    for end in ("settings.md", "sessions.md"):
        (harness.root / (prefix + end)).write_text("# 計画\n", encoding="utf-8")
    page = harness.page
    await page.set_viewport_size({"width": 390, "height": 844})
    await page.goto(harness.base_url + "/plans")
    for end in ("settings.md", "sessions.md"):
        link = page.get_by_role("link", name=prefix + end, exact=False)
        name = link.locator(".name")
        await playwright.async_api.expect(name).to_have_text(prefix + end)
        assert await name.evaluate(
            """name => {
                const [leading, trailing] = name.children;
                return leading.scrollWidth > leading.clientWidth
                    && trailing.getBoundingClientRect().right <= name.getBoundingClientRect().right;
            }"""
        )


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("delay_auto_opened_body", [False, True])
async def test_selecting_deleted_plan_refreshes_list(screen_harness: _ScreenHarness, delay_auto_opened_body: bool) -> None:
    """一覧表示後に削除された計画ファイルを選ぶと、再試行を求めず移動または削除済みを示して一覧を更新する。

    広い画面は一覧の表示後に先頭の計画を自動で開き、本文を取得する。
    この取得が削除より後にサーバーへ届くと404から一覧が取り直され、選ぶ項目がDOMから外れる。
    負荷の高いCIで起きるこの到着順を、本文の応答の遅延で再現しても成功することを確かめる。
    """
    harness = screen_harness
    page = harness.page

    await page.route("**/api/plans/events", lambda route: route.abort())
    body_delivered = asyncio.Event()
    release_body = asyncio.Event()
    if delay_auto_opened_body:

        async def delay_body(route: playwright.async_api.Route) -> None:
            await release_body.wait()
            response = await route.fetch()
            await route.fulfill(response=response)
            body_delivered.set()

        await page.route("**/api/plans/file?*", delay_body, times=1)
    await page.goto(harness.base_url + "/plans")
    item = page.locator("#files .file", has_text="plan.md")
    await item.wait_for(state="visible")
    release_body.set()
    # 自動で開いた先頭の計画の本文表示を待ち、本文の取得と削除を競合させない。
    await page.locator("#preview h1", has_text="初回").wait_for(state="visible")

    harness.plan_path.unlink()
    if delay_auto_opened_body:
        await body_delivered.wait()
    await item.click()

    preview = page.locator("#preview")
    await playwright.async_api.expect(preview.get_by_role("status")).to_contain_text("選択した処理対象WI一覧は見つかりません。")
    await playwright.async_api.expect(preview.get_by_role("status")).to_contain_text("処理対象WI一覧 / browser-test /")
    await playwright.async_api.expect(preview.get_by_role("status")).to_contain_text("plan.md")
    await playwright.async_api.expect(preview.get_by_role("button", name="再読み込み")).to_have_count(0)
    await playwright.async_api.expect(page.locator("#files .file")).to_have_count(0)
    await playwright.async_api.expect(page.locator("#copy-btn")).to_be_disabled()


@pytest.mark.asyncio(loop_scope="session")
async def test_deleted_plan_status_remains_visible_while_choosing_next_on_mobile(
    screen_harness: _ScreenHarness, tmp_path: Path
) -> None:
    harness = screen_harness
    page = harness.page
    next_plan = harness.root / "next-plan.md"
    next_plan.write_text("# 次の計画\n", encoding="utf-8")
    await page.set_viewport_size({"width": 320, "height": 720})
    await page.route("**/api/plans/events", lambda route: route.abort())
    await page.goto(harness.base_url + "/plans")
    first = page.locator('#files .file[href*="path=plan.md"]')
    await first.wait_for(state="visible")

    harness.plan_path.unlink()
    await first.click()
    message = "選択した処理対象WI一覧は見つかりません。"
    await playwright.async_api.expect(page.locator("#plans-sidebar")).to_be_visible()
    await playwright.async_api.expect(page.locator("#plans-app main")).to_be_hidden()

    sidebar_status = page.locator("#plans-selection-status")
    await playwright.async_api.expect(sidebar_status).to_contain_text(message)
    await playwright.async_api.expect(sidebar_status).to_contain_text("browser-test")
    await playwright.async_api.expect(sidebar_status).to_contain_text("plan.md")
    await playwright.async_api.expect(sidebar_status).to_be_visible()
    await page.wait_for_function("""() => {
      const bounds = document.getElementById('plans-selection-status').getBoundingClientRect();
      return bounds.x >= 0 && bounds.right <= innerWidth;
    }""")
    bounds = await sidebar_status.bounding_box()
    assert bounds is not None and bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= 320
    assert bounds["y"] >= 0 and bounds["y"] + bounds["height"] <= 720
    await page.screenshot(path=str(tmp_path / "missing-selection-320-after.png"))

    await page.locator("#files .file", has_text="next-plan.md").click()
    await playwright.async_api.expect(page.locator("#preview h1")).to_have_text("次の計画")
    await playwright.async_api.expect(sidebar_status).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("pending", ["list", "detail"])
async def test_mobile_plan_keeps_list_visible_after_return_during_fetch(screen_harness: _ScreenHarness, pending: str) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": 320, "height": 720})
    started = asyncio.Event()
    release = asyncio.Event()
    route_handler = functools.partial(_hold_route, started=started, release=release)
    pattern = "**/api/plans/files" if pending == "list" else "**/api/plans/file?*"
    await page.route(pattern, route_handler)
    try:
        await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md", wait_until="domcontentloaded")
        await started.wait()
        expect = playwright.async_api.expect
        sidebar = page.locator("#plans-sidebar")
        preview = page.locator("#preview")
        await expect(sidebar).to_be_hidden()
        await page.locator("#plans-menu-btn").click()
        await expect(sidebar).to_be_visible()
        await expect(page.locator("#plans-app main")).to_be_hidden()
        if pending == "list":
            await expect(page.locator("#plans-list-loading")).to_be_visible()
            await expect(page.locator("#plans-filter")).to_be_focused()
        release.set()
        await expect(preview.locator("h1")).to_have_text("初回")
        item = sidebar.locator(".file").first
        await expect(item).to_be_visible()
        await expect(page.locator("#plans-app main")).to_be_hidden()
        await item.click()
        await expect(sidebar).to_be_hidden()
        await expect(page.locator("#plan-title")).to_be_focused()
        await expect(preview.locator("h1")).to_be_visible()
    finally:
        release.set()
        await page.unroute(pattern, route_handler)

    await page.reload()
    await page.locator("#files .file").first.wait_for(state="attached")
    await playwright.async_api.expect(page.locator("#plans-sidebar")).to_be_hidden()
    await playwright.async_api.expect(page.locator("#preview h1")).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_mobile_plan_copy_buttons_stay_on_one_line(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.route("https://cdn.jsdelivr.net/**", lambda route: route.abort())
    await page.set_viewport_size({"width": 390, "height": 844})
    await page.goto(screen_harness.base_url + "/plans")
    await page.locator("#files .file").first.wait_for(state="visible")
    await page.locator("#files .file").first.click()
    await page.locator("#preview h1").wait_for(state="visible")

    body = page.get_by_role("button", name="本文をコピー", exact=True)
    path = page.get_by_role("button", name="ファイルのパスをコピー", exact=True)
    for button in (body, path):
        await playwright.async_api.expect(button.locator("svg")).to_be_visible()
    assert await body.evaluate("button => button.offsetTop") == await path.evaluate("button => button.offsetTop")


@pytest.mark.asyncio(loop_scope="session")
async def test_same_mtime_rewrites_refresh_plan_preview(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    await route_mermaid(harness.page)
    harness.plan_path.write_text(_valid_diagram_markdown("初回"), encoding="utf-8")
    await harness.page.goto(harness.base_url + "/plans")
    await harness.page.locator("#preview h1", has_text="初回").wait_for()
    await harness.page.locator("#preview .diagram-mermaid svg").wait_for(state="visible")
    fixed_stat = harness.plan_path.stat()

    async def rewrite_keeping_mtime(markdown: str) -> None:

        harness.plan_path.write_text(markdown, encoding="utf-8")
        os.utime(harness.plan_path, ns=(fixed_stat.st_atime_ns, fixed_stat.st_mtime_ns))
        assert harness.plan_path.stat().st_mtime_ns == fixed_stat.st_mtime_ns
        await serve_plans.schedule_broadcast(harness.plans_state)

    await rewrite_keeping_mtime(_valid_diagram_markdown("更新1"))
    await harness.page.locator("#preview h1", has_text="更新1").wait_for()
    first_image = harness.page.locator("#preview .diagram-svg img")
    await first_image.wait_for(state="visible")
    first_blob_url = await first_image.get_attribute("src")
    assert first_blob_url is not None

    await rewrite_keeping_mtime(_valid_diagram_markdown("更新2"))
    await harness.page.locator("#preview h1", has_text="更新2").wait_for()
    assert await harness.page.locator("#preview h1").all_inner_texts() == ["更新2"]
    await playwright.async_api.expect(harness.page.locator("#preview .diagram-mermaid svg")).to_contain_text("更新2")
    # 配信するCSS・コードの色付け・Mermaidが図に埋め込む規則のどれも、層の外に残らない。 pyfltr: allow-comment
    assert await harness.page.locator("#preview .diagram-mermaid svg style").count() > 0
    assert await harness.page.evaluate(UNLAYERED_RULES_SCRIPT) == []
    current_image = harness.page.locator("#preview .diagram-svg img")
    await current_image.wait_for(state="visible")
    assert await current_image.evaluate("(image) => image.complete && image.naturalWidth > 0")
    assert "更新2" in (await harness.page.locator("#preview .diagram-svg .diagram-source pre").text_content() or "")
    current_blob_url = await current_image.get_attribute("src")
    assert current_blob_url is not None
    assert current_blob_url != first_blob_url
    assert not await harness.page.evaluate("(url) => fetch(url).then(() => true, () => false)", first_blob_url)
    assert await harness.page.evaluate("(url) => fetch(url).then(() => true, () => false)", current_blob_url)


class TestPlanOperationTimings:
    @pytest.fixture(autouse=True)
    def without_session_record_watch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def skip(_context: serve_sessions.SessionsContext) -> None:
            pass

        monkeypatch.setattr(serve_sessions, "start_local_watch_async", skip)

    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.timeout(45)
    async def test_plan_operations_record_open_and_notified_reload(self, screen_harness: _ScreenHarness) -> None:
        """選択から図の描画まで、変更通知から一覧とプレビューの再描画までを、それぞれ1件の操作として取得と対応付けて記録する。

        取得単位の記録は本文の受信直後で終わり、図の非同期描画や通知後の再取得全体の所要を追跡できない。
        """
        harness = screen_harness
        page = harness.page
        await route_mermaid(harness.page)
        harness.plan_path.write_text(_valid_diagram_markdown("初回"), encoding="utf-8")
        sent: list[dict] = []
        timings_changed = asyncio.Event()
        body_responses: list[playwright.async_api.Response] = []

        def record_timings(request: playwright.async_api.Request) -> None:
            if request.method == "POST" and request.url.endswith("/api/timings"):
                sent.extend(json.loads(request.post_data or "{}").get("records", []))
                timings_changed.set()

        def record_body_response(response: playwright.async_api.Response) -> None:
            url = urllib.parse.urlsplit(response.url)
            query = urllib.parse.parse_qs(url.query)
            if (
                response.ok
                and url.path == "/api/plans/file"
                and query.get("host") == ["browser-test"]
                and query.get("path") == [harness.plan_path.name]
            ):
                body_responses.append(response)

        async def wait_for_operation(operation: str, trigger: str, routes: set[str], request_ids: set[str]) -> None:
            async with asyncio.timeout(30):
                while True:
                    timings_changed.clear()
                    for record in sent:
                        if (
                            record.get("screen") != "plans"
                            or record.get("kind") != "operation"
                            or record.get("operation") != operation
                            or record.get("trigger") != trigger
                            or record.get("outcome") != "ok"
                        ):
                            continue
                        linked = [
                            item
                            for item in sent
                            if item.get("screen") == "plans"
                            and item.get("operation_id") == record["operation_id"]
                            and "route" in item
                        ]
                        if {item["route"] for item in linked} == routes and (
                            not request_ids or any(item.get("request_id") in request_ids for item in linked)
                        ):
                            assert record["total_ms"] >= 0
                            return
                    await timings_changed.wait()

        async def body_request_ids(heading: str) -> set[str]:
            request_ids = set()
            for response in list(body_responses):
                if f">{heading}</h1>" in await response.text():
                    request_id = await response.request.header_value("X-Atk-Request-Id")
                    assert request_id
                    request_ids.add(request_id)
            assert request_ids, heading
            return request_ids

        page.on("request", record_timings)
        page.on("response", record_body_response)
        await page.set_viewport_size({"width": 320, "height": 900})
        await page.goto(harness.base_url + "/plans")

        # 未選択時の一覧更新を先に記録し、同名の操作があっても本文更新を取り違えないことを確かめる。 pyfltr: allow-comment
        await harness.notify_file_update(_valid_diagram_markdown("選択前"))
        await wait_for_operation("external-reload", "sse", {"/api/plans/files"}, set())
        await page.locator("#files .file", has_text=harness.plan_path.name).click()
        await page.locator("#preview .diagram-mermaid svg", has_text="選択前").wait_for(state="visible")
        opened_request_ids = await body_request_ids("選択前")

        await harness.notify_file_update(_valid_diagram_markdown("通知後"))
        await page.locator("#preview h1", has_text="通知後").wait_for()
        await page.locator("#preview .diagram-mermaid svg", has_text="通知後").wait_for(state="visible")
        await wait_for_operation(
            "external-reload", "sse", {"/api/plans/files", "/api/plans/file"}, await body_request_ids("通知後")
        )
        await wait_for_operation("open-file", "click", {"/api/plans/file"}, opened_request_ids)


@pytest.mark.timeout(20)
@pytest.mark.cpu_limit(1.5, reason="長い箇所と応答の表示と、幅ごとの列の収まりを確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_review_table_uses_available_width_and_markdown_keeps_width_limit(
    screen_harness: _ScreenHarness,
) -> None:
    harness = screen_harness
    review_row = '"1"\t"implementation-review"\t"a.py:1"\t"指摘"\t"要件"\t"対応済み"\t""\n'
    long_location = "src/" + "prefix_" * 16 + "left/shared/actions.py:55"
    rows = [review_row.replace("a.py:1", f"src/long-component/review/actions.py:{n}") for n in range(1, 24)]
    rows.append(review_row.replace("a.py:1", long_location))
    rows.append('"2"\t"exec-review"\t"b.py:3"\t"不要な指摘"\t"詳細"\t""\t"既存の検査が覆う"\n')
    (harness.root / "plan.exec-review.tsv").write_text("".join(rows), encoding="utf-8")
    await harness.page.set_viewport_size({"width": 1280, "height": 900})
    await harness.page.goto(harness.base_url + "/plans")

    normal_widths = await harness.page.locator("#preview").evaluate(
        """preview => {
            const main = preview.closest("main");
            const rect = preview.getBoundingClientRect();
            const mainRect = main.getBoundingClientRect();
            return {
                preview: rect.width,
                leftMargin: rect.left - mainRect.left,
            };
        }""",
    )
    assert normal_widths["preview"] <= 860
    assert normal_widths["leftMargin"] <= 1, "本文の区画の左端から始める"

    await harness.page.locator('a[data-plan-path="plan.exec-review.tsv"]').click()
    await harness.page.get_by_role("columnheader", name="箇所").wait_for(state="visible")
    review_widths = await harness.page.locator("#preview").evaluate(
        """preview => ({
            preview: preview.getBoundingClientRect().width,
            main: preview.closest("main").clientWidth,
        })""",
    )
    assert review_widths["preview"] == pytest.approx(review_widths["main"], abs=1)
    review = harness.page.get_by_role("table", name="レビュー指摘一覧")
    headers = review.get_by_role("columnheader")
    expect = playwright.async_api.expect
    await expect(headers).to_have_text(["箇所", "指摘内容", "対応"])
    # 箇所は折り畳まずに全文を表示し、短い列（ラウンド・系統・指摘レベル）は箇所の下へまとめる。 pyfltr: allow-comment
    await expect(review.locator("details")).to_have_count(0)
    await expect(review.get_by_text(long_location, exact=True)).to_be_visible()
    await expect(review.locator(".review-meta").first).to_have_text("ラウンド1 · implementation-review · 要件")
    reason = review.get_by_role("row").filter(has_text="不要な指摘")
    await expect(reason.locator(".review-no-response")).to_have_text("対応不要")
    await expect(reason).to_contain_text("既存の検査が覆う")
    for width in (1280, 1024, 768, 767, 320):
        await harness.page.set_viewport_size({"width": width, "height": 900})
        layout = await review.evaluate(
            """table => {
                const main = table.closest("main");
                const cells = [...table.querySelector("tbody tr").cells];
                const overflowing = [...table.querySelectorAll("td")].filter(cell => cell.scrollWidth > cell.clientWidth + 1);
                return {full: main.scrollWidth, visible: main.clientWidth, overflowing: overflowing.length,
                        columns: cells.map(cell => cell.getBoundingClientRect().width),
                        tops: new Set(cells.map(cell => cell.getBoundingClientRect().top)).size};
            }""",
        )
        assert layout["overflowing"] == 0, (width, layout)
        assert layout["full"] == layout["visible"], (width, layout)
        if width > 768:
            assert layout["tops"] == 1, (width, layout)
            # 長文の指摘内容と対応に、箇所より広い幅を割り当てる。 pyfltr: allow-comment
            assert min(layout["columns"][1:]) > layout["columns"][0], (width, layout)
        else:
            assert layout["tops"] == 3, (width, layout)
    await harness.page.set_viewport_size({"width": 1280, "height": 900})
    # 題と列見出しは本文と一緒に流れ、操作の行だけが残る。操作の行からキーボードで本文を送れる。 pyfltr: allow-comment
    main = harness.page.get_by_role("main")
    first = main.get_by_role("button", name="先頭へ")
    await first.focus()
    await harness.page.keyboard.press("End")
    await expect(reason).to_be_in_viewport()
    await expect(first).to_be_in_viewport(ratio=1)
    await expect(headers.nth(0)).not_to_be_in_viewport()
    await expect(main.get_by_role("heading", name="plan.exec-review.tsv")).not_to_be_in_viewport()
    await first.click()
    await expect(headers.nth(0)).to_be_in_viewport()
    await main.get_by_role("button", name="末尾へ").click()
    await expect(reason).to_be_in_viewport()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("failure", ["body", "clipboard", "svg"])
async def test_plan_failures_keep_selected_source_and_browser_owner(screen_harness: _ScreenHarness, failure: str) -> None:
    """選択した計画の取得の失敗とブラウザー側の処理の失敗を区別して表示し、表示中の本文を保つ。"""
    harness = screen_harness
    page = harness.page
    await page.route("https://cdn.jsdelivr.net/**", lambda route: route.abort())
    failing = _CountedRoute(lambda route: route.fulfill(status=503, body="同じ取得失敗"))
    if failure == "body":
        await page.route("**/api/plans/file?*", failing)
    elif failure == "clipboard":
        # コピーの失敗だけを確かめるため、共有の入力にある図を除き、外部CDNの読込を待たずに描画を終える。
        harness.plan_path.write_text("# 初回\n\nコピーの失敗の検証\n", encoding="utf-8")
        await page.add_init_script(
            "Object.defineProperty(navigator, 'clipboard', {value: {writeText: async () => {throw new Error('書込拒否')}}})"
        )
    else:
        harness.plan_path.write_text("# 図の失敗\n\n```svg\n<svg>broken\n```\n", encoding="utf-8")
    await page.goto(harness.base_url + "/plans")
    if failure == "clipboard":
        await page.locator("#preview h1").wait_for(state="visible")
        # 見出しは図の描画より先に現れる。初期描画の完了後にコピーして失敗表示を検証する。
        await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
        await page.locator("#copy-btn").click()
    if failure == "body":
        await _wait_read_retry(lambda: failing.count)
        notice = page.locator("#update-status")
        await playwright.async_api.expect(notice).to_contain_text("処理対象WI一覧の本文を取得できません。")
        await playwright.async_api.expect(notice.get_by_role("button")).to_have_count(1)
        return
    if failure == "svg":
        alert = page.locator("#preview .diagram-error")
        for part in ("plan.md", "browser-test", str(harness.root), "ブラウザー"):
            await playwright.async_api.expect(alert).to_contain_text(part)
    else:
        await playwright.async_api.expect(page.locator("#plan-copy-alert")).to_contain_text("クリップボード権限")
        await playwright.async_api.expect(page.locator("#preview h1")).to_have_text("初回")
        await playwright.async_api.expect(
            page.locator("#preview").get_by_text("コピーの失敗の検証", exact=True)
        ).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_late_subscription_resync_does_not_delay_body_failure(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    requested = asyncio.Event()
    attempts = 0

    async def fail_body(route: playwright.async_api.Route) -> None:
        nonlocal attempts
        attempts += 1
        requested.set()
        await route.fulfill(status=503, body="同じ取得失敗")

    started, release = asyncio.Event(), asyncio.Event()
    await page.route("**/api/plans/file?*", fail_body)
    await page.route("**/api/plans/events", functools.partial(_hold_route, started=started, release=release))
    await page.goto(screen_harness.base_url + "/plans")
    await requested.wait()
    release.set()
    await _wait_read_retry(lambda: attempts)
    notice = page.locator("#update-status")
    await playwright.async_api.expect(notice).to_contain_text("処理対象WI一覧の本文を取得できません。")


@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "計画ファイルの一覧と検索の取得に失敗した場合は、エラー表示にserveのホストと、失敗した操作ま"
        "たは検索条件を示す。実ブラウザーの観測とtrace回収が必要（CPU最大実測0.619秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("failure", ["list", "search"])
async def test_plan_collection_failures_show_operation(screen_harness: _ScreenHarness, failure: str) -> None:
    """計画ファイルの一覧と検索の取得に失敗した場合は、エラー表示にserveのホストと、失敗した操作または検索条件を示す。"""
    harness = screen_harness
    page = harness.page
    route = "**/api/plans/files" if failure == "list" else "**/api/plans/search?*"
    failing = _CountedRoute(lambda request: request.fulfill(status=503, body="取得失敗"))
    await page.route(route, failing)
    await page.goto(harness.base_url + "/plans")
    if failure == "search":
        await page.locator("#plans-filter").fill("本文条件")
    await _wait_read_retry(lambda: failing.count)
    alert = page.locator("#update-status")
    if failure == "list":
        await playwright.async_api.expect(alert).to_contain_text("処理対象WI一覧を取得できません。")
    else:
        await playwright.async_api.expect(alert).to_contain_text("処理対象WI一覧を検索できません。")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(0.9, reason="別タブの計画参照。準備・所有ワーカー込みの実測で最大0.845秒。")
async def test_plan_wi_links_open_here_and_support_middle_click(screen_harness: _ScreenHarness) -> None:
    root = screen_harness.root.parent
    filename = "20261011-203736-001.md"
    legacy = "旧式 WI.md"
    for name, body in ((filename, f"本文から `{legacy}` を参照。"), (legacy, "旧式の本文")):
        _entry_path(root, name).write_text(f"---\ntype: awi\nstate: inbox\n---\n\n{body}\n", encoding="utf-8")
    plan = plan_fixture.awi_plan(repo=root, related_wi=((filename, "確認する"),))
    (screen_harness.root / "01-0000_plan.md").write_text(
        plan + f"\n本文: `{legacy}`、20261011-203736-1001.md、AGENTS.md、[既存の {filename}](/plans)\n", encoding="utf-8"
    )
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/plans")
    await page.locator("#files .pane-item").filter(has_text="01-0000_plan.md").click()
    expect = playwright.async_api.expect
    preview = page.locator("#preview")
    related = preview.get_by_role("link", name=filename, exact=True)
    await expect(related).to_be_visible()
    await expect(preview.get_by_role("link", name=legacy, exact=True)).to_be_visible()
    await expect(preview.get_by_role("link", name="AGENTS.md")).to_have_count(0)
    await expect(preview.get_by_role("link", name="20261011-203736-1001.md")).to_be_visible()
    await related.click()
    first = page.locator(".wi-reference-dialog").first
    await expect(first.get_by_role("heading", name=f"{filename} inbox", exact=True)).to_be_visible()
    await expect(first.get_by_text(filename, exact=True)).to_be_visible()
    if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
        await page.screenshot(path=Path(directory) / "005-plan-dialog.png")
    await first.get_by_role("link", name=legacy).click()
    await expect(page.locator(".wi-reference-dialog").last).to_contain_text("旧式の本文")
    await page.keyboard.press("Escape")
    await page.keyboard.press("Escape")
    await expect(related).to_be_focused()
    async with page.context.expect_page() as opened:
        await related.click(button="middle")
    tab = await opened.value
    try:
        await expect(tab.locator("#detail-filename")).to_have_text(filename)
    finally:
        await tab.close()
    await related.click()
    await first.get_by_role("button", name="このWIを開く").click()
    await expect(page.locator("#detail-filename")).to_have_text(filename)


@pytest.mark.parametrize("width", [390, 1280])
@pytest.mark.parametrize("path", ["/plans", "/wi-processing-lists"])
@pytest.mark.asyncio(loop_scope="session")
async def test_wi_list_plan_opens_related_wi(screen_harness: _ScreenHarness, width: int, path: str) -> None:
    notes = screen_harness.root.parent
    filename = "20261011-203736-001.md"
    heading = "関連WIを開いたときに読む本文"
    _entry_path(notes, filename).write_text(f"---\ntype: awi\nstate: inbox\n---\n\n# {heading}\n", encoding="utf-8")
    screen_harness.plan_path.write_text(plan_fixture.wi_list_plan(repo=notes, related_wi=((filename, ""),)), encoding="utf-8")
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 844})
    await page.goto(screen_harness.base_url + path + "?host=browser-test&path=plan.md")
    preview = page.locator("#preview")
    link = preview.get_by_role("link", name=filename, exact=True)
    expect = playwright.async_api.expect
    await expect(link).to_have_count(1)
    await expect(preview).not_to_contain_text(heading)
    await link.click()
    await expect(page.get_by_role("dialog").get_by_role("heading", name=heading)).to_be_visible()
    await page.keyboard.press("Escape")
    await expect(link).to_be_focused()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(0.75, reason="計画とWI詳細の両画面で先頭・末尾へのスクロールを実ブラウザーで検証する。CI実測は0.673秒。")
async def test_plan_and_wi_detail_share_scroll_edge_controls(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    screen_harness.plan_path.write_text("# 先頭\n\n" + "長い記録の段落です。\n\n" * 100 + "最後の段落\n", encoding="utf-8")
    await page.goto(screen_harness.base_url + "/plans")
    await page.locator("#files .pane-item").first.click()
    main = page.locator("#screen-plans main")
    await main.get_by_role("button", name="末尾へ", exact=True).click()
    await playwright.async_api.expect(main.get_by_text("最後の段落")).to_be_in_viewport()
    await main.get_by_role("button", name="先頭へ", exact=True).click()
    assert await main.evaluate("el => el.scrollTop") == 0

    await page.goto(screen_harness.base_url + "/?filename=question.md")
    dialog = page.locator("#detail-dialog")
    await dialog.get_by_role("button", name="末尾へ", exact=True).click()
    body = dialog.locator("#detail-dialog-body")
    assert await body.evaluate("el => el.scrollTop + el.clientHeight >= el.scrollHeight - 1")
    await dialog.get_by_role("button", name="先頭へ", exact=True).click()
    assert await body.evaluate("el => el.scrollTop") == 0


@pytest.mark.parametrize(("warm", "failures"), [(False, 1), (True, 2)])
@pytest.mark.asyncio(loop_scope="session")
async def test_plan_text_recovers_without_a_missing_notice(screen_harness: _ScreenHarness, warm: bool, failures: int) -> None:
    page = screen_harness.page
    preview = page.locator("#preview")
    expect = playwright.async_api.expect
    async with _hold_event_subscription(page, "/api/plans/events"):
        if warm:
            await page.goto(screen_harness.base_url + "/plans")
            await expect(preview).to_contain_text("本文-初回")
        first = asyncio.Event()
        release = asyncio.Event()
        retried = asyncio.Event()
        attempts = 0

        async def temporary_error(route: playwright.async_api.Route) -> None:
            nonlocal attempts
            attempts += 1
            if attempts <= failures:
                await route.fulfill(status=503)
                first.set()
            else:
                retried.set()
                await release.wait()
                await route.continue_()

        await page.route("**/api/plans/file?*", temporary_error)
        try:
            if warm:
                await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            else:
                await page.goto(screen_harness.base_url + "/plans")
            await first.wait()
            await retried.wait()
            notice = page.locator("#update-status")
            if failures == 2:
                await expect(notice).to_be_visible()
            else:
                await expect(notice).to_be_hidden()
            if warm:
                await expect(preview).to_contain_text("本文-初回")
        finally:
            release.set()
        await expect(preview).to_contain_text("本文-初回")
        await expect(page.locator("#update-status")).to_be_hidden()
        assert attempts == failures + 1


@pytest.mark.asyncio(loop_scope="session")
async def test_search_does_not_show_empty_while_retrying(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    attempts = 0
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def temporary_error(route: playwright.async_api.Route) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await route.fulfill(status=503)
        elif attempts == 2:
            waiting.set()
            await release.wait()
            await route.continue_()
        else:
            await route.continue_()

    await page.route("**/api/plans/search?*", temporary_error)
    await page.goto(screen_harness.base_url + "/plans")
    try:
        await page.locator("#plans-filter").fill("本文-初回")
        await waiting.wait()
        await playwright.async_api.expect(page.locator("#plans-empty")).to_be_hidden()
        await playwright.async_api.expect(page.locator("#update-status")).to_be_hidden()
    finally:
        release.set()
    await playwright.async_api.expect(page.locator("#files .file").first).to_be_visible()
    await page.locator("#plans-filter").fill("存在しない検索語")
    await playwright.async_api.expect(page.locator("#plans-empty")).to_be_visible()
    assert attempts == 3


@pytest.mark.asyncio(loop_scope="session")
async def test_search_recovers_after_notifying_without_another_input(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    attempts = 0

    async def fail_twice(route: playwright.async_api.Route) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            await route.fulfill(status=503)
        else:
            await route.continue_()

    await page.route("**/api/plans/search?*", fail_twice)
    await page.goto(screen_harness.base_url + "/plans")
    await _pause_clock(page)
    await page.locator("#plans-filter").fill("本文-初回")
    notice = page.locator("#update-status")
    await _step_read_retry(page, lambda: attempts)
    await playwright.async_api.expect(notice).to_be_visible()
    assert attempts == 2
    await _step_read_retry(page, lambda: attempts, count=3)
    await playwright.async_api.expect(page.locator("#files .file").first).to_be_visible()
    await playwright.async_api.expect(notice).to_be_hidden()
    assert attempts == 3


@pytest.mark.asyncio(loop_scope="session")
async def test_partial_search_keeps_success_and_retries_only_failed_host(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    local = {"host": "browser-test", "path": "plan.md", "name": "plan.md", "source_id": "explicit"}
    remotes = [
        {"host": "good", "path": "ok.md", "name": "ok.md"},
        {"host": "slow", "path": "missing-until-recovery.md", "name": "missing-until-recovery.md"},
    ]
    calls: list[list[str]] = []
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def list_files(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        entries = await response.json()
        local.update(entries[0])
        await route.fulfill(json=[*entries, *remotes])

    async def search(route: playwright.async_api.Route) -> None:
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query)
        hosts = params.get("host", [])
        calls.append(hosts)
        if len(calls) == 1:
            await route.fulfill(json={"entries": [local, remotes[0]], "failures": {"slow": 503}})
        else:
            waiting.set()
            await release.wait()
            await route.fulfill(json={"entries": remotes[1:], "failures": {}})

    await page.route("**/api/plans/files", list_files)
    await page.route("**/api/plans/search?*", search)
    await page.goto(screen_harness.base_url + "/plans")
    await page.locator("#files .file").first.wait_for()
    await page.locator("#plans-filter").fill("本文-初回")
    expect = playwright.async_api.expect
    try:
        await waiting.wait()
        await expect(page.locator("#files .file")).to_have_count(2)
        await expect(page.locator("#plans-empty")).to_be_hidden()
        assert calls == [[], ["slow"]]
    finally:
        release.set()
    await expect(page.locator("#files .file")).to_have_count(3)


@pytest.mark.asyncio(loop_scope="session")
async def test_permission_denied_does_not_offer_retry(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    calls = 0

    async def forbidden(route: playwright.async_api.Route) -> None:
        nonlocal calls
        calls += 1
        await route.fulfill(status=403)

    await page.route("**/api/plans/file?*", forbidden)
    async with _hold_event_subscription(page, "/api/plans/events"):
        await page.goto(screen_harness.base_url + "/plans")
        await playwright.async_api.expect(page.locator("#plans-selection-status")).to_contain_text("読む権限がありません")
        await playwright.async_api.expect(page.locator("#update-status")).to_be_hidden()
        assert calls == 1


@pytest.mark.parametrize("during_first", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_search_retry_stops_when_query_changes(screen_harness: _ScreenHarness, during_first: bool) -> None:
    page = screen_harness.page
    old_attempts = 0
    release, answered = asyncio.Event(), asyncio.Event()

    async def search(route: playwright.async_api.Route) -> None:
        nonlocal old_attempts
        if "q=old-query" in route.request.url:
            old_attempts += 1
            if during_first:
                await release.wait()
            await route.fulfill(status=503)
            answered.set()
        else:
            await route.fulfill(json=[])

    await page.route("**/api/plans/search?*", search)
    await page.goto(screen_harness.base_url + "/plans")
    await _pause_clock(page)
    query = page.locator("#plans-filter")
    await query.fill("old-query")
    notice = page.locator("#update-status")
    try:
        await _step_read_retry(page, lambda: old_attempts, count=1 if during_first else 2)
        if not during_first:
            await playwright.async_api.expect(notice).to_be_visible()
        await query.fill("new-query")
        await page.clock.run_for(300)
        await playwright.async_api.expect(page.locator("#plans-empty")).to_be_visible()
    finally:
        release.set()
    await answered.wait()
    # 残った再取得は、応答を読んでから予約され、要求の前にも0秒の待ちを挟む。  # pyfltr: allow-comment
    # 画面の通信の1往復で、応答の処理と要求の到達を待ちながら進める。  # pyfltr: allow-comment
    for _ in range(3):
        await page.evaluate("url => fetch(url).then(response => response.text())", screen_harness.base_url + "/plans")
        await page.clock.run_for(10_000)
    await page.evaluate("url => fetch(url).then(response => response.text())", screen_harness.base_url + "/plans")
    assert old_attempts == (1 if during_first else 2)
    await playwright.async_api.expect(notice).to_be_hidden()


@pytest.mark.parametrize("subscription_delay", [0.0, 1.0], ids=["prompt-subscription", "late-subscription"])
@pytest.mark.parametrize("kind", ["unknown", "transport"])
@pytest.mark.asyncio(loop_scope="session")
async def test_preview_retries_only_the_temporary_remote_failure(
    screen_harness: _ScreenHarness, kind: str, subscription_delay: float
) -> None:
    page = screen_harness.page
    requests: list[str] = []

    async def delayed(route: playwright.async_api.Route) -> None:
        await asyncio.sleep(subscription_delay)
        await route.continue_()

    async def read_plan(route: playwright.async_api.Route) -> None:
        requests.append(route.request.url)
        if len(requests) == 1 or kind == "unknown":
            await route.fulfill(status=500 if kind == "unknown" else 503, headers={"X-Atk-Read-Failure": kind})
        else:
            await route.continue_()

    pattern = "**/api/plans/file?*"
    await page.route(pattern, read_plan)
    await page.route("**/api/plans/events*", delayed)
    try:
        # pyfltr: allow-comment 実時間の時計では、負荷で購読の登録が初期取得の待ちの上限より遅れると、
        # pyfltr: allow-comment 購読の確立による取り直しが本文を余分に要求する。時計を止めて初期取得を購読の後にそろえる。
        await page.clock.install()
        await page.clock.pause_at(datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=1))
        await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
        preview = page.locator("#preview")
        if kind == "unknown":
            await playwright.async_api.expect(preview).to_contain_text("「atk serve」のログに原因が残っています。")
            # 遅れた購読が届いてから数える。  # pyfltr: allow-comment
            await asyncio.sleep(subscription_delay + 0.5)
            await page.clock.run_for(3_000)
            await playwright.async_api.expect(page.locator("#update-status")).to_be_hidden()
            assert len(requests) == 1
        else:
            while not requests:
                await asyncio.sleep(0.05)
            await page.clock.run_for(3_000)
            await playwright.async_api.expect(preview.locator("h1")).to_be_visible()
            await asyncio.sleep(subscription_delay + 0.5)
            assert len(requests) == 2 and requests[0] == requests[1]
    finally:
        await page.unroute(pattern, read_plan)
        await page.unroute("**/api/plans/events*", delayed)


@pytest.mark.asyncio(loop_scope="session")
async def test_preview_retry_stops_when_another_plan_is_selected(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    (screen_harness.root / "second.md").write_text("# 別の計画\n\n切替先の本文", encoding="utf-8")
    old_calls = new_calls = 0
    release_events = asyncio.Event()

    async def hold_events(route: playwright.async_api.Route) -> None:
        await release_events.wait()
        await route.continue_()

    async def fail_old(route: playwright.async_api.Route) -> None:
        nonlocal old_calls, new_calls
        target = urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query).get("path")
        if target == ["plan.md"]:
            old_calls += 1
            await route.fulfill(status=503)
        else:
            new_calls += 1
            await route.continue_()

    await page.route("**/api/plans/events", hold_events)
    await page.route("**/api/plans/file?*", fail_old)
    await _pause_clock(page)
    try:
        await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
        notice = page.locator("#update-status")
        await _step_read_retry(page, lambda: old_calls)
        await playwright.async_api.expect(notice.filter(has_text="処理対象WI一覧の本文を取得できません。")).to_be_visible()
        assert old_calls == 2
        await page.locator("#files .file").filter(has_text="second.md").click()
        await playwright.async_api.expect(page.locator("#preview")).to_contain_text("切替先の本文")
        await page.clock.fast_forward(31_000)
        # 残った再取得があれば、その要求が先に届く。  # pyfltr: allow-comment
        await page.evaluate("url => fetch(url).then(response => response.text())", screen_harness.base_url + "/plans")
        await playwright.async_api.expect(notice).to_be_hidden()
        assert (old_calls, new_calls) == (2, 1)
    finally:
        release_events.set()
