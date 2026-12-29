import asyncio
import datetime
import json
import re
import threading
from typing import Literal
from urllib.parse import parse_qs, urlsplit

import playwright.async_api
import pytest

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.serve import wi_operations
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _BrowserHarness,
    _observe_screen_requests,
    _open_filters,
    _open_question,
    _pause_clock,
    _step_read_retry,
    _wait_connected,
    _wait_read_retry,
    _wait_screen_requests_consumed,
    _wait_wi_initial_load,
    assert_screen_layout,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import (
    _entry_path,
    _open_detail_more_if_needed,
    _wait_create_candidates,
)

pytestmark = [
    pytest.mark.browser,
]


@pytest.fixture
def named_repositories(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str, str]:
    ending = "a-very-long-repository-name"
    first = f"github.com/team-one/{ending}"
    second = f"github.com/team-two/{ending}"
    branch_only = "github.com/team-three/branch-only"
    repositories = {
        first: {"edit": "awi", "short_name": "運用"},
        second: {"edit": "awi"},
        branch_only: {"edit": "awi", "short_name": "新規", "branches": ["main"], "default_branch": "main"},
    }
    environment_key = config_settings.config_env_name("repositories")
    monkeypatch.setenv(environment_key, json.dumps(repositories))
    return first, second, branch_only


@pytest.mark.asyncio(loop_scope="session")
async def test_repository_short_names_keep_filter_and_create_identifiers(
    named_repositories: tuple[str, str, str], browser_harness: _BrowserHarness
) -> None:
    page = browser_harness.page
    first, second, branch_only = named_repositories
    ending = first.rsplit("/", 1)[1]
    third = f"github.com/team-three/{ending}"
    legacy = f"https://{first}.git"
    for name, repo in (
        ("first.md", legacy),
        ("second.md", second),
        ("third.md", third),
        ("unregistered.md", "github.com/team-four/unregistered"),
    ):
        _entry_path(browser_harness.root, name).write_text(
            f"---\ntype: awi\nstate: inbox\ntarget_repo: {repo}\n---\n\n# {name}\n", encoding="utf-8"
        )
    await page.goto(browser_harness.base_url + "/")
    await _wait_create_candidates(page)
    expect = playwright.async_api.expect
    displayed = page.locator(".entry-row:has(.entry-select[data-key='first.md']) .target-repo-cell")
    await expect(displayed).to_have_text("運用")
    await expect(displayed).to_have_attribute("title", legacy)
    await expect(page.locator(".entry-row:has(.entry-select[data-key='second.md']) .target-repo-cell")).to_have_text(ending)
    await _open_filters(page)
    repo_filter = page.locator("#target-filter")
    await expect(repo_filter.locator("option").first).to_have_text("all")
    await expect(repo_filter.locator(f'option[value="{first}"]')).to_have_text("運用")
    for identifier in (second, third):
        await expect(repo_filter.locator(f'option[value="{identifier}"]')).to_have_text(identifier)
    await repo_filter.select_option(label=third)
    await expect(page.locator("#wi-effective-conditions")).to_contain_text(f"target_repo: {third}")
    await expect(page.locator("#entry-list .entry-select")).to_have_text(["third.md"])
    await repo_filter.select_option(first)
    await expect(page.locator("#wi-effective-conditions")).to_contain_text("target_repo: 運用")
    await expect(page.locator("#entry-list .entry-select")).to_have_text(["first.md"])
    assert legacy in _entry_path(browser_harness.root, "first.md").read_text(encoding="utf-8")

    await page.locator("#create-button").click()
    dialog = page.locator("#create-dialog")
    await expect(dialog.locator(f'#create-target option[value="{branch_only}"]')).to_have_text("新規")
    await expect(dialog.locator('#create-target option[value="github.com/team-four/unregistered"]')).to_have_count(0)
    await dialog.locator("#create-target").select_option(label="新規")
    await dialog.locator("#create-content").fill("# 短縮名の保存先を確認する")
    async with page.expect_request(lambda request: request.url.endswith("/api/entries") and request.method == "POST") as sent:
        await dialog.locator("#create-submit-button").click()
    payload = (await sent.value).post_data_json
    assert payload is not None
    assert payload["target_repo"] == branch_only


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_create_choices_survive_switching_modes_during_the_initial_load(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = browser_harness.page
    registered = "github.com/fixture/repo-without-wi"
    monkeypatch.setenv(config_settings.config_env_name("repositories"), json.dumps({registered: {"edit": "awi"}}))
    requests: asyncio.Queue[dict[str, object]] = asyncio.Queue()
    release = asyncio.Event()

    async def delay(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        await requests.put(await response.json())
        await release.wait()
        await route.fulfill(response=response)

    await _observe_screen_requests(page)
    await page.route("**/api/repos?status=*", delay)
    await page.goto(browser_harness.base_url + "/")
    try:
        payload = await requests.get()
        assert payload["registered_repos"] == [registered]
        async with page.expect_request(lambda request: "/api/entries?" in request.url and "view=waiting" in request.url):
            await page.get_by_role("radio", name="判断待ち", exact=True).check()
        await page.get_by_role("radio", name="通常表示", exact=True).check()
    finally:
        release.set()
    await _wait_screen_requests_consumed(page, ("wi",))
    await page.get_by_role("button", name="新規追加", exact=True).click()
    await playwright.async_api.expect(page.locator(f'#create-target option[value="{registered}"]')).to_have_count(1)


@pytest.mark.asyncio(loop_scope="session")
async def test_accessible_workflows_filters_warnings_and_sse_status(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    await playwright.async_api.expect(page.locator("#wi-filter-options")).to_be_hidden()
    await _open_filters(page)

    warning = page.get_by_role("alert").filter(has_text="一覧から除外したファイルの警告")
    await warning.wait_for(state="visible")
    await playwright.async_api.expect(warning.locator("summary")).to_contain_text("一覧から除外したファイルの警告: 1件")
    await warning.locator("summary").click()
    await playwright.async_api.expect(page.locator("#list-warning")).to_be_visible()
    warning_text = await warning.inner_text()
    assert "UTF-8として読み取れません" in warning_text

    assert str(_entry_path(harness.root, "invalid.md")) in warning_text
    assert "次の操作: " in warning_text
    assert "UTF-8として保存し直す" in warning_text
    assert await page.locator('#entry-list .entry-select[data-kind="unknown"]').count() == 1

    awi_row = page.locator('#entry-list .entry-row:has(.entry-select[data-key="awi.md"])')
    assert await awi_row.locator(".entry-kind").text_content() == "awi"
    assert await awi_row.locator(".plan-badge").text_content() == "plan"
    assert await awi_row.locator(".state-badge").text_content() == "inbox"
    assert await awi_row.locator(".entry-select").text_content() == "awi.md"
    assert await awi_row.locator(".summary-cell").text_content() == "編集対象の本文"

    empty_row = page.locator('#entry-list .entry-row:has(.entry-select[data-key="empty.md"])')
    assert await empty_row.locator(".plan-badge").count() == 0
    await empty_row.click()
    empty_dialog = page.locator("#detail-dialog")
    assert await empty_dialog.locator("#detail-content").inner_html() == ""
    assert await empty_dialog.locator("#detail-content table.frontmatter").count() == 0
    await page.keyboard.press("Escape")

    row = await _open_question(page)
    dialog = page.locator("#detail-dialog")
    assert await dialog.locator("#detail-content").is_visible()
    await dialog.get_by_role("button", name="A", exact=True).click()
    answer = dialog.locator("#answer-input")
    assert await answer.input_value() == "A"
    await answer.fill("Aを補足")
    assert await answer.input_value() == "Aを補足"
    await dialog.get_by_role("button", name="回答を保存").click()
    await page.get_by_role("status").filter(has_text="回答しました").wait_for(state="visible")
    await page.keyboard.press("Escape")
    await playwright.async_api.expect(dialog).to_be_hidden()
    await playwright.async_api.expect(row).to_be_focused()
    assert harness.operations.answer_calls == 1

    await awi_row.click()
    detail = page.locator("#detail-dialog")
    await detail.get_by_role("button", name="編集", exact=True).click()
    edit_input = detail.locator("#edit-content")
    await edit_input.fill((await edit_input.input_value()) + "\n追記")
    await detail.get_by_role("button", name="保存", exact=True).click()
    await page.get_by_role("status").filter(has_text="保存しました").wait_for(state="visible")
    await playwright.async_api.expect(detail).to_be_hidden()
    await awi_row.click()
    detail = page.locator("#detail-dialog")

    await _open_detail_more_if_needed(page, "#delete-button")
    await detail.get_by_role("button", name="削除").click()
    delete_dialog = page.get_by_role("dialog", name="削除の確認")
    await delete_dialog.wait_for(state="visible")
    await playwright.async_api.expect(delete_dialog.get_by_role("button", name="キャンセル")).to_be_focused()
    await page.keyboard.press("Escape")
    assert await page.locator("#detail-dialog").is_visible()
    await page.keyboard.press("Escape")

    await page.locator("#kind-filter").select_option("awi")
    await page.locator("#state-filter").select_option("active")
    await playwright.async_api.expect(page.locator("#answer-filter")).to_be_enabled()
    assert await page.locator("#answer-filter").input_value() == "all"
    await playwright.async_api.expect(page.get_by_label("source", exact=True)).to_have_id("source-filter")
    assert await page.locator("#source-filter option").all_text_contents() == [
        "all",
        "human",
        "agent",
        "implement",
        "add-awi-by-user",
    ]
    await playwright.async_api.expect(page.locator("#source-filter")).to_have_value("all")
    _entry_path(harness.root, "implemented.md").write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\nsource: implement\n---\n\n実装済みの変更\n",
        encoding="utf-8",
    )
    async with page.expect_response(
        lambda response: response.url.endswith(
            "/api/entries?type=awi&status=active&answered=all&period=all&source=agent&page=1"
        )
    ):
        await page.locator("#source-filter").select_option("agent")
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(3)
    await playwright.async_api.expect(awi_row).to_be_visible()
    await playwright.async_api.expect(empty_row).to_be_visible()
    await playwright.async_api.expect(page.locator("#wi-effective-conditions")).to_contain_text("source: agent")
    async with page.expect_response(
        lambda response: response.url.endswith(
            "/api/entries?type=awi&status=active&answered=all&period=all&source=human&page=1"
        )
    ):
        await page.locator("#source-filter").select_option("human")
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(0)
    await playwright.async_api.expect(page.locator("#wi-effective-conditions")).to_contain_text("source: human")
    async with page.expect_response(
        lambda response: response.url.endswith(
            "/api/entries?type=awi&status=active&answered=all&period=all&source=implement&page=1"
        )
    ):
        await page.locator("#source-filter").select_option("implement")
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_text(["implemented.md"])
    await playwright.async_api.expect(page.locator("#wi-effective-conditions")).to_contain_text("source: implement")
    async with page.expect_response(
        lambda response: response.url.endswith(
            "/api/entries?type=awi&status=active&answered=all&period=all&source=add-awi-by-user&page=1"
        )
    ):
        await page.locator("#source-filter").select_option("add-awi-by-user")
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(0)
    await playwright.async_api.expect(page.locator("#wi-effective-conditions")).to_contain_text("source: add-awi-by-user")
    await page.locator("#clear-filters-button").click()
    await _open_filters(page)

    await page.locator("#target-filter").select_option("example/repo")
    await page.locator("#state-filter").select_option("adopted")
    await playwright.async_api.expect(page.locator("#target-filter")).to_have_value("example/repo")
    await playwright.async_api.expect(page.locator("#empty-state")).to_be_visible()

    async with page.expect_response(
        lambda response: (
            response.request.method == "GET"
            and response.url.endswith("/api/entries?type=all&status=all&answered=all&period=all&page=1")
        )
    ):
        await page.locator("#clear-filters-button").click()
    await playwright.async_api.expect(page.locator("#entry-list .entry-select").filter(has_text="awi.md")).to_be_visible()
    await playwright.async_api.expect(page.locator("#wi-mode-search")).to_be_checked()

    async with page.expect_response(
        lambda response: (
            response.request.method == "GET"
            and response.url.endswith(
                "/api/entries?type=all&status=all&answered=all&period=all&q=%E7%B7%A8%E9%9B%86%E5%AF%BE%E8%B1%A1&page=1"
            )
        )
    ):
        await page.locator("#search-input").fill("編集対象")
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(1)
    await playwright.async_api.expect(awi_row).to_be_visible()
    await playwright.async_api.expect(page.locator("#result-status")).to_have_text("1件を表示")
    await _wait_connected(page)
    await playwright.async_api.expect(page.locator("#connection-status")).to_be_hidden()
    (_entry_path(harness.root, "sse.md")).write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: sse/repo\nsource: browser\n---\n\n編集対象の外部追加\n",
        encoding="utf-8",
    )
    harness.current_state.publish()
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(2)
    await page.locator("#entry-list .entry-select").filter(has_text="sse.md").wait_for(state="visible")
    await playwright.async_api.expect(page.locator('#target-filter option[value="sse/repo"]')).to_have_count(1)
    await playwright.async_api.expect(page.locator("#result-status")).to_have_text("1件を表示")


@pytest.mark.asyncio(loop_scope="session")
async def test_search_input_switches_to_search_mode_without_opening_filters(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    filters = page.locator("#wi-filter-options")
    search = page.get_by_role("searchbox", name="ワークアイテムを検索")
    search_mode = page.get_by_role("radio", name="条件検索")
    expect = playwright.async_api.expect
    await expect(page.get_by_role("button", name="検索条件", exact=True)).to_have_count(0)
    for width in (1366, 390, 320):
        await page.set_viewport_size({"width": width, "height": 700})
        await expect(filters).to_be_hidden()
        await search.press("a")
        await expect(search_mode).to_be_checked()
        await expect(filters).to_be_hidden()
        await expect(search).to_be_focused()
        await search_mode.click()
        await expect(filters).to_be_visible()
        await page.locator("#state-filter").select_option("inbox")
        await page.get_by_role("radio", name="判断待ち").check()
        await expect(filters).to_be_hidden()
        await expect(search).to_have_value("")
        await search.press("b")
        await expect(filters).to_be_hidden()
        await expect(search).to_have_value("b")
        await search_mode.click()
        await expect(filters).to_be_visible()
        await expect(page.locator("#state-filter")).to_have_value("inbox")
        await page.get_by_role("radio", name="通常表示").check()
        await expect(filters).to_be_hidden()
        await expect(search).to_have_value("")
        assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.asyncio(loop_scope="session")
async def test_terminal_rows_are_muted_but_keep_their_status_and_action(
    browser_harness: _BrowserHarness, theme: Literal["light", "dark"]
) -> None:
    page = browser_harness.page
    for state in ("inbox", "adopted", "rejected"):
        path = _entry_path(browser_harness.root, f"muted-{state}.md")
        path.write_text(
            f"---\ntype: uwi\nstate: {state}\ntarget_repo: fixture/repo\n---\n\n## 質問\n\n対照\n",
            encoding="utf-8",
        )
    _entry_path(browser_harness.root, "muted-ordinary.md").write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: fixture/repo\n---\n\n# 対照\n", encoding="utf-8"
    )
    await page.emulate_media(color_scheme=theme)
    await page.goto(browser_harness.base_url + "/")
    await _open_filters(page)
    muted = page.locator('[data-terminal="true"] .entry-select[data-key^="muted-"]')
    active = page.get_by_role("row").filter(has=page.locator('.entry-select[data-key="muted-inbox.md"]'))
    await playwright.async_api.expect(active).to_be_visible()
    await page.mouse.move(0, 0)
    effective_background = """element => {
      for (let node = element; node; node = node.parentElement) {
        const paint = getComputedStyle(node).backgroundColor;
        if (paint !== 'rgba(0, 0, 0, 0)') return paint;
      }
    }"""
    active_background = await measure(active, effective_background)
    ordinary = page.get_by_role("row").filter(has=page.locator('.entry-select[data-key="muted-ordinary.md"]'))
    ordinary_background = await measure(ordinary, effective_background)
    await playwright.async_api.expect(muted).to_have_count(2)
    await playwright.async_api.expect(page.get_by_text(re.compile(r"^表示中: \d+件"))).to_have_count(0)
    await playwright.async_api.expect(
        page.get_by_role("row", name=re.compile(r"^muted-inbox\.md.*unanswered")).get_by_text("unanswered", exact=True)
    ).to_be_visible()
    for state in ("adopted", "rejected"):
        row = muted.filter(has_text=f"muted-{state}.md")
        await playwright.async_api.expect(row).to_be_visible()
        await playwright.async_api.expect(row).not_to_have_attribute("aria-label", re.compile("unanswered"))
        card = page.get_by_role("row").filter(has=page.locator(f'.entry-select[data-key="muted-{state}.md"]'))
        await playwright.async_api.expect(card).to_have_attribute("data-terminal", "true")
        await playwright.async_api.expect(card.locator(".state-badge")).to_have_text(state)
        resting = await measure(card, effective_background)
        assert resting not in {active_background, ordinary_background}
        await card.hover()
        hovered = await measure(card, effective_background)
        assert hovered != resting
        await page.mouse.move(0, 0)
        await row.press("Enter")
        await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(f"muted-{state}.md")
        await playwright.async_api.expect(row).to_have_attribute("aria-current", "true")
        selected = await measure(card, effective_background)
        assert selected not in {resting, hovered}
        await page.keyboard.press("Escape")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_clear_conditions_is_only_available_in_search_even_before_initialization(
    browser_harness: _BrowserHarness,
) -> None:
    page = browser_harness.page
    requested = asyncio.Event()
    release = asyncio.Event()

    async def delay_wi(route: playwright.async_api.Route) -> None:
        requested.set()
        await release.wait()
        await route.continue_()

    await page.route("**/static/wi.js", delay_wi)
    await page.goto(browser_harness.base_url + "/", wait_until="commit")
    buttons = page.get_by_role("button", name="条件をクリア", exact=True)
    expect = playwright.async_api.expect
    try:
        await requested.wait()
        await expect(page.locator("#wi-mode-normal")).to_be_checked()
        await expect(buttons).to_have_count(0)
    finally:
        release.set()
    await expect(page.locator("#entry-list .entry-select").first).to_be_visible()
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await expect(buttons).to_have_count(0)
    await page.get_by_role("radio", name="条件検索", exact=True).check()
    await expect(page.locator("#clear-filters-button")).to_be_visible()
    await page.locator("#clear-filters-button").click()
    await expect(page.locator("#wi-mode-search")).to_be_checked()
    await expect(page.locator("#clear-filters-button")).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_an_empty_result_offers_one_clear_button_whether_the_conditions_are_open_or_closed(
    browser_harness: _BrowserHarness,
) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    await page.goto(browser_harness.base_url + "/")
    await _wait_connected(page)
    buttons = page.get_by_role("button", name="条件をクリア", exact=True)
    search = page.get_by_label("ワークアイテムを検索", exact=True)
    await search.fill("一致しない語")
    await expect(page.locator("#empty-state")).to_be_visible()
    await expect(page.locator("#result-status")).to_have_text("一致する項目はありません")
    await expect(page.locator("#list-warning")).to_contain_text("invalid.md")
    await expect(page.locator("#operation-notice")).to_be_hidden()
    await expect(page.locator("#wi-filter-options")).to_be_hidden()
    await expect(buttons).to_have_count(1)
    await expect(page.locator("#empty-clear-button")).to_be_visible()
    await page.locator("#wi-mode-search").evaluate("input => input.click()")
    await expect(page.locator("#wi-filter-options")).to_be_visible()
    await expect(buttons).to_have_count(1)
    await buttons.click()
    await expect(page.locator("#entry-list .entry-select").first).to_be_visible()
    await expect(page.locator("#clear-filters-button")).to_be_focused()


@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_search_modes_preserve_conditions_and_clear(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    old_name = f"{datetime.datetime.now() - datetime.timedelta(days=40):%Y%m%d-%H%M%S}-001.md"
    _entry_path(browser_harness.root, old_name).write_text(
        "---\ntype: awi\nstate: adopted\ntarget_repo: adopted/repo\n---\n\n過去の採用項目\n",
        encoding="utf-8",
    )
    await page.set_viewport_size({"width": 320, "height": 800})
    await page.goto(browser_harness.base_url + "/")
    await _wait_connected(page)
    await playwright.async_api.expect(page.locator("#wi-mode-normal")).to_be_checked()
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(4)
    await _open_filters(page)
    await playwright.async_api.expect(page.get_by_label("state", exact=True)).to_have_value("all")
    await playwright.async_api.expect(page.get_by_label("期間", exact=True)).to_have_value("all")
    await page.get_by_label("ワークアイテムを検索", exact=True).fill("過去の採用項目")
    await playwright.async_api.expect(page.locator(f'.entry-select[data-key="{old_name}"]')).to_be_visible()
    await playwright.async_api.expect(page.locator("#wi-mode-search")).to_be_checked()
    await page.get_by_label("state", exact=True).select_option("rejected")
    await playwright.async_api.expect(page.locator("#empty-state")).to_be_visible()
    await page.get_by_label("state", exact=True).select_option("adopted")
    await page.get_by_label("期間", exact=True).select_option("8w")
    await page.locator("#target-filter").select_option("adopted/repo")
    await playwright.async_api.expect(page.locator(f'.entry-select[data-key="{old_name}"]')).to_be_visible()
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await playwright.async_api.expect(page.get_by_label("ワークアイテムを検索", exact=True)).to_have_value("")
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_text(["question.md"])
    await page.get_by_role("radio", name="通常表示", exact=True).check()
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(4)
    conditions = page.locator("#wi-effective-conditions")
    await playwright.async_api.expect(conditions).to_be_hidden()
    await page.get_by_label("ワークアイテムを検索", exact=True).fill("過去の採用項目")
    await playwright.async_api.expect(conditions).to_be_visible()
    await page.get_by_role("radio", name="条件検索", exact=True).click()
    await playwright.async_api.expect(page.locator("#wi-filter-options")).to_be_visible()
    await playwright.async_api.expect(conditions).to_be_hidden()
    await playwright.async_api.expect(page.locator(f'.entry-select[data-key="{old_name}"]')).to_be_visible()
    await page.get_by_role("button", name="今すぐ同期", exact=True).click()
    await playwright.async_api.expect(page.locator("#loading-indicator")).to_be_hidden()
    await _open_filters(page)
    target_filter = page.locator("#target-filter")
    await playwright.async_api.expect(target_filter).to_have_value("adopted/repo")
    await playwright.async_api.expect(page.get_by_label("期間", exact=True)).to_have_value("8w")
    await page.get_by_label("ワークアイテムを検索", exact=True).fill("")
    await playwright.async_api.expect(page.locator("#wi-mode-search")).to_be_checked()
    await playwright.async_api.expect(page.locator("#pagination-status")).to_contain_text("全2件")
    await page.locator("#clear-filters-button").click()
    await playwright.async_api.expect(page.locator("#wi-mode-search")).to_be_checked()
    await playwright.async_api.expect(page.locator("#entry-list .entry-select").filter(has_text=old_name)).to_be_visible()
    await _open_filters(page)
    for field in ("kind", "state", "period", "answer"):
        await playwright.async_api.expect(page.locator(f"#{field}-filter")).to_have_value("all")
    await playwright.async_api.expect(page.locator("#target-filter")).to_have_value("")
    await playwright.async_api.expect(page.locator("#source-filter")).to_have_value("all")
    await playwright.async_api.expect(page.get_by_label("ワークアイテムを検索", exact=True)).to_have_value("")
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


async def _tab_to_filters(page: playwright.async_api.Page) -> None:
    toolbar = page.locator("#wi-page-toolbar button")
    for index in range(await toolbar.count()):
        if await toolbar.nth(index).is_visible():
            await page.keyboard.press("Tab")
            await playwright.async_api.expect(toolbar.nth(index)).to_be_focused()
    await page.keyboard.press("Tab")
    await playwright.async_api.expect(page.locator("#state-filter")).to_be_focused()


@pytest.mark.parametrize("source", ["toolbar", "empty"])
@pytest.mark.asyncio(loop_scope="session")
async def test_clear_search_preserves_keyboard_position(browser_harness: _BrowserHarness, source: str) -> None:
    page = browser_harness.page
    await _observe_screen_requests(page)
    for width, height in [(1366, 900), (390, 844), (320, 450)]:
        async with _at_viewport(page, width, height):
            await page.goto(browser_harness.base_url + "/")
            await _wait_wi_initial_load(page)
            rows = page.locator("#entry-list .entry-select")
            await playwright.async_api.expect(rows).to_have_count(4)
            search = page.get_by_role("searchbox", name="ワークアイテムを検索", exact=True)
            await search.fill("検索結果にない語" if source == "empty" else "編集対象")
            await playwright.async_api.expect(rows).to_have_count(0 if source == "empty" else 1)
            if source != "empty":
                await page.locator("#wi-mode-search").click()
            button = page.locator("#empty-clear-button" if source == "empty" else "#clear-filters-button")
            await button.focus()
            reads = "() => window.__screenRequests.completed['/api/entries']"
            before = await page.evaluate(reads)
            browser_harness.current_state.publish()
            await page.wait_for_function(f"count => ({reads})() > count", arg=before)
            await playwright.async_api.expect(button).to_be_focused()
            await page.keyboard.press("Enter")
            await playwright.async_api.expect(page.locator("#wi-mode-search")).to_be_checked()
            await playwright.async_api.expect(rows.filter(has_text="awi.md")).to_be_visible()
            await playwright.async_api.expect(search).to_have_value("")
            if source != "empty":
                await playwright.async_api.expect(button).to_be_focused()
            else:
                await playwright.async_api.expect(button).to_be_hidden()
                await playwright.async_api.expect(search).to_be_focused()
                await _tab_to_filters(page)


@pytest.mark.cpu_limit(3.5, reason="3通りの空一覧ボタンでのフォーカス移動を同じサーバーとブラウザーで順に検証する。")
@pytest.mark.parametrize("pressed", [True, False], ids=["pressed", "updated"])
@pytest.mark.asyncio(loop_scope="session")
async def test_empty_list_button_hands_focus_to_search_when_rows_appear(
    browser_harness: _BrowserHarness, pressed: bool
) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    today = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d")
    old = _entry_path(browser_harness.root, "20200101-000000-001.md")
    new = _entry_path(browser_harness.root, f"{today}-000000-001.md")
    cases = (
        ("#empty-all-states-button", "/", "adopted"),
        ("#empty-all-periods-button", "/?view=search&status=active&period=2w", "inbox"),
        ("#empty-create-button", "/?view=search&status=all&period=all", "inbox"),
    )
    for button, query, state in cases:
        for width, height in [(1280, 800), (320, 640)]:
            async with _at_viewport(page, width, height):
                for path in browser_harness.root.glob("2*/*/*.md"):
                    path.unlink()
                text = "---\ntype: awi\nstate: {}\ntarget_repo: example/repo\n---\n\n# 項目\n"
                if pressed and button != "#empty-create-button":
                    old.write_text(text.format(state), encoding="utf-8")
                await page.goto(browser_harness.base_url + query)
                await _wait_connected(page)
                focused = page.locator(button)
                await expect(focused).to_be_visible()
                await focused.focus()
                if pressed and button == "#empty-create-button":
                    await focused.press("Enter")
                    await page.locator("#create-content").fill("# 追加した項目")
                    await page.locator("#create-submit-button").click()
                elif pressed:
                    await focused.press("Enter")
                else:
                    new.write_text(text.format("inbox"), encoding="utf-8")
                    browser_harness.current_state.publish()
                await expect(page.locator("#entry-list .entry-select")).to_have_count(1)
                await expect(focused).to_be_hidden()
                await expect(page.locator("#search-input")).to_be_focused()
                await assert_screen_layout(page)


@routed_responses
@pytest.mark.parametrize(("width", "height"), [(1366, 900), (390, 844), (320, 450)])
@pytest.mark.asyncio(loop_scope="session")
async def test_empty_clear_keeps_focus_on_failure_and_moves_on_success(
    browser_harness: _BrowserHarness, width: int, height: int
) -> None:
    page = browser_harness.page
    await page.set_viewport_size({"width": width, "height": height})
    await page.goto(browser_harness.base_url + "/")
    rows = page.locator("#entry-list .entry-select")
    await playwright.async_api.expect(rows).to_have_count(4)
    search = page.get_by_role("searchbox", name="ワークアイテムを検索", exact=True)
    await search.fill("検索結果にない語")
    button = page.locator("#empty-clear-button")
    await playwright.async_api.expect(button).to_be_visible()

    failures = 0

    async def fail_normal_list(route: playwright.async_api.Route) -> None:
        nonlocal failures
        query = parse_qs(urlsplit(route.request.url).query)
        if "q" not in query and query.get("status") == ["all"] and query.get("period") == ["all"]:
            failures += 1
            await route.fulfill(status=503, json={"message": "一覧を一時取得できません"})
        else:
            await route.continue_()

    await search.focus()
    for _ in range(28):
        if await button.evaluate("element => element === document.activeElement"):
            break
        await page.keyboard.press("Tab")
    await playwright.async_api.expect(button).to_be_focused()
    await playwright.async_api.expect(button).to_be_in_viewport(ratio=1)

    pattern = "**/api/entries?*"
    await page.route(pattern, fail_normal_list)
    await _pause_clock(page)
    await page.keyboard.press("Enter")
    await _step_read_retry(page, lambda: failures)
    error = page.get_by_text("WI一覧を取得できません。", exact=True)
    await playwright.async_api.expect(error).to_be_visible()
    await playwright.async_api.expect(page.locator("#result-status")).to_have_text("一致する項目はありません")
    await playwright.async_api.expect(rows).to_have_count(0)
    await playwright.async_api.expect(button).to_be_in_viewport(ratio=1)
    await playwright.async_api.expect(button).to_be_focused()
    await page.unroute(pattern, fail_normal_list)
    # 操作より先に待ちの時刻が過ぎた状態にする。時計を進めるだけでは、操作の処理と前後して結果が変わる。
    # pyfltr: allow-comment(判断の理由)
    await page.clock.set_system_time(await page.evaluate("Date.now() + 3_000"))
    await page.keyboard.press("Enter")
    await playwright.async_api.expect(rows.filter(has_text="awi.md")).to_be_visible()
    await playwright.async_api.expect(error).to_be_hidden()
    await playwright.async_api.expect(button).to_be_hidden()
    await playwright.async_api.expect(search).to_be_focused()
    await _tab_to_filters(page)


@routed_responses
@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_empty_clear_does_not_steal_focus_after_moving_during_loading(
    browser_harness: _BrowserHarness, fail: bool
) -> None:
    page = browser_harness.page
    await page.set_viewport_size({"width": 320, "height": 450})
    await page.goto(browser_harness.base_url + "/")
    rows = page.locator("#entry-list .entry-select")
    await playwright.async_api.expect(rows).to_have_count(4)
    await page.get_by_role("searchbox", name="ワークアイテムを検索", exact=True).fill("検索結果にない語")
    button = page.locator("#empty-clear-button")
    await playwright.async_api.expect(button).to_be_visible()
    requested = asyncio.Event()
    release = asyncio.Event()
    attempts = 0

    async def pause_list(route: playwright.async_api.Route) -> None:
        nonlocal attempts
        attempts += 1
        requested.set()
        await release.wait()
        if fail:
            await route.fulfill(status=503, json={"message": "一覧を一時取得できません"})
        else:
            await route.continue_()

    await page.route("**/api/entries?*", pause_list)
    await button.focus()
    await page.keyboard.press("Enter")
    next_focus = page.locator("#state-filter")
    try:
        await requested.wait()
        await playwright.async_api.expect(button).to_be_focused()
        await next_focus.focus()
    finally:
        release.set()
    if fail:
        await _wait_read_retry(lambda: attempts)
        await playwright.async_api.expect(page.get_by_text("WI一覧を取得できません。", exact=True)).to_be_visible()
        await playwright.async_api.expect(button).to_be_visible()
    else:
        await playwright.async_api.expect(rows).to_have_count(12)
        await playwright.async_api.expect(button).to_be_hidden()
    await playwright.async_api.expect(next_focus).to_be_focused()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_search_ime_and_pending_input_return_to_normal(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.clock.install()
    await _observe_screen_requests(page)
    await page.goto(browser_harness.base_url + "/")
    await _wait_connected(page)
    await _open_filters(page)
    search = page.get_by_label("ワークアイテムを検索", exact=True)
    request_urls: list[str] = []
    page.on("request", lambda request: request_urls.append(request.url) if "/api/entries?" in request.url else None)
    await search.dispatch_event("compositionstart")
    await search.fill("未確定")
    await page.clock.fast_forward(300)
    assert not [url for url in request_urls if "q=" in url]
    await search.evaluate("element => { element.value = '採用済み'; }")
    await search.dispatch_event("compositionend")
    await page.clock.fast_forward(300)
    await playwright.async_api.expect(page.locator('.entry-select[data-key="adopted.md"]')).to_be_visible()
    await search.fill("不採用")
    await page.get_by_role("radio", name="通常表示", exact=True).check()
    await page.clock.fast_forward(300)
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(4)
    await playwright.async_api.expect(search).to_have_value("")
    held = asyncio.Event()
    release = asyncio.Event()

    async def hold_search(route: playwright.async_api.Route) -> None:
        if "q=" not in route.request.url:
            await route.continue_()
            return
        response = await route.fetch()
        held.set()
        await release.wait()
        await route.fulfill(response=response)

    await page.route("**/api/entries?*", hold_search)
    try:
        await search.fill("不採用")
        await page.clock.fast_forward(300)
        await held.wait()
        await page.get_by_role("radio", name="通常表示", exact=True).check()
        await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(4)
        release.set()
        await _wait_screen_requests_consumed(page, ("wi",))
        await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(4)
        await playwright.async_api.expect(page.locator("#wi-mode-normal")).to_be_checked()
    finally:
        release.set()
        await page.unroute("**/api/entries?*", hold_search)


@pytest.mark.asyncio(loop_scope="session")
async def test_period_filter_is_applied_only_in_search(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    now = datetime.datetime.now()
    names = {days: f"{now - datetime.timedelta(days=days):%Y%m%d-%H%M%S}-001.md" for days in (1, 20, 40)}
    for name in names.values():
        (_entry_path(harness.root, name)).write_text(
            f"---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\nsource: browser\n---\n\n期間の確認 {name}\n",
            encoding="utf-8",
        )
    await page.goto(harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    await _open_filters(page)
    period = page.locator("#period-filter")
    rows = page.locator("#entry-list .entry-select")
    await playwright.async_api.expect(period).to_have_value("all")
    await playwright.async_api.expect(rows.filter(has_text=names[1])).to_have_count(1)
    await playwright.async_api.expect(rows.filter(has_text=names[20])).to_have_count(1)

    await period.select_option("4w")
    await playwright.async_api.expect(rows.filter(has_text=names[20])).to_have_count(1)
    await playwright.async_api.expect(rows.filter(has_text=names[40])).to_have_count(0)
    await period.select_option("8w")
    await playwright.async_api.expect(rows.filter(has_text=names[40])).to_have_count(1)
    await period.select_option("all")
    await playwright.async_api.expect(rows.filter(has_text=names[40])).to_have_count(1)

    await playwright.async_api.expect(rows.filter(has_text="awi.md")).to_have_count(1)

    await page.locator("#clear-filters-button").click()
    await playwright.async_api.expect(period).to_have_value("all")
    await playwright.async_api.expect(rows.filter(has_text=names[20])).to_have_count(1)
    await playwright.async_api.expect(rows.filter(has_text=names[1])).to_have_count(1)
    await playwright.async_api.expect(page.locator("#wi-effective-conditions")).not_to_contain_text("全期間")


@routed_responses
@pytest.mark.cpu_limit(2.5, reason="8通りの状態フィルターでの全期間表示案内を同じサーバーとブラウザーで順に検証する。")
@pytest.mark.asyncio(loop_scope="session")
async def test_empty_list_limited_by_period_offers_all_periods(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.set_viewport_size({"width": 320, "height": 800})
    old_name = f"{datetime.datetime.now() - datetime.timedelta(days=40):%Y%m%d-%H%M%S}-001.md"

    async def empty_recent(route: playwright.async_api.Route) -> None:
        await route.fulfill(
            json={"entries": [], "warnings": [], "pagination": {"page": 1, "page_size": 100, "page_count": 1, "total_count": 0}}
        )

    await page.route("**/api/entries?*period=2w*", empty_recent)
    for state in ("active", "processable", "all", "inbox", "processing", "hold", "adopted", "rejected"):
        stored_state = "inbox" if state in {"active", "processable", "all"} else state
        (_entry_path(harness.root, old_name)).write_text(
            f"---\ntype: awi\nstate: {stored_state}\ntarget_repo: example/repo\nsource: browser\n---\n\n古い対応中の項目\n",
            encoding="utf-8",
        )
        await page.goto(harness.base_url + "/")
        await _open_filters(page)
        await page.locator("#state-filter").select_option(state)
        await page.locator("#period-filter").select_option("2w")
        await playwright.async_api.expect(page.locator("#empty-state")).to_be_visible()
        await playwright.async_api.expect(page.locator("#wi-effective-conditions")).to_contain_text("直近2週間")
        await playwright.async_api.expect(page.locator("#wi-effective-conditions")).to_be_hidden()
        await page.get_by_role("button", name="全期間を表示").click()

        await playwright.async_api.expect(page.locator("#entry-list .entry-select").filter(has_text=old_name)).to_have_count(1)
        await playwright.async_api.expect(page.locator("#period-filter")).to_have_value("all")
        await playwright.async_api.expect(page.locator("#state-filter")).to_have_value(state)
        await playwright.async_api.expect(page.locator("#wi-effective-conditions")).not_to_contain_text("全期間")
        await assert_screen_layout(page)


_ROW_INDEX = "row => [...document.querySelectorAll('#entry-list .entry-select')].indexOf(row)"


async def _answer_last_question(harness: _BrowserHarness) -> None:
    page = harness.page
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    await playwright.async_api.expect(page.locator("#connection-status")).to_be_hidden()
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    await _open_filters(page)

    await page.locator("#answer-filter").select_option("no")
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(1)
    await _open_question(page)
    detail = page.locator("#detail-dialog")
    await detail.locator("#answer-input").fill("回答済みにする")
    await detail.get_by_role("button", name="回答を保存").click()
    await page.get_by_role("status").filter(has_text="回答しました").wait_for(state="visible")


@pytest.mark.parametrize("move_focus", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_detail_closed_before_empty_list_arrives(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch, move_focus: bool
) -> None:
    page = browser_harness.page
    entries = browser_harness.operations.entries_with_warnings
    release = threading.Event()

    def delay_empty_list(filters: dict[str, str]) -> tuple[list[wi_operations.ListEntry], list[dict[str, str]]]:
        result = entries(filters)
        if filters.get("answered") == "no" and not result[0]:
            release.wait()
        return result

    monkeypatch.setattr(browser_harness.operations, "entries_with_warnings", delay_empty_list)
    try:
        await _answer_last_question(browser_harness)
        await page.keyboard.press("Escape")
        await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_be_focused()
        if move_focus:
            await page.locator("#state-filter").focus()
    finally:
        release.set()
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(0)
    await playwright.async_api.expect(page.locator("#state-filter" if move_focus else "#clear-filters-button")).to_be_focused()


@pytest.mark.asyncio(loop_scope="session")
async def test_detail_focus_falls_back_after_answer_filter_and_delete(
    browser_harness: _BrowserHarness,
) -> None:
    page = browser_harness.page
    await _answer_last_question(browser_harness)
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(0)
    await page.keyboard.press("Escape")
    await playwright.async_api.expect(page.locator("#clear-filters-button")).to_be_focused()

    await page.locator("#clear-filters-button").click()
    awi_row = page.locator('#entry-list .entry-select[data-kind="awi"]').filter(has_text="awi.md")
    rows = page.locator("#entry-list .entry-select")
    next_key = await rows.nth(await awi_row.evaluate(_ROW_INDEX) + 1).get_attribute("data-key")
    await awi_row.click()
    detail = page.locator("#detail-dialog")
    await _open_detail_more_if_needed(page, "#delete-button")
    await detail.get_by_role("button", name="削除").click()
    delete_dialog = page.get_by_role("dialog", name="削除の確認")
    await delete_dialog.get_by_role("button", name="削除する").click()
    await playwright.async_api.expect(awi_row).to_have_count(0)
    if await detail.is_visible():
        await page.keyboard.press("Escape")
    await playwright.async_api.expect(page.locator(f'#entry-list .entry-select[data-key="{next_key}"]')).to_be_focused()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("theme", ["light", "dark"])
async def test_work_item_filter_fit_order_and_computed_contrast(
    browser_harness: _BrowserHarness, theme: Literal["light", "dark"]
) -> None:
    page = browser_harness.page
    await page.emulate_media(color_scheme=theme)
    await page.set_viewport_size({"width": 1280, "height": 800})
    await page.goto(browser_harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    await _open_filters(page)
    metrics = await page.evaluate("""() => {
      const select = document.querySelector('#state-filter');
      const label = document.querySelector('label[for="state-filter"]');
      const canvas = document.createElement('canvas');
      const ctx = canvas.getContext('2d');
      ctx.font = getComputedStyle(select).font;
      const valueWidth = ctx.measureText(select.selectedOptions[0].textContent).width;
      const rgb = value => value.match(/[\\d.]+/g).slice(0, 3).map(Number);
      const luminance = value => rgb(value).map(channel => {
        const v = channel / 255;
        return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
      }).reduce((sum, channel, index) => sum + channel * [0.2126, 0.7152, 0.0722][index], 0);
      const contrast = (first, second) => {
        const values = [luminance(first), luminance(second)].sort((a, b) => b - a);
        return (values[0] + 0.05) / (values[1] + 0.05);
      };
      const secondary = document.querySelector('#wi-state-counts');
      const search = document.querySelector('#search-input');
      const row = document.querySelector('#entry-list .entry-select');
      return {
        fits: select.clientWidth >= valueWidth + 32,
        clientWidth: select.clientWidth,
        valueWidth,
        sidebarWidth: select.closest('.filters').clientWidth,
        labelAbove: label.getBoundingClientRect().bottom <= select.getBoundingClientRect().top,
        filterBeforeList: Boolean(search.compareDocumentPosition(row) & Node.DOCUMENT_POSITION_FOLLOWING),
        textContrast: contrast(getComputedStyle(secondary).color, getComputedStyle(document.body).backgroundColor),
        borderContrast: contrast(getComputedStyle(select).borderTopColor, getComputedStyle(select).backgroundColor)
      };
    }""")
    assert metrics["fits"] and metrics["labelAbove"] and metrics["filterBeforeList"], metrics
    assert metrics["textContrast"] >= 4.5
    assert metrics["borderContrast"] >= 3


@pytest.mark.asyncio(loop_scope="session")
async def test_cooldown_filter_matches_the_status_badge(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    now = datetime.datetime.now(datetime.UTC)
    entries = {
        "cooling.md": ("inbox", now + datetime.timedelta(days=1)),
        "expired.md": ("inbox", now - datetime.timedelta(days=1)),
        "held.md": ("hold", now + datetime.timedelta(days=1)),
    }
    for name, (state, until) in entries.items():
        _entry_path(harness.root, name).write_text(
            f"---\ntype: awi\nstate: {state}\ntarget_repo: example/repo\ncooldown_until: '{until.isoformat()}'\n---\n\n"
            f"cooldownの確認 {name}\n",
            encoding="utf-8",
        )
    await page.goto(harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    await _open_filters(page)
    await page.locator("#state-filter").select_option("all")
    rows = page.locator("#entry-list .entry-select")
    expect = playwright.async_api.expect
    cooldown = page.get_by_label("cooldown", exact=True)

    await cooldown.select_option("yes")
    await expect(rows.filter(has_text="cooling.md")).to_have_count(1)
    await expect(rows).to_have_count(1)
    await expect(page.locator("#wi-effective-conditions")).to_contain_text("cooldown: yes")
    await cooldown.select_option("no")
    await expect(rows.filter(has_text="cooling.md")).to_have_count(0)
    await expect(rows.filter(has_text="expired.md")).to_have_count(1)
    await expect(rows.filter(has_text="held.md")).to_have_count(1)
    await page.locator("#clear-filters-button").click()
    await expect(cooldown).to_have_value("all")
