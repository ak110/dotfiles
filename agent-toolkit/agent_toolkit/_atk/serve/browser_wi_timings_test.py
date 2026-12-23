import json

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _hold_event_subscription,
    _observe_screen_requests,
    _wait_connected,
    _wait_screen_requests_consumed,
)
from agent_toolkit._testing.serve_browser_wi_support import _POST_APPROVAL_UWI, _entry_path

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.asyncio(loop_scope="session")
async def test_answer_save_records_whole_operation_linked_to_requests(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.add_init_script("Object.defineProperty(navigator, 'sendBeacon', {value: undefined})")

    sent: list[dict] = []
    page.on(
        "request",
        lambda request: (
            sent.extend(json.loads(request.post_data or "{}").get("records", []))
            if request.url.endswith("/api/timings")
            else None
        ),
    )
    path = _entry_path(harness.root, "target.md")
    path.write_text(_POST_APPROVAL_UWI, encoding="utf-8")
    await page.goto(f"{harness.base_url}/?filename=target.md")
    detail = page.locator("#detail-dialog")
    await detail.wait_for(state="visible")
    footer = detail.locator("#detail-footer")
    await footer.locator("#answer-choices button").first.click()
    await footer.locator("#save-answer-button").click()
    await playwright.async_api.expect(detail.locator("#detail-announcement")).to_contain_text("採用済みへ移しました。")
    async with page.expect_request(
        lambda request: request.url.endswith("/api/timings") and '"mutation:answer"' in (request.post_data or ""),
        timeout=30000,
    ):
        await page.evaluate("() => window.dispatchEvent(new Event('pagehide'))")
    records = list(sent)
    operation = next(record for record in records if record.get("operation") == "mutation:answer")
    assert (operation["kind"], operation["outcome"], operation["trigger"]) == ("operation", "ok", "click")
    linked = [
        record for record in records if record.get("operation_id") == operation["operation_id"] and record is not operation
    ]
    routes = {record.get("route") for record in linked}
    # 送った結果はその応答で表示し、一覧の取り直しを待たない。  pyfltr: allow-comment
    assert routes == {"/api/entries/answer"}
    assert all(isinstance(record.get("request_id"), str) and record["request_id"] for record in linked)
    saved = next(record for record in linked if record.get("route") == "/api/entries/answer")
    assert operation["total_ms"] >= saved["fetch_ms"]
    assert all("?" not in record.get("route", "") for record in records)
    assert all(record["fetch_ms"] >= 0 and record["render_ms"] >= 0 for record in linked if "fetch_ms" in record)


@pytest.mark.asyncio(loop_scope="session")
async def test_initial_load_fetches_list_once_after_subscription(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await _observe_screen_requests(page)
    # pyfltr: allow-comment 表示していない「判断待ち」の一覧は、切り替えに備えて裏で用意するため、表示中の一覧だけを数える。
    count_list_fetches = (
        "() => Object.entries(window.__screenRequests.completedByUrl)"
        ".filter(([url]) => new URL(url).pathname === '/api/entries' && new URL(url).searchParams.get('view') === 'normal')"
        ".reduce((total, [, count]) => total + count, 0)"
    )
    # pyfltr: allow-comment 合図が初期取得の待ちに間に合うかは負荷で変わるため、合図を遅らせて取り直しの経路に固定する。
    async with _hold_event_subscription(page, "/api/events"):
        await page.goto(harness.base_url + "/")
        await page.locator("#entry-list .entry-row").first.wait_for(state="visible")
        await page.wait_for_function("() => window.__screenRequests.pending === 0")
        assert await page.evaluate(count_list_fetches) == 1
    await _wait_connected(page)
    await _wait_screen_requests_consumed(page, ("/api/events",))
    # pyfltr: allow-comment 遅れた合図の後は、待つ間の変更を取りこぼさないよう一覧を1回だけ取り直す。
    assert await page.evaluate(count_list_fetches) == 2
    _entry_path(harness.root, "after-subscription.md").write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\nsource: browser\n---\n\n購読後に追加した項目\n",
        encoding="utf-8",
    )
    harness.current_state.publish()
    await page.locator("#entry-list .entry-select").filter(has_text="after-subscription.md").wait_for(state="visible")
