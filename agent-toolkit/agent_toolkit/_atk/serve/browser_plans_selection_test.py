import asyncio
import contextlib
import dataclasses
import functools
import os
import urllib.parse
from collections.abc import AsyncGenerator
from pathlib import Path

import playwright.async_api
import pytest
import pytest_asyncio

from agent_toolkit._atk.serve import plans as serve_plans
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
    _valid_diagram_markdown,
    _write_entries,
)
from agent_toolkit._testing.serve_browser_mermaid_support import MERMAID_CDN_URL, route_mermaid

# pytestがテストの引数名で参照するfixtureを、このモジュールへ登録する。
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _browser_fixture,
    _BrowserOperations,
    _hold_route,
    _isolate_screen_server,
    _observe_screen_requests,
    _serve,
    _shift_click_default_prevented,
    retry_pressed,
    watch_retry_presses,
)

pytestmark = [
    pytest.mark.browser,
]


@dataclasses.dataclass
class _MultiRootHarness:
    page: playwright.async_api.Page
    context: playwright.async_api.BrowserContext
    new_plan: Path
    legacy_plan: Path
    plans_state: serve_plans.BroadcastState
    base_url: str


@pytest_asyncio.fixture(loop_scope="session", name="multi_root_harness")
async def _multi_root_harness_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser: playwright.async_api.Browser,
) -> AsyncGenerator[_MultiRootHarness]:
    _isolate_screen_server(tmp_path, monkeypatch)
    _write_entries(tmp_path)
    new_root = tmp_path / "new"
    legacy_root = tmp_path / "legacy"
    new_root.mkdir()
    legacy_root.mkdir()
    new_plan = new_root / "same.md"
    legacy_plan = legacy_root / "same.md"
    new_plan.write_text("# 新root\n\nnew needle\n", encoding="utf-8")
    legacy_plan.write_text("# 旧root\n\nold needle\n", encoding="utf-8")
    app = _browser_app(
        tmp_path,
        hostname="browser-multi",
        plan_roots=(
            serve_plans.RootSpec(serve_plans.NEW_SOURCE_ID, new_root, serve_plans.NEW_PORTABLE_ROOT),
            serve_plans.RootSpec(serve_plans.LEGACY_SOURCE_ID, legacy_root, serve_plans.LEGACY_PORTABLE_ROOT),
        ),
    )
    plans_state: serve_plans.BroadcastState = app.config["PLANS_CONTEXT"].state
    async with _serve(app, browser) as (context, page, port):
        yield _MultiRootHarness(
            page=page,
            context=context,
            new_plan=new_plan,
            legacy_plan=legacy_plan,
            plans_state=plans_state,
            base_url=f"http://127.0.0.1:{port}",
        )


@pytest.mark.asyncio(loop_scope="session")
async def test_multiple_roots_keep_selection_search_update_and_copy_portable_path(
    multi_root_harness: _MultiRootHarness,
) -> None:
    harness = multi_root_harness
    await harness.page.goto(harness.base_url + "/plans")
    items = harness.page.locator("#files .file")
    await items.nth(1).wait_for(state="visible")
    assert await items.count() == 2
    assert await items.locator(".name").all_inner_texts() == ["same.md", "same.md"]

    expected_paths = {
        "新root": f"{serve_plans.NEW_PORTABLE_ROOT}/same.md",
        "旧root": f"{serve_plans.LEGACY_PORTABLE_ROOT}/same.md",
    }
    headings: set[str] = set()
    headings_by_index: list[str] = []
    for index in range(2):
        previous_heading = await harness.page.locator("#preview h1").inner_text() if index else None
        await items.nth(index).click()
        heading = harness.page.locator("#preview h1")
        if previous_heading is None:
            await heading.wait_for(state="visible")
        else:
            await harness.page.wait_for_function(
                "(previous) => document.querySelector('#preview h1')?.innerText !== previous",
                arg=previous_heading,
            )
        current_heading = await heading.inner_text()
        await playwright.async_api.expect(harness.page.locator("#plan-source-identity")).to_be_hidden()
        headings.add(current_heading)
        headings_by_index.append(current_heading)
        await harness.page.get_by_role("button", name="パスをコピー").click()
        assert await harness.page.evaluate("navigator.clipboard.readText()") == expected_paths[current_heading]
    assert headings == {"新root", "旧root"}

    await harness.page.locator("#plans-filter").fill("needle")
    await harness.page.locator("#files .file").nth(1).wait_for(state="visible")
    assert await harness.page.locator("#files .file").count() == 2

    legacy_index = headings_by_index.index("旧root")
    await harness.page.locator("#files .file").nth(legacy_index).click()
    await harness.page.wait_for_function(
        "(expected) => document.querySelector('#preview h1')?.innerText === expected",
        arg="旧root",
    )

    harness.legacy_plan.write_text("# 旧root更新\n\nold needle\n", encoding="utf-8")
    await serve_plans.schedule_broadcast(harness.plans_state)
    await harness.page.locator("#preview h1", has_text="旧root更新").wait_for(state="visible")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("same.md", ""),
        ("unique.md", ""),
        ("same.md", serve_plans.NEW_SOURCE_ID),
        ("same.md", serve_plans.LEGACY_SOURCE_ID),
    ],
)
async def test_plan_link_resolves_source_before_selecting_file(
    multi_root_harness: _MultiRootHarness, path: str, source: str
) -> None:
    harness = multi_root_harness
    page = harness.page
    query = {"host": "browser-multi", "path": path}
    if source:
        query["source"] = source
    if path == "unique.md":
        (harness.new_plan.parent / path).write_text("# 一意の計画\n", encoding="utf-8")
    await page.goto(harness.base_url + "/plans?" + urllib.parse.urlencode(query))
    expected = {
        "一意の計画": serve_plans.NEW_SOURCE_ID,
        "新root": serve_plans.NEW_SOURCE_ID,
        "旧root": serve_plans.LEGACY_SOURCE_ID,
    }
    items = page.locator("#files .file")
    selected = page.locator('#files .file[aria-current="true"]')
    if path == "same.md" and not source:
        await playwright.async_api.expect(page.locator("#preview")).to_contain_text("一覧から保存元を選んでください")
        await playwright.async_api.expect(selected).to_have_count(0)
        for label in ("従来の保存先", "従来の作業先"):
            origin = items.get_by_text(label, exact=True)
            await playwright.async_api.expect(origin).to_be_visible()
            assert await origin.evaluate("span => span.scrollWidth <= span.clientWidth")
        return
    await playwright.async_api.expect(selected).to_have_count(1)
    await playwright.async_api.expect(page.locator("#preview h1")).to_be_visible()
    selected_source = urllib.parse.parse_qs(urllib.parse.urlsplit(page.url).query)["source"][0]
    if source:
        assert selected_source == source
    else:
        assert await selected.get_attribute("href") == await items.filter(has_text=path).first.get_attribute("href")
    heading = await page.locator("#preview h1").inner_text()
    assert expected[heading] == selected_source
    if path == "unique.md":
        assert heading == "一意の計画"
    else:
        assert heading in {"新root", "旧root"}
    await page.get_by_role("button", name="パスをコピー").click()
    root = serve_plans.NEW_PORTABLE_ROOT if selected_source == serve_plans.NEW_SOURCE_ID else serve_plans.LEGACY_PORTABLE_ROOT
    assert await page.evaluate("navigator.clipboard.readText()") == f"{root}/{path}"


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("entry_path", ["/plans", "/wi-processing-lists"])
@pytest.mark.parametrize("base_path", ["", "/atk"])
async def test_history_restores_the_source_for_same_named_lists(
    multi_root_harness: _MultiRootHarness, entry_path: str, base_path: str
) -> None:
    harness = multi_root_harness
    page = harness.page
    await page.set_viewport_size({"width": 390, "height": 844})
    if base_path:
        await page.set_extra_http_headers({"X-Forwarded-Prefix": base_path})
    query = {"host": "browser-multi", "path": "same.md", "source": serve_plans.LEGACY_SOURCE_ID}
    entry_url = harness.base_url + base_path + entry_path
    await page.goto(entry_url)
    heading = page.locator("#preview h1")
    selected = page.locator('#files .file[aria-current="true"]')
    list_url = f"{base_path}/wi-processing-lists"
    legacy_href = f"{list_url}?{urllib.parse.urlencode(query)}"
    new_href = f"{list_url}?{urllib.parse.urlencode({**query, 'source': serve_plans.NEW_SOURCE_ID})}"
    await page.locator(f'#files a[href="{legacy_href}"]').click()
    await playwright.async_api.expect(heading).to_have_text("旧root")
    identity = page.locator("#plan-source-identity")
    await playwright.async_api.expect(identity).to_be_visible()
    await playwright.async_api.expect(identity).to_have_text(f"browser-multi · {serve_plans.LEGACY_PORTABLE_ROOT}/same.md")
    await playwright.async_api.expect(selected).to_have_attribute("href", legacy_href)
    await page.locator("#plans-menu-btn").click()
    await page.locator(f'#files a[href="{new_href}"]').click()
    await playwright.async_api.expect(heading).to_have_text("新root")
    await playwright.async_api.expect(identity).to_have_text(f"browser-multi · {serve_plans.NEW_PORTABLE_ROOT}/same.md")
    await page.go_back()
    await playwright.async_api.expect(page).to_have_url(harness.base_url + legacy_href)
    await playwright.async_api.expect(heading).to_have_text("旧root")
    await playwright.async_api.expect(selected).to_have_attribute("href", legacy_href)
    await page.go_back()
    await playwright.async_api.expect(page).to_have_url(entry_url)
    await playwright.async_api.expect(page.locator("#plans-app")).to_have_attribute("data-view", "list")
    await page.go_forward()
    await playwright.async_api.expect(page).to_have_url(harness.base_url + legacy_href)
    await playwright.async_api.expect(heading).to_have_text("旧root")
    await playwright.async_api.expect(page.locator("#plans-app")).to_have_attribute("data-view", "detail")
    await page.go_forward()
    await playwright.async_api.expect(page).to_have_url(harness.base_url + new_href)
    await playwright.async_api.expect(heading).to_have_text("新root")
    await playwright.async_api.expect(selected).to_have_attribute("href", new_href)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("select_during_initial_fetch", [False, True])
async def test_initial_plan_restore_preserves_earlier_selection(
    screen_harness: _ScreenHarness, select_during_initial_fetch: bool
) -> None:
    harness = screen_harness
    page = harness.page
    await _observe_screen_requests(page)
    (harness.root / "second.md").write_text("# 後の計画\n\n" + "本文\n\n" * 200, encoding="utf-8")
    await page.route("**/api/plans/events", lambda route: route.abort())
    started = asyncio.Event()
    release = asyncio.Event()
    fulfilled = asyncio.Event()

    async def hold_initial_list(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        started.set()
        await release.wait()
        if not select_during_initial_fetch:
            await route.fulfill(response=response)
        else:
            # 選択変更で中断した初回本文はブラウザーへ再配信できない場合がある。 pyfltr: allow-comment
            with contextlib.suppress(playwright.async_api.Error):
                await route.fulfill(response=response)
        fulfilled.set()

    endpoint = "**/api/plans/file?*path=plan.md*" if select_during_initial_fetch else "**/api/plans/files"
    await page.route(endpoint, hold_initial_list, times=1)
    initial_path = "plan.md" if select_during_initial_fetch else "second.md"
    try:
        await page.goto(
            harness.base_url + "/plans?host=browser-test&path=" + initial_path,
            wait_until="domcontentloaded",
        )
        await started.wait()
        if select_during_initial_fetch:
            await page.locator("#files").get_by_text("second.md", exact=True).click()
            await playwright.async_api.expect(page.locator("#preview h1")).to_have_text("後の計画")
            await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
            await page.locator("#screen-plans main").evaluate("element => { element.scrollTop = 240; }")
            assert await page.locator("#screen-plans main").evaluate("element => element.scrollTop") == 240
        release.set()
        await fulfilled.wait()
        await page.wait_for_function("window.__screenRequests.pending === 0")
        await page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        await playwright.async_api.expect(page.locator("#preview h1")).to_have_text("後の計画")
        await playwright.async_api.expect(page.locator('#files .file[aria-current="true"]')).to_contain_text("second.md")
        if select_during_initial_fetch:
            assert await page.locator("#screen-plans main").evaluate("element => element.scrollTop") == 240
            await page.go_back()
            await playwright.async_api.expect(page.locator("#preview h1")).to_have_text("初回")
            await playwright.async_api.expect(page.locator('#files .file[aria-current="true"]')).to_contain_text("plan.md")
    finally:
        release.set()


@pytest.mark.asyncio(loop_scope="session")
async def test_later_file_selection_wins_when_first_response_arrives_last(
    screen_harness: _ScreenHarness,
) -> None:
    harness = screen_harness
    await harness.page.goto(harness.base_url + "/plans")
    await playwright.async_api.expect(harness.page.locator("#preview h1")).to_have_text("初回")
    await playwright.async_api.expect(harness.page.locator("#preview")).to_have_attribute("aria-busy", "false")
    (harness.root / "first.md").write_text("# 先の選択\n\n先の内容\n", encoding="utf-8")
    (harness.root / "second.md").write_text("# 後の選択\n\n後の内容\n", encoding="utf-8")
    await serve_plans.schedule_broadcast(harness.plans_state)
    first_item = harness.page.locator("#files").get_by_text("first.md", exact=True)
    second_item = harness.page.locator("#files").get_by_text("second.md", exact=True)
    await first_item.wait_for(state="visible")
    await second_item.wait_for(state="visible")

    first_requested = asyncio.Event()
    release_first = asyncio.Event()
    first_fulfilled = asyncio.Event()

    async def delay_first_response(
        route: playwright.async_api.Route,
        request: playwright.async_api.Request,
    ) -> None:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.url).query)
        if query.get("path") != ["first.md"]:
            await route.continue_()
            return
        response = await route.fetch()
        first_requested.set()
        await release_first.wait()
        await route.fulfill(response=response)
        first_fulfilled.set()

    await harness.page.route("**/api/plans/file?*", delay_first_response)
    await first_item.click()
    await first_requested.wait()
    await second_item.click()
    await harness.page.get_by_role("heading", name="後の選択").wait_for(state="visible")
    release_first.set()
    await first_fulfilled.wait()
    await harness.page.evaluate(
        "() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))",
    )
    await harness.page.wait_for_function("document.title === '処理対象WI一覧 - atk serve'")

    assert await harness.page.get_by_role("heading", name="後の選択").is_visible()
    assert not await harness.page.get_by_role("heading", name="先の選択").is_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_selection_state_survives_preview_resync(screen_harness: _ScreenHarness) -> None:
    """再同期が先行しても、選択状態とツールバーの操作可否を保つ。"""
    harness = screen_harness
    await harness.page.goto(harness.base_url + "/plans")
    await playwright.async_api.expect(harness.page.locator("#preview h1")).to_have_text("初回")
    await playwright.async_api.expect(harness.page.locator("#preview")).to_have_attribute("aria-busy", "false")
    second_path = harness.root / "second.md"
    second_path.write_text("# 選択直後\n\n更新前の内容\n", encoding="utf-8")
    await serve_plans.schedule_broadcast(harness.plans_state)
    second_item = harness.page.locator("#files").get_by_text("second.md", exact=True)
    await second_item.wait_for(state="visible")

    first_requested = asyncio.Event()
    release_first = asyncio.Event()
    first_fulfilled = asyncio.Event()
    second_request_count = 0

    async def delay_first_response(
        route: playwright.async_api.Route,
        request: playwright.async_api.Request,
    ) -> None:
        nonlocal second_request_count
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.url).query)
        if query.get("path") != ["second.md"]:
            await route.continue_()
            return
        second_request_count += 1
        if second_request_count > 1:
            await route.continue_()
            return
        response = await route.fetch()
        first_requested.set()
        await release_first.wait()
        await route.fulfill(response=response)
        first_fulfilled.set()

    await harness.page.route("**/api/plans/file?*", delay_first_response)
    await second_item.click()
    await first_requested.wait()
    second_path.write_text("# 再同期後\n\n更新後の内容\n", encoding="utf-8")
    stat = second_path.stat()
    os.utime(second_path, (stat.st_atime, stat.st_mtime + 1))
    # ウィンドウのフォーカス復帰時と同じ処理で強制再同期を起動する。
    async with harness.page.expect_response("**/api/plans/files"):
        await harness.page.evaluate("() => window.dispatchEvent(new Event('focus'))")
    assert second_request_count == 1
    release_first.set()
    await first_fulfilled.wait()
    await harness.page.get_by_role("heading", name="再同期後").wait_for(state="visible")
    await harness.page.evaluate(
        "() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))",
    )

    assert await harness.page.title() == "処理対象WI一覧 - atk serve"
    assert not await harness.page.locator("#copy-btn").is_disabled()
    assert not await harness.page.locator("#copy-path-btn").is_disabled()
    assert await harness.page.locator("#plan-title").text_content() == "second.md"


@pytest.mark.asyncio(loop_scope="session")
async def test_root_warnings_distinguish_hosts_and_sources(multi_root_harness: _MultiRootHarness) -> None:
    harness = multi_root_harness
    page = harness.page
    roots = {
        "browser-multi": {
            serve_plans.NEW_SOURCE_ID: {"portable_root": "~/new"},
            serve_plans.LEGACY_SOURCE_ID: {"portable_root": "~/legacy"},
        },
        "remote-host": {serve_plans.NEW_SOURCE_ID: {"portable_root": "~/new"}},
    }
    statuses = {
        host: {source: {"status": "warning", "message": "同じ取得失敗"} for source in sources}
        for host, sources in roots.items()
    }
    await page.route("**/api/plans/root-info", lambda route: route.fulfill(json=roots))
    await page.route("**/api/plans/root-status", lambda route: route.fulfill(json=statuses))
    await page.goto(harness.base_url + "/plans")
    warnings = page.locator("#root-warnings")
    await playwright.async_api.expect(warnings).to_contain_text("remote-host / ~/new")
    await playwright.async_api.expect(warnings).to_contain_text("browser-multi / ~/new")
    await playwright.async_api.expect(warnings).to_contain_text("browser-multi / ~/legacy")
    assert (await warnings.inner_text()).count("同じ取得失敗") == 3
    assert serve_plans.NEW_SOURCE_ID not in await warnings.inner_text()


# 見出しの操作群（コピー・先頭へ・末尾へ）のボタンを行ごとに並べ、同じ行で隣り合うボタンの間隔を返す。 pyfltr: allow-comment
_TOOLBAR_GAPS_SCRIPT = """toolbar => {
  const rects = [...toolbar.querySelectorAll('button')].filter(button => button.getClientRects().length)
    .map(button => button.getBoundingClientRect());
  return rects.slice(1).flatMap((rect, index) =>
    Math.abs(rect.top - rects[index].top) < 1 ? [Math.round(rect.left - rects[index].right)] : []);
}"""


@pytest.mark.parametrize(("width", "height"), [(1280, 800), (320, 640)])
@pytest.mark.asyncio(loop_scope="session")
async def test_plan_masthead_actions_are_one_evenly_spaced_group(
    screen_harness: _ScreenHarness, width: int, height: int
) -> None:
    """計画の見出しのコピー・先頭へ・末尾へは1つの操作群として等間隔に並ぶ。  pyfltr: allow-comment"""
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": height})
    await page.goto(screen_harness.base_url + "/plans")
    await page.locator("#files .file").first.click()
    await playwright.async_api.expect(page.locator("#copy-btn")).to_be_enabled()
    gaps = await page.locator("#screen-plans .plan-actions").evaluate(_TOOLBAR_GAPS_SCRIPT)
    assert len(gaps) >= 2, gaps
    assert set(gaps) == {8}, gaps


@pytest.mark.asyncio(loop_scope="session")
async def test_change_during_a_list_read_is_shown_by_the_next_read(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
    await page.locator("#preview h1").wait_for(state="visible")
    read = asyncio.Event()
    release = asyncio.Event()

    async def list_files(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        files = await response.json()
        if read.is_set():
            await route.fulfill(json=[*files, {**files[0], "path": "added-later.md"}])
            return
        read.set()
        await release.wait()
        await route.fulfill(json=files)

    await page.route("**/api/plans/files", list_files)
    resync = "window.dispatchEvent(new Event('focus'))"
    await page.evaluate(resync)
    await read.wait()
    # pyfltr: allow-comment 2回目の取り直しが一覧の要求まで進んでから、1回目の応答を返す。
    async with page.expect_response("**/api/plans/root-status"):
        await page.evaluate(resync)
    await page.wait_for_timeout(100)
    release.set()
    await playwright.async_api.expect(page.locator("#files .file").filter(has_text="added-later.md")).to_have_count(1)


@pytest.mark.asyncio(loop_scope="session")
async def test_notice_during_the_first_read_keeps_the_displayed_plan(screen_harness: _ScreenHarness) -> None:
    """本文の取得中に届いた変更通知が、同じ本文を描き直して読む位置を戻さない。  pyfltr: allow-comment"""
    page = screen_harness.page
    screen_harness.plan_path.write_text("# 初回\n\n" + "段落\n\n" * 200, encoding="utf-8")
    started, release = asyncio.Event(), asyncio.Event()

    async def hold_first(route: playwright.async_api.Route) -> None:
        if not started.is_set():
            started.set()
            await release.wait()
        await route.continue_()

    def is_body(response: playwright.async_api.Response) -> bool:
        return urllib.parse.urlsplit(response.url).path == "/api/plans/file"

    await page.route("**/api/plans/file?*", hold_first)
    await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
    await started.wait()
    async with page.expect_response("**/api/plans/files"):
        await serve_plans.schedule_broadcast(screen_harness.plans_state)
    # 再取得が、最初の取得の終わりを待つ所まで進める。  # pyfltr: allow-comment
    await page.evaluate(
        """() => new Promise(resolve => {
            globalThis.previewDraws = 0;
            new MutationObserver(records => {
                const added = records.flatMap(record => [...record.addedNodes]);
                globalThis.previewDraws += added.filter(node => node.tagName === "H1").length;
            }).observe(document.getElementById("preview"), {childList: true});
            setTimeout(resolve, 100);
        })"""
    )
    bodies: list[playwright.async_api.Response] = []
    page.on("response", lambda response: bodies.append(response) if is_body(response) else None)
    async with page.expect_response(lambda response: is_body(response) and len(bodies) >= 2):
        release.set()
    await bodies[1].finished()
    await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
    assert await page.evaluate("() => globalThis.previewDraws") == 1


_READING_POSITION = "document.querySelector('#screen-plans main').scrollTop"
_NEXT_FRAME = "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.asyncio(loop_scope="session")
async def test_retry_after_a_failure_keeps_the_reading_position(screen_harness: _ScreenHarness, width: int) -> None:
    """失敗の帯の「再取得」で回復した時に、読んでいた位置を先頭へ戻さない。  pyfltr: allow-comment

    狭い幅では、一覧から開いた時の操作位置が題にあり、回復の後にそこへ戻すとスクロールしていた。
    """
    page = screen_harness.page
    screen_harness.plan_path.write_text("# 長い本文\n\n" + "段落\n\n" * 200, encoding="utf-8")
    await page.set_viewport_size({"width": width, "height": 800})
    await page.goto(screen_harness.base_url + "/plans")
    await page.locator("#files .file").filter(has_text="plan.md").first.click()
    expect = playwright.async_api.expect
    await expect(page.locator("#preview h1")).to_have_text("長い本文")
    await page.evaluate(f"() => {{ {_READING_POSITION} = 1500; }}")

    async def fail(route: playwright.async_api.Route) -> None:
        if await retry_pressed(page):
            await route.continue_()
        else:
            await route.fulfill(status=503, body="一時失敗")

    await page.route("**/api/plans/file?*", fail)
    await watch_retry_presses(page)
    await serve_plans.schedule_broadcast(screen_harness.plans_state)
    notice = page.locator("#update-status")
    await expect(notice).to_contain_text("処理対象WI一覧の本文を取得できません。")
    await notice.get_by_role("button", name="再取得").click()
    await expect(notice).to_be_hidden()
    await page.evaluate(_NEXT_FRAME)
    assert await page.evaluate(_READING_POSITION) == 1500


async def _hold(route: playwright.async_api.Route, started: asyncio.Event, release: asyncio.Event) -> None:
    started.set()
    await release.wait()
    await route.fallback()


@pytest.mark.asyncio(loop_scope="session")
async def test_changed_plan_keeps_the_position_read_while_it_was_fetched(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    screen_harness.plan_path.write_text("# 初回\n\n" + "段落\n\n" * 200, encoding="utf-8")
    await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
    await playwright.async_api.expect(page.locator("#preview h1")).to_have_text("初回")
    await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
    await page.evaluate(f"{_READING_POSITION} = 1500")
    started, release = asyncio.Event(), asyncio.Event()
    await page.route("**/api/plans/file?*", lambda route: _hold(route, started, release))

    # 書きかけの短い本文では送った位置が切り詰められるため、完成した本文へ一度に置き換える。 pyfltr: allow-comment
    updated = screen_harness.root / "plan.md.new"
    updated.write_text("# 更新\n\n" + "段落\n\n" * 200, encoding="utf-8")
    updated.replace(screen_harness.plan_path)
    await serve_plans.schedule_broadcast(screen_harness.plans_state)
    await started.wait()
    await page.evaluate(f"{_READING_POSITION} = 2500")
    release.set()

    await playwright.async_api.expect(page.locator("#preview h1")).to_have_text("更新")
    await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
    assert await page.evaluate(_READING_POSITION) == 2500


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("interruption", ["empty", "partial", "denied"])
async def test_plan_unreadable_during_an_update_keeps_the_reading_position(
    screen_harness: _ScreenHarness, interruption: str
) -> None:
    page = screen_harness.page
    screen_harness.plan_path.write_text("# 初回\n\n" + "段落\n\n" * 200, encoding="utf-8")
    await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
    await playwright.async_api.expect(page.locator("#preview h1")).to_have_text("初回")
    await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
    await page.evaluate(f"{_READING_POSITION} = 1500")

    if interruption == "denied":
        await page.route("**/api/plans/file?*", lambda route: route.fulfill(status=403), times=1)
        await serve_plans.schedule_broadcast(screen_harness.plans_state)
    else:
        await screen_harness.notify_file_update("" if interruption == "empty" else "# 更新\n\n段落\n")
    await page.wait_for_function(f"{_READING_POSITION} === 0")
    await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")

    await screen_harness.notify_file_update("# 更新\n\n" + "段落\n\n" * 200)
    await playwright.async_api.expect(page.locator("#preview p")).to_have_count(200)
    await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
    assert await page.evaluate(_READING_POSITION) == 1500


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("returns_to_end", [False, True])
async def test_position_moved_in_a_shortened_plan_is_not_overridden(
    screen_harness: _ScreenHarness, returns_to_end: bool
) -> None:
    page = screen_harness.page
    screen_harness.plan_path.write_text("# 初回\n\n" + "段落\n\n" * 200, encoding="utf-8")
    await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
    await playwright.async_api.expect(page.locator("#preview h1")).to_have_text("初回")
    await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
    await page.evaluate(f"{_READING_POSITION} = 2500")

    await screen_harness.notify_file_update("# 更新\n\n" + "段落\n\n" * 50)
    await playwright.async_api.expect(page.locator("#preview p")).to_have_count(50)
    await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
    shortened_end = await page.evaluate(_READING_POSITION)
    assert 300 < shortened_end < 2500
    positions = [300, shortened_end] if returns_to_end else [300]
    for position in positions:
        await page.evaluate(
            """position => new Promise(resolve => {
                const main = document.querySelector("#screen-plans main");
                main.addEventListener("scroll", () => requestAnimationFrame(resolve), {once: true});
                main.scrollTop = position;
            })""",
            position,
        )

    await screen_harness.notify_file_update("# 更新\n\n" + "段落\n\n" * 200)
    await playwright.async_api.expect(page.locator("#preview p")).to_have_count(200)
    await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
    assert await page.evaluate(_READING_POSITION) == positions[-1]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("partial_paragraphs", [1, 50])
@pytest.mark.parametrize("slow", ["partial", "complete"])
async def test_slow_update_through_a_partial_plan_keeps_the_reading_position(
    screen_harness: _ScreenHarness, partial_paragraphs: int, slow: str
) -> None:
    page = screen_harness.page
    screen_harness.plan_path.write_text("# 初回\n\n" + "段落\n\n" * 200, encoding="utf-8")
    await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
    await playwright.async_api.expect(page.locator("#preview h1")).to_have_text("初回")
    await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
    await page.evaluate(f"{_READING_POSITION} = 2500")

    for stage, paragraphs in (("partial", partial_paragraphs), ("complete", 200)):
        started, release = asyncio.Event(), asyncio.Event()
        if stage == slow:
            await page.route("**/api/plans/file?*", functools.partial(_hold, started=started, release=release), times=1)
        await screen_harness.notify_file_update("# 更新\n\n" + "段落\n\n" * paragraphs)
        if stage == slow:
            await started.wait()
            await playwright.async_api.expect(page.locator("#plans-loading-indicator")).to_be_visible()
            await page.evaluate(_NEXT_FRAME)
            release.set()
        await playwright.async_api.expect(page.locator("#preview p")).to_have_count(paragraphs)
        await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
        await page.evaluate(_NEXT_FRAME)
    assert await page.evaluate(_READING_POSITION) == 2500


@pytest.mark.asyncio(loop_scope="session")
async def test_plan_updated_behind_the_list_does_not_move_the_reader_later(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    screen_harness.plan_path.write_text("# 初回\n\n" + "段落\n\n" * 200, encoding="utf-8")
    await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
    await playwright.async_api.expect(page.locator("#preview h1")).to_have_text("初回")
    await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
    await page.evaluate(f"{_READING_POSITION} = 2500")
    await screen_harness.notify_file_update("")
    await page.wait_for_function(f"{_READING_POSITION} === 0")

    await page.set_viewport_size({"width": 390, "height": 800})
    await page.locator("#plans-menu-btn").click()
    await playwright.async_api.expect(page.locator("#preview")).to_be_hidden()
    for heading in ("一覧の裏で更新", "開いた後に更新"):
        await screen_harness.notify_file_update(f"# {heading}\n\n" + "段落\n\n" * 200)
        await playwright.async_api.expect(page.locator("#preview h1")).to_have_text(heading)
        await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
        # 広い幅では、選び直さなくても本文が一覧の横に出る。 pyfltr: allow-comment
        await page.set_viewport_size({"width": 1280, "height": 800})
        await page.evaluate(_NEXT_FRAME)
        assert await page.evaluate(_READING_POSITION) == 0


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("notice", [False, True])
async def test_late_diagram_keeps_the_reading_position(screen_harness: _ScreenHarness, notice: bool) -> None:
    page = screen_harness.page
    screen_harness.plan_path.write_text(
        "# 初回\n\n" + "段落\n\n" * 200 + "```mermaid\ngraph TD\n A-->B\n```\n", encoding="utf-8"
    )
    await route_mermaid(page)
    started, release = asyncio.Event(), asyncio.Event()
    await page.route(MERMAID_CDN_URL, lambda route: _hold(route, started, release))
    await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
    await started.wait()
    if notice:
        async with page.expect_response("**/api/plans/file?*"):
            await serve_plans.schedule_broadcast(screen_harness.plans_state)
    await page.evaluate(f"{_READING_POSITION} = 2500")
    release.set()

    await page.locator("#preview .diagram-mermaid svg").wait_for(state="attached")
    await playwright.async_api.expect(page.locator("#preview")).to_have_attribute("aria-busy", "false")
    assert await page.evaluate(_READING_POSITION) == 2500
