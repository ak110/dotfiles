import asyncio
import json
import typing
from urllib.parse import parse_qsl, urlsplit

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import wi_routes
from agent_toolkit._testing.serve_browser_harness_support import _browser_harness_fixture  # noqa: F401
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _CountedRoute,
    _observe_screen_requests,
    _open_filters,
    _wait_connected,
    _wait_read_retry,
    _wait_screen_requests_consumed,
    _wait_wi_initial_load,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect


def _query(url: str) -> dict[str, str]:
    return dict(parse_qsl(urlsplit(url).query))


def _shown_list(request: playwright.async_api.Request) -> bool:
    """表示していない側の一覧は、`view=`を付けて裏で取り直される。 pyfltr: allow-comment(判断の理由)"""
    return urlsplit(request.url).path == "/api/entries" and "view" not in _query(request.url)


def _shown_list_with(expected: dict[str, str]) -> typing.Callable[[playwright.async_api.Request], bool]:
    """購読のつなぎ直しと前の条件の取得も同じ経路を使うため、条件で操作の要求を見分ける。 pyfltr: allow-comment(判断の理由)"""
    return lambda request: _shown_list(request) and _query(request.url) == expected


async def _options(page: playwright.async_api.Page) -> list[str]:
    return await page.locator("#target-filter option").evaluate_all("options => options.map(option => option.value)")


@routed_responses
@pytest.mark.parametrize(
    ("background", "refused"), [("/api/repos", False), ("/api/entries", True)], ids=["repos-arrive", "entries-refused"]
)
@pytest.mark.asyncio(loop_scope="session")
async def test_late_answers_to_earlier_conditions_do_not_replace_the_latest(
    browser_harness: _BrowserHarness, background: str, refused: bool
) -> None:
    harness, page = browser_harness, browser_harness.page
    _entry_path(harness.root, "other-rejected.md").write_text(
        "---\ntype: awi\nstate: rejected\ntarget_repo: other/repo\n---\n\n# 別のリポジトリ\n", encoding="utf-8"
    )
    await _observe_screen_requests(page)
    await page.goto(harness.base_url + "/")
    await _wait_wi_initial_load(page)
    await _open_filters(page)
    await _wait_screen_requests_consumed(page, ("wi",))
    release = asyncio.Event()
    held: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

    async def hold(route: playwright.async_api.Route) -> None:
        url = route.request.url
        path, status = urlsplit(url).path, _query(url).get("status", "")
        if "view" in _query(url) or status == "rejected" or (status == "all" and path != background):
            await route.continue_()
            return
        response = await route.fetch()
        held.put_nowait((path, status))
        await release.wait()
        if refused:
            await route.fulfill(status=403, json={"error": "前の条件の失敗"})
        else:
            await route.fulfill(response=response)

    await page.route("**/api/repos?*", hold)
    await page.route("**/api/entries?*", hold)
    rows = page.locator("#entry-list .entry-select")
    try:
        harness.current_state.publish()
        assert await held.get() == (background, "all")
        await page.locator("#state-filter").select_option("adopted")
        assert {await held.get(), await held.get()} == {("/api/entries", "adopted"), ("/api/repos", "adopted")}
        await page.locator("#state-filter").select_option("rejected")
        await _expect(page.locator('#target-filter option[value="other/repo"]')).to_have_count(1)
        await page.locator("#target-filter").select_option("other/repo")
        await _expect(rows).to_have_text(["other-rejected.md"])
    finally:
        release.set()
    await _wait_screen_requests_consumed(page, ("wi",))
    await _expect(rows).to_have_text(["other-rejected.md"])
    await _expect(page.locator("#result-status")).to_have_text("1件を表示")
    assert await _options(page) == ["", "other/repo", "rejected/repo"]
    await _expect(page.locator("#state-filter")).to_have_value("rejected")
    await _expect(page.locator("#target-filter")).to_have_value("other/repo")
    await _expect(page.locator("#entry-list")).to_have_attribute("aria-busy", "false")
    await _expect(page.locator("#operation-notice")).to_be_hidden()
    await _expect(page.locator("#update-status")).to_be_hidden()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_failed_repository_candidates_keep_the_choice_and_load_the_list(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    await _wait_connected(page)
    await _open_filters(page)
    await _expect(page.locator('#target-filter option[value="adopted/repo"]')).to_have_count(1)
    await page.locator("#target-filter").select_option("adopted/repo")
    before = await _options(page)
    failing = _CountedRoute(lambda route: route.fulfill(status=503, json={"error": "候補の失敗"}))
    await page.route("**/api/repos?*", failing)
    async with page.expect_response(
        lambda response: _shown_list(response.request) and _query(response.url)["status"] == "adopted"
    ):
        await page.locator("#state-filter").select_option("adopted")
    await _wait_read_retry(lambda: failing.count)
    await _expect(page.locator("#update-status").get_by_role("status")).to_have_text("リポジトリ候補を取得できません。")
    await _expect(page.locator("#entry-list .entry-select")).to_have_text(["adopted.md"])
    await _expect(page.locator("#target-filter")).to_have_value("adopted/repo")
    assert await _options(page) == before


@pytest.mark.asyncio(loop_scope="session")
async def test_every_condition_is_sent_and_a_change_returns_to_the_first_page(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wi_routes, "_ENTRY_PAGE_SIZE", 2)
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/?view=search&status=active")
    await _expect(page.locator("#pagination-status")).to_contain_text("ページ 1 / 2")
    await _expect(page.locator('#target-filter option[value="example/repo"]')).to_have_count(1)
    expected = {"type": "all", "status": "active", "answered": "all", "period": "all"}
    async with page.expect_request(_shown_list_with({**expected, "page": "2"})):
        await page.locator("#next-page-button").click()
    await _expect(page.locator("#pagination-status")).to_contain_text("ページ 2 / 2")
    for field, name, value in (
        ("kind", "type", "awi"),
        ("target", "target_repo", "example/repo"),
        ("state", "status", "adopted"),
        ("period", "period", "4w"),
        ("answer", "answered", "yes"),
        ("source", "source", "human"),
        ("merge-pending", "merge_pending", "yes"),
        ("cooldown", "cooldown", "yes"),
        ("priority", "priority", "high"),
    ):
        expected[name] = value
        async with page.expect_request(_shown_list_with({**expected, "page": "1"})):
            await page.locator(f"#{field}-filter").select_option(value)
    await _expect(page.locator("#wi-mode-search")).to_be_checked()
    await _expect(page.locator("#answer-filter")).to_be_enabled()
    await _expect(page.locator("#wi-effective-conditions")).to_have_text(
        "state: adopted、直近4週間、type: awi、answered: yes、target_repo: example/repo、source: human、merge_branch: yes、"
        "cooldown: yes、priority: high"
    )
    cleared = {"type": "all", "status": "all", "answered": "all", "period": "all", "page": "1"}
    async with page.expect_request(_shown_list_with(cleared)):
        await page.locator("#clear-filters-button").click()
    for field in ("merge-pending", "cooldown", "priority"):
        await _expect(page.locator(f"#{field}-filter")).to_have_value("all")


@pytest.mark.asyncio(loop_scope="session")
async def test_empty_list_explains_the_conditions_and_offers_the_next_action(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    last = _entry_path(harness.root, "awi.md")
    for path in harness.root.rglob("*.md"):
        if path != last:
            path.unlink()
    message, actions = page.locator("#empty-state-message"), page.locator("#empty-state button:visible")
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    await page.locator('.entry-select[data-key="awi.md"]').click()
    await _expect(page.locator("#detail-dialog")).to_be_visible()
    last.unlink()
    harness.current_state.publish()
    await _expect(page.locator("#detail-dialog")).to_be_hidden()
    await _expect(message).to_have_text("対応中の項目はありません。")
    await _expect(actions).to_have_text(["すべての状態を表示"])
    await _expect(actions).to_be_focused()
    await actions.click()
    await _expect(message).to_have_text("項目はまだありません。")
    await _expect(actions).to_have_text(["項目を追加"])
    await actions.click()
    await _expect(page.locator("#create-dialog")).to_be_visible()
    await page.keyboard.press("Escape")
    await _expect(page.locator("#create-dialog")).to_be_hidden()
    await _expect(actions).to_be_focused()
    for field, value, text, offered in (
        ("state", "active", "対応中の項目はありません。", ["すべての状態を表示"]),
        ("period", "2w", "直近2週間に作成された対応中の項目はありません。", ["すべての状態を表示", "全期間を表示"]),
        ("state", "all", "直近2週間に作成された項目はありません。", ["全期間を表示"]),
        ("kind", "awi", "条件に一致する項目はありません。", ["全期間を表示"]),
    ):
        await page.locator(f"#{field}-filter").select_option(value)
        await _expect(message).to_have_text(text)
        await _expect(actions).to_have_text(offered)


@pytest.mark.asyncio(loop_scope="session")
async def test_open_page_notifies_each_new_agent_post_once(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness, page = browser_harness, browser_harness.page
    answer: list[typing.Any] = [[], []]
    monkeypatch.setattr(harness.operations, "notification_entries", lambda: tuple(answer))
    await page.add_init_script(
        """window.notices = [];
        window.tags = [];
        window.Notification = class { static permission = 'granted'; };
        ServiceWorkerRegistration.prototype.showNotification = async (title, options) => {
          window.notices.push([title, options.body, options.data.url]);
          window.tags.push(options.tag);
        };"""
    )

    def thread(name: str, asked: list[str], current: str | None, state: str = "inbox", path: str = "") -> dict[str, typing.Any]:
        row = {"kind": "uwi", "state": state, "filename": name, "answered": current is None, "question_posts": asked}
        return (
            row | {"notify_posts": [current] if current else [], "first_post": "q1"} | ({"notice_path": path} if path else {})
        )

    async def scan(*rows: dict[str, typing.Any], shown: int) -> None:
        answer[0] = list(rows)
        async with page.expect_response("**/api/uwi-notices") as read:
            harness.current_state.publish()
        assert json.loads(await (await read.value).text())["entries"] == list(rows)
        await _wait_screen_requests_consumed(page, ("wi",))
        await page.wait_for_function("shown => window.notices.length >= shown", arg=shown)

    def hidden_month(current: str) -> dict[str, typing.Any]:
        return thread("dec.md", ["q1", current], current, path="2026/12/dec.md")

    answer[:] = [
        [thread("base.md", ["q1"], "q1"), thread("answered.md", ["q1"], None)],
        [{"filename": "uncertain.md"}, {"filename": "12", "unreadable_directory": "2026/12"}],
    ]
    await _observe_screen_requests(page, "/api/uwi-notices")
    await page.goto(harness.base_url + "/")
    await _wait_wi_initial_load(page)
    await scan(thread("answered.md", ["q1"], "q1"), shown=0)
    await scan(thread("base.md", ["q1"], None), thread("closed.md", ["q1"], "q1", "adopted"), shown=0)
    await scan(thread("fresh.md", ["q1"], "q1"), shown=1)
    await scan(thread("base.md", ["q1", "q2"], "q2", "processing"), shown=2)
    await scan(thread("base.md", ["q1", "q2"], "q2"), shown=2)
    answer[1] = []
    await scan(thread("uncertain.md", ["q1"], "q1"), hidden_month("q1"), shown=2)
    await scan(thread("uncertain.md", ["q1", "q2"], "q2"), hidden_month("q2"), shown=4)
    assert await page.evaluate("window.notices") == [
        ["新規未回答UWI", "fresh.md", "./?filename=fresh.md"],
        ["UWIに新しい投稿", "base.md", "./?filename=base.md"],
        ["UWIに新しい投稿", "uncertain.md", "./?filename=uncertain.md"],
        ["UWIに新しい投稿", "dec.md", "./?filename=dec.md"],
    ]
    await scan(thread("base.md", ["q1", "q2", "q3"], "q3"), shown=5)
    tags = await page.evaluate("window.tags")
    assert all(tags) and len(set(tags)) == 5
    answer[0] = []
    await page.reload()
    await _wait_wi_initial_load(page)
    await scan(thread("base.md", ["q1", "q2"], "q2"), shown=1)
    assert await page.evaluate("window.tags") == [tags[1]]
