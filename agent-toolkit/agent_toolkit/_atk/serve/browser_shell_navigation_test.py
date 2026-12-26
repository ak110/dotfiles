import asyncio
import functools
import json
import typing
import urllib.parse
from pathlib import Path

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measure_all, measured_box
from agent_toolkit._testing.serve_browser_shell_support import _NAV_LINK_METRICS, _DelayedResponse
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _BrowserHarness,
    _hold_route,
    _open_filters,
    _wait_connected,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.asyncio(loop_scope="session")
async def test_navigation_switches_screens_in_declared_order(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    await harness.page.goto(harness.base_url + "/")

    navigation = harness.page.locator(".screen:not([hidden]) nav.app-nav")
    await navigation.wait_for(state="visible")
    assert await navigation.locator("a").all_inner_texts() == [
        "ワークアイテム",
        "レビューの記録",
        "process-loop",
        "エージェント",
        "セッション",
        "利用枠",
        "設定",
    ]
    assert await navigation.locator('a[aria-current="page"]').inner_text() == "ワークアイテム"

    await navigation.get_by_role("link", name="レビューの記録").click()
    await harness.page.locator("#preview h1", has_text="初回").wait_for(state="visible")
    assert harness.page.url == harness.base_url + "/wi-processing-lists"
    assert (
        await harness.page.locator('.screen:not([hidden]) nav.app-nav a[aria-current="page"]').inner_text() == "レビューの記録"
    )

    await harness.page.locator("nav.app-nav").get_by_role("link", name="セッション").click()
    await harness.page.locator("#sessions .session-item").first.wait_for(state="visible")
    assert harness.page.url == harness.base_url + "/sessions"
    assert await harness.page.locator('.screen:not([hidden]) nav.app-nav a[aria-current="page"]').inner_text() == "セッション"

    await harness.page.locator("nav.app-nav").get_by_role("link", name="ワークアイテム").click()
    await harness.page.locator("#entry-list").wait_for(state="visible")
    assert harness.page.url == harness.base_url + "/"


@pytest.mark.asyncio(loop_scope="session")
async def test_navigation_does_not_reload_document(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator("#entry-list").wait_for(state="visible")
    screen_urls = [harness.base_url + path for path in ("/", "/wi-processing-lists", "/sessions")]

    await page.evaluate("() => { window.__atkReloadMarker = 'kept'; }")

    await page.locator("nav.app-nav").get_by_role("link", name="レビューの記録").click()
    await page.locator("#preview h1", has_text="初回").wait_for(state="visible")
    assert await page.title() == "レビューの記録 - atk serve"
    assert await page.evaluate("() => window.__atkReloadMarker") == "kept"
    assert await page.evaluate("() => location.pathname") == "/wi-processing-lists"

    await page.locator("nav.app-nav").get_by_role("link", name="セッション").click()
    await page.locator("#sessions .session-item").first.wait_for(state="visible")
    assert await page.evaluate("() => window.__atkReloadMarker") == "kept"
    assert await page.evaluate("() => location.pathname") == "/sessions"
    assert [harness.requests.count(url) for url in screen_urls] == [1, 0, 0]


@routed_responses
@pytest.mark.cpu_limit(
    2.75,
    reason=(
        "別の画面で要求が完了しても、表示中の画面と通知は変わらない。実ブラウザーの観測とt"
        "race回収が必要（CPU最大実測1.182秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_delayed_requests_do_not_change_the_visible_screen(
    screen_harness: _ScreenHarness,
) -> None:
    harness = screen_harness
    page = harness.page
    errors: list[str] = []
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    page.on("pageerror", lambda error: errors.append(str(error)))

    async def exercise_detail(succeeds: bool) -> None:
        delayed = _DelayedResponse(succeeds)
        await page.route("**/api/entries/awi.md", delayed)
        await page.goto(harness.base_url + "/")
        await page.locator('.entry-select[data-key="awi.md"]').click()
        await delayed.requested.wait()
        await page.locator("nav.app-nav").get_by_role("link", name="レビューの記録").click()
        await page.locator("#preview h1", has_text="初回").wait_for(state="visible")
        await delayed.finish(page)
        await page.unroute("**/api/entries/awi.md", delayed)

    async def exercise_search(succeeds: bool) -> None:
        delayed = _DelayedResponse(succeeds)
        await page.route("**/api/plans/search?*", delayed)
        await page.goto(harness.base_url + "/plans")
        await page.locator("#preview h1", has_text="初回").wait_for(state="visible")
        await page.locator("#plans-filter").fill("初回")
        await delayed.requested.wait()
        await playwright.async_api.expect(page.get_by_role("progressbar", name="レビューの記録の本文を検索中")).to_be_visible()
        await playwright.async_api.expect(page.locator("#search-status")).to_be_empty()
        await page.locator("nav.app-nav").get_by_role("link", name="セッション").click()
        await page.locator("#sessions .session-item").first.wait_for(state="visible")
        await delayed.finish(page)
        await playwright.async_api.expect(page.locator("#update-status")).to_be_hidden()
        await page.unroute("**/api/plans/search?*", delayed)

    for succeeds in (True, False):
        await exercise_detail(succeeds)
        await exercise_search(succeeds)

    assert not errors


@pytest.mark.cpu_limit(
    1.75,
    reason=("ブラウザーの戻る操作で直前の画面が再び描画される。実ブラウザーの観測とトレース回収が必要（CPU最大実測0.703秒）。"),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_back_navigation_restores_previous_screen(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")

    await page.locator("nav.app-nav").get_by_role("link", name="レビューの記録").click()
    await page.locator("#preview h1", has_text="初回").wait_for(state="visible")

    await page.go_back()
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    assert await page.evaluate("() => location.pathname") == "/"


@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "各画面のURLへ直接アクセスしても各画面が描画される。実ブラウザーの観測とトレース回収が必要（CPU最大実測0.591秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_direct_load_of_each_screen(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    for path, selector in (
        ("/", "#entry-list .entry-select"),
        ("/plans", "#preview h1"),
        ("/sessions", "#sessions .session-item"),
        ("/agents", "#screen-agents h1"),
        ("/settings", "#screen-settings h1"),
    ):
        await harness.page.goto(harness.base_url + path)
        await harness.page.locator(selector).first.wait_for(state="visible")
        assert (
            await harness.page.title()
            == {
                "/": "ワークアイテム - atk serve",
                "/plans": "レビューの記録 - atk serve",
                "/sessions": "セッション - atk serve",
                "/agents": "エージェント - atk serve",
                "/settings": "設定 - atk serve",
            }[path]
        )


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_detail_loading_keeps_list_and_navigation_positions(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.set_viewport_size({"width": 1440, "height": 1000})
    await page.goto(browser_harness.base_url + "/")
    await _wait_connected(page)
    entry = page.locator('.entry-select[data-key="awi.md"]')
    await entry.wait_for(state="visible")
    await playwright.async_api.expect(page.locator("#entry-list")).to_have_attribute("aria-busy", "false")
    nav = page.locator("#screen-wi .app-nav a")
    before_nav = await measure_all(
        nav, "links => links.map(link => [link.getBoundingClientRect().x, link.getBoundingClientRect().y])"
    )
    before_row = await measured_box(entry)
    assert before_row is not None
    started = asyncio.Event()
    release = asyncio.Event()
    await page.route("**/api/entries/awi.md", functools.partial(_hold_route, started=started, release=release))
    try:
        await entry.click()
        await started.wait()
        await playwright.async_api.expect(page.locator("#loading-indicator")).to_be_visible()
        spinner = await measured_box(page.locator("#loading-indicator"))
        list_toolbar = await measured_box(page.locator("#screen-wi .entry-columns"))
        assert spinner is not None and list_toolbar is not None
        assert list_toolbar["y"] <= spinner["y"] < before_row["y"]
        assert list_toolbar["x"] <= spinner["x"] < list_toolbar["x"] + list_toolbar["width"]

        spinner_visible = await measure(
            page.locator("#loading-indicator"),
            "element => { const style = getComputedStyle(element, '::before'); "
            "return style.borderRightStyle !== 'none' && parseFloat(style.borderRightWidth) > 0 "
            "&& style.animationName !== 'none'; }",
        )
        assert spinner_visible
        assert (
            await measure_all(
                nav, "links => links.map(link => [link.getBoundingClientRect().x, link.getBoundingClientRect().y])"
            )
            == before_nav
        )
        assert await measured_box(entry) == before_row
    finally:
        release.set()
    await page.locator("#detail-dialog").wait_for(state="visible")
    await playwright.async_api.expect(page.locator("#loading-indicator")).to_be_hidden()


@routed_responses
@pytest.mark.cpu_limit(
    1.5, reason=("WI一覧と計画プレビューの処理中表示を確認する。実ブラウザーの観測とトレース回収が必要（CPU最大実測0.514秒）。")
)
@pytest.mark.asyncio(loop_scope="session")
async def test_slow_work_item_filter_and_plan_preview_show_loading(
    screen_harness: _ScreenHarness,
) -> None:
    harness = screen_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    await _open_filters(page)

    entries_release = asyncio.Event()

    async def delay_entries(route: playwright.async_api.Route) -> None:
        if "status=adopted" in route.request.url:
            await entries_release.wait()
        await route.continue_()

    await page.route("**/api/entries**", delay_entries)
    await page.locator("#state-filter").select_option("adopted")
    await playwright.async_api.expect(page.locator("#loading-indicator")).to_be_visible()
    entries_release.set()
    await page.locator('.entry-select[data-key="adopted.md"]').wait_for(state="visible")
    await playwright.async_api.expect(page.locator("#loading-indicator")).to_be_hidden()
    await page.unroute("**/api/entries**", delay_entries)

    plan_release = asyncio.Event()

    async def delay_plan(route: playwright.async_api.Route) -> None:
        await plan_release.wait()
        await route.continue_()

    await page.route("**/api/plans/file?*", delay_plan)
    await page.goto(harness.base_url + "/plans")
    await page.locator("#plans-loading-indicator").wait_for(state="visible")
    plan_release.set()
    await page.get_by_role("heading", name="初回").wait_for(state="visible")
    await playwright.async_api.expect(page.locator("#plans-loading-indicator")).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_plan_and_session_sidebars_match_and_session_opens_first_detail(
    screen_harness: _ScreenHarness,
) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": 1280, "height": 800})
    await page.goto(screen_harness.base_url + "/plans")
    plan_width = await measure(page.locator("#screen-plans aside"), "element => element.getBoundingClientRect().width")
    plan_link = page.locator("#files .file").first
    plan_link_width = await measure(plan_link, "element => element.getBoundingClientRect().width")
    await plan_link.hover(position={"x": plan_link_width - 2, "y": 2})
    plan_link_highlighted = await measure(
        plan_link,
        """element => {
          const probe = document.createElement("span");
          probe.style.backgroundColor = "var(--color-primary-quiet)";
          element.append(probe);
          return getComputedStyle(element).backgroundColor === getComputedStyle(probe).backgroundColor;
        }""",
    )

    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator("#detail .event").first.wait_for(state="visible")
    session_width = await measure(page.locator("#screen-sessions aside"), "element => element.getBoundingClientRect().width")

    assert plan_width == session_width == 320
    assert plan_link_width <= plan_width
    assert plan_link_highlighted
    assert await page.locator('#sessions .session-item[aria-current="true"]').count() == 1


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "全画面でナビゲーションの各リンクの位置、大きさおよび算出スタイルが"
        "一致する。実ブラウザーの観測とトレース回収が必要（CPU最大実測0.801秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_navigation_links_match_on_all_screens(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    links = page.locator(".screen:not([hidden]) nav.app-nav a")

    async def measure_widths() -> dict[int, list[dict[str, typing.Any]]]:
        measured = {}
        for width in (1920, 1440, 1280, 900):
            async with _at_viewport(page, width, 800):
                measured[width] = await measure_all(links, _NAV_LINK_METRICS)
        return measured

    direct: dict[str, dict[int, list[dict[str, typing.Any]]]] = {}
    for path in ("/", "/wi-processing-lists", "/agents", "/sessions", "/usage", "/settings"):
        await page.goto(screen_harness.base_url + path)
        await links.first.wait_for(state="visible")
        direct[path] = await measure_widths()
    for path, widths in direct.items():
        for width, metrics in widths.items():
            assert len(metrics) == len(direct["/"][width]), (path, width)
            for link, reference in zip(metrics, direct["/"][width], strict=True):
                assert link == {**reference, "x": pytest.approx(reference["x"], abs=0.5)}, (path, width)

    clicked: dict[str, dict[int, list[dict[str, typing.Any]]]] = {}
    await page.goto(screen_harness.base_url + "/")
    for name, path in (
        ("レビューの記録", "/wi-processing-lists"),
        ("エージェント", "/agents"),
        ("セッション", "/sessions"),
        ("利用枠", "/usage"),
        ("設定", "/settings"),
        ("ワークアイテム", "/"),
    ):
        await page.locator(".screen:not([hidden]) nav.app-nav").get_by_role("link", name=name).click()
        await playwright.async_api.expect(
            page.locator('.screen:not([hidden]) nav.app-nav a[aria-current="page"]')
        ).to_have_text(name)
        clicked[path] = await measure_widths()
    assert clicked == direct


@pytest.mark.asyncio(loop_scope="session")
async def test_narrow_navigation_select_changes_screen_without_reload(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": 390, "height": 800})
    await page.goto(screen_harness.base_url + "/")
    await page.evaluate("window.testPageIdentity = 'same-document'")
    picker = page.get_by_role("combobox", name="画面を切り替える")
    screens = ["wi", "plans", "process-loop", "agents", "sessions", "usage", "settings"]
    for name in [*screens[1:], screens[0]]:
        assert await picker.locator("option").evaluate_all("options => options.map(option => option.value)") == screens
        await picker.select_option(name)
        await playwright.async_api.expect(picker).to_have_value(name)
        await playwright.async_api.expect(page.locator(f"#screen-{name}")).to_be_visible()
        assert await page.evaluate("window.testPageIdentity") == "same-document"


@pytest.mark.parametrize(
    ("path", "screen", "title"),
    [
        ("/", "wi", "ワークアイテム"),
        ("/plans", "plans", "レビューの記録"),
        ("/process-loop", "process-loop", "process-loop"),
        ("/sessions", "sessions", "セッション"),
        ("/agents", "agents", "エージェント"),
        ("/usage", "usage", "利用枠"),
        ("/settings", "settings", "設定"),
    ],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_direct_entry_names_the_current_screen(
    screen_harness: _ScreenHarness, path: str, screen: str, title: str
) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + path)
    section = page.locator(f"#screen-{screen}")
    header = section.locator(":scope > header")
    heading = header.get_by_role("heading", level=1)
    await expect(heading).to_have_text(title)
    await expect(section.locator('nav.app-nav [aria-current="page"]')).to_have_text(title)
    await expect(page).to_have_title(f"{title} - atk serve")
    if screen in {"plans", "sessions"}:
        await expect(section.get_by_role("searchbox", name=f"{title}を検索")).to_be_visible()
        await expect(section.locator(".pane-search > label")).to_have_text(f"{title}を検索")
    assert await measure(heading, "node => node.getBoundingClientRect().width === 1")
    if screen == "wi":
        for width in (390, 320):
            await page.set_viewport_size({"width": width, "height": 844})
            await expect(section.get_by_role("combobox", name="画面を切り替える")).to_have_value(screen)
            assert await page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")


@pytest.mark.parametrize(
    "separate_document",
    [
        pytest.param(False, id="same-document"),
        pytest.param(
            True,
            id="separate-document",
            marks=pytest.mark.cpu_limit(
                1.0,
                reason=(
                    "別文書の起動と履歴の往復で、表示画面と選択欄の一致を観測する。"
                    "同一文書では代替できず、実測のCPU予算計上は最大0.663秒。"
                ),
            ),
        ),
    ],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_narrow_navigation_picker_matches_restored_document(
    screen_harness: _ScreenHarness, separate_document: bool
) -> None:
    page = screen_harness.page
    picker = page.get_by_role("combobox", name="画面を切り替える")

    async def assert_screen(screen: str, title: str) -> None:
        await page.wait_for_function(
            """([url, screen, title]) => {
                const panel = document.getElementById(`screen-${screen}`);
                return location.href === url && document.title === title && !panel.hidden
                    && panel.querySelector(".app-nav-picker")?.value === screen;
            }""",
            arg=[screen_harness.base_url + f"/{screen}", screen, f"{title} - atk serve"],
        )

    for width in [390, 320]:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/usage", wait_until="domcontentloaded")

            await assert_screen("usage", "利用枠")
            await page.evaluate("window.testPageIdentity = 'usage-document'")
            if separate_document:
                await page.goto(screen_harness.base_url + "/settings", wait_until="domcontentloaded")
            else:
                await page.keyboard.press("Tab")
                await page.keyboard.press("Tab")
                await playwright.async_api.expect(picker).to_be_focused()
                await page.keyboard.press("ArrowDown")
            await assert_screen("settings", "設定")
            assert await page.evaluate("window.testPageIdentity") == (None if separate_document else "usage-document")

            await page.go_back(wait_until="domcontentloaded")
            await assert_screen("usage", "利用枠")
            await page.go_forward(wait_until="domcontentloaded")
            await assert_screen("settings", "設定")


@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "左一覧に付属ファイルを表示せず、右ペインから同じstemの5ファイルを相互に開ける。実ブラウザー"
        "の観測とトレース回収が必要（CPU最大実測0.534秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_attached_plan_navigation_is_symmetric(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    (harness.root / "plan.detail.md").write_text("# 詳細ページ\n", encoding="utf-8")
    (harness.root / "plan.bugs.md").write_text("# バグページ\n", encoding="utf-8")
    review_row = '"1"\t"implementation-review"\t"a.py:1"\t"指摘"\t"要"\t"対応済み"\t""\n'
    (harness.root / "plan.plan-review.tsv").write_text(review_row, encoding="utf-8")
    (harness.root / "plan.exec-review.tsv").write_text(review_row, encoding="utf-8")
    await harness.page.goto(harness.base_url + "/plans")

    await harness.page.get_by_role("heading", name="初回").wait_for(state="visible")
    for attached in ("plan.detail.md", "plan.bugs.md", "plan.plan-review.tsv", "plan.exec-review.tsv"):
        assert await harness.page.locator("#files").get_by_text(attached, exact=True).count() == 0
    detail_link = harness.page.locator('a[data-plan-path="plan.detail.md"]')
    assert await detail_link.inner_text() == "詳細"
    detail_href = await detail_link.get_attribute("href")
    assert detail_href is not None
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(detail_href).query)["path"] == ["plan.detail.md"]

    await harness.page.locator('a[data-plan-path="plan.detail.md"]').click()
    await harness.page.get_by_role("heading", name="詳細ページ").wait_for(state="visible")
    assert await harness.page.title() == "レビューの記録 - atk serve"

    await harness.page.locator('a[data-plan-path="plan.bugs.md"]').click()
    await harness.page.get_by_role("heading", name="バグページ").wait_for(state="visible")
    assert await harness.page.title() == "レビューの記録 - atk serve"

    await harness.page.locator('a[data-plan-path="plan.plan-review.tsv"]').click()
    await playwright.async_api.expect(harness.page.locator("#plan-title")).to_have_text("plan.plan-review.tsv")
    await harness.page.get_by_role("columnheader", name="箇所").wait_for(state="visible")
    await harness.page.get_by_role("cell", name="implementation-review").wait_for(state="visible")
    assert await harness.page.title() == "レビューの記録 - atk serve"

    await harness.page.locator('a[data-plan-path="plan.exec-review.tsv"]').click()
    await playwright.async_api.expect(harness.page.locator("#plan-title")).to_have_text("plan.exec-review.tsv")
    await harness.page.get_by_role("columnheader", name="箇所").wait_for(state="visible")
    assert await harness.page.title() == "レビューの記録 - atk serve"

    await harness.page.locator('a[data-plan-path="plan.md"]').click()
    await harness.page.get_by_role("heading", name="初回").wait_for(state="visible")
    assert await harness.page.title() == "レビューの記録 - atk serve"


@pytest.mark.cpu_limit(
    2.75,
    reason=(
        "50件は全件表示し、100件を超えた一覧だけスクロールに応じて追加描画する。実ブラウザーの観測と"
        "トレース回収が必要（CPU最大実測1.194秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_plan_and_session_lists_expand_after_hundred_items(
    screen_harness: _ScreenHarness,
    tmp_path: Path,
) -> None:
    page = screen_harness.page
    for index in range(49):
        (screen_harness.root / f"bulk-{index:03d}.md").write_text(f"# 計画 {index}\n", encoding="utf-8")
    await page.goto(screen_harness.base_url + "/plans")
    await playwright.async_api.expect(page.locator("#files .file")).to_have_count(50)
    for index in range(49, 110):
        (screen_harness.root / f"bulk-{index:03d}.md").write_text(f"# 計画 {index}\n", encoding="utf-8")
    await page.reload()
    await playwright.async_api.expect(page.locator("#files .file")).to_have_count(100)
    await page.locator("#files-sentinel").scroll_into_view_if_needed()
    await playwright.async_api.expect(page.locator("#files .file")).to_have_count(111)

    project = tmp_path / "claude" / "projects" / "bulk"
    project.mkdir(parents=True)
    for index in range(110):
        record = {"type": "user", "timestamp": "2026-09-02T00:00:00Z", "message": {"content": f"会話 {index}"}}
        (project / f"bulk-{index:03d}.jsonl").write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    await page.goto(screen_harness.base_url + "/sessions")
    await playwright.async_api.expect(page.locator("#sessions .session-item")).to_have_count(100)
    await page.locator("#sessions-sentinel").scroll_into_view_if_needed()
    await playwright.async_api.expect(page.locator("#sessions .session-item")).to_have_count(112)


@pytest.mark.cpu_limit(3.0, reason="ナビと本文の左右の端を7画面の実描画で比べる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_every_screen_uses_the_same_body_column(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    widths = (1920, 1280, 1024)
    starts: dict[int, dict[str, float]] = {width: {} for width in widths}
    ends: dict[int, dict[str, float]] = {width: {} for width in widths}
    for path, first in (
        ("/", ".ui-page"),
        ("/process-loop", "#process-loop-status > :first-child"),
        ("/sessions", "#sessions .pane-item"),
        ("/plans", "#files .pane-item"),
        ("/agents", ".ui-page"),
        ("/usage", ".ui-page"),
        ("/settings", ".ui-page"),
    ):
        await page.goto(screen_harness.base_url + path)
        body = page.locator(f".screen:not([hidden]) {first}").first
        await body.wait_for(state="visible")
        await page.locator(".screen:not([hidden]) :is(.ui-panel, .ui-pane)").locator("visible=true").first.wait_for()
        for width in widths:
            async with _at_viewport(page, width, 800):
                nav, start, end = await measure(
                    body,
                    """body => {
                      const start = node => node.getBoundingClientRect().left + parseFloat(getComputedStyle(node).paddingLeft);
                      const screen = body.closest(".screen");
                      const panels = [...screen.querySelectorAll(".ui-panel, .ui-pane")].filter(node => node.offsetWidth);
                      return [start(screen.querySelector("nav.app-nav a")), start(body),
                        Math.max(...panels.map(node => node.getBoundingClientRect().right))];
                    }""",
                )
                assert nav == pytest.approx(start, abs=1), (path, width)
                starts[width][path], ends[width][path] = start, end
    for edges in (*starts.values(), *ends.values()):
        assert max(edges.values()) - min(edges.values()) <= 1, edges
