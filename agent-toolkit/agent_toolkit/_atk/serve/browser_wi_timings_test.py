import asyncio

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
    browser_timing_records,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _POST_APPROVAL_UWI, _entry_path

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.asyncio(loop_scope="session")
async def test_answer_save_records_whole_operation_linked_to_requests(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    path = _entry_path(harness.root, "target.md")
    path.write_text(_POST_APPROVAL_UWI, encoding="utf-8")
    await page.goto(f"{harness.base_url}/?filename=target.md")
    detail = page.locator("#detail-dialog")
    await detail.wait_for(state="visible")
    footer = detail.locator("#detail-footer")
    await footer.locator("#answer-choices button").first.click()
    await footer.locator("#save-answer-button").click()
    await playwright.async_api.expect(detail.locator("#detail-announcement")).to_contain_text("採用済みへ移しました。")
    await page.evaluate("() => window.dispatchEvent(new Event('pagehide'))")
    records: list[dict] = []
    async with asyncio.timeout(15):
        # 操作と要求の計測は別々に送られることがあり、届く順は決まらない。 pyfltr: allow-comment(判断の理由)
        while not (
            any(record["operation"] == "mutation:answer" for record in records)
            and any(record.get("route") == "/api/entries/answer" for record in records)
        ):
            await asyncio.sleep(0.05)
            records = browser_timing_records(harness.root / "state" / "serve" / "timings.jsonl")
    operation = next(record for record in records if record.get("operation") == "mutation:answer")
    assert (operation["kind"], operation["outcome"], operation["trigger"]) == ("operation", "ok", "click")
    linked = [
        record for record in records if record.get("operation_id") == operation["operation_id"] and record is not operation
    ]
    routes = {record.get("route") for record in linked}
    assert routes == {"/api/entries/answer"}
    assert all(isinstance(record.get("request_id"), str) and record["request_id"] for record in linked)
    saved = next(record for record in linked if record.get("route") == "/api/entries/answer")
    assert operation["total_ms"] >= saved["fetch_ms"]
    assert all("?" not in record.get("route", "") for record in records)
    assert all(record["fetch_ms"] >= 0 and record["render_ms"] >= 0 for record in linked if "fetch_ms" in record)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_initial_load_fetches_list_once_after_subscription(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await _observe_screen_requests(page)
    count_list_fetches = (
        "() => Object.entries(window.__screenRequests.completedByUrl)"
        ".filter(([url]) => new URL(url).pathname === '/api/entries' && new URL(url).searchParams.get('view') === 'normal')"
        ".reduce((total, [, count]) => total + count, 0)"
    )
    async with _hold_event_subscription(page, "/api/events"):
        await page.goto(harness.base_url + "/")
        await page.locator("#entry-list .entry-row").first.wait_for(state="visible")
        await page.wait_for_function("() => window.__screenRequests.pending === 0")
        assert await page.evaluate(count_list_fetches) == 1
    await _wait_connected(page)
    await _wait_screen_requests_consumed(page, ("/api/events",))
    assert await page.evaluate(count_list_fetches) == 2
    _entry_path(harness.root, "after-subscription.md").write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\nsource: browser\n---\n\n購読後に追加した項目\n",
        encoding="utf-8",
    )
    harness.current_state.publish()
    await page.locator("#entry-list .entry-select").filter(has_text="after-subscription.md").wait_for(state="visible")


_TIMED_UPDATES = """async () => {
    const {beginOperation, timedFetch} = await import("/static/common.js");
    const now = performance.now.bind(performance);
    const frames = [];
    let waited = 0;
    let hidden = false;
    performance.now = () => now() + waited;
    window.requestAnimationFrame = frame => frames.push(frame);
    Object.defineProperty(document, "hidden", {configurable: true, get: () => hidden});
    const show = value => {
        hidden = !value;
        document.dispatchEvent(new Event("visibilitychange"));
    };
    const tick = () => new Promise(resolve => setTimeout(resolve, 0));
    for (const name of ["visible", "hidden", "hiding"]) {
        if (name === "hidden") show(false);
        await (await timedFetch("test", "/api/usage/payg-hosts", {}, {operation: `fetch:${name}`})).json();
        beginOperation("test", `operation:${name}`).end();
        await tick();
        if (name === "hiding") show(false);
        waited += 100_000;
        show(true);
        for (const frame of frames.splice(0)) frame();
    }
    window.dispatchEvent(new Event("pagehide"));
}"""


@pytest.mark.asyncio(loop_scope="session")
async def test_time_spent_hidden_is_not_counted_as_drawing(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    await _wait_connected(page)
    await page.evaluate(_TIMED_UPDATES)
    log = browser_harness.root / "state" / "serve" / "timings.jsonl"
    records: dict[str, dict] = {}
    async with asyncio.timeout(15):
        while len(records) < 6:
            await asyncio.sleep(0.05)
            records = {record["operation"]: record for record in browser_timing_records(log) if record["screen"] == "test"}
    assert records["fetch:visible"]["render_ms"] >= 100_000
    assert records["operation:visible"]["total_ms"] >= 100_000
    for name in ("hidden", "hiding"):
        assert "render_ms" not in records[f"fetch:{name}"]
        assert records[f"fetch:{name}"]["total_ms"] < 100_000
        assert records[f"operation:{name}"]["total_ms"] < 100_000
