import json
import re
from pathlib import Path
from typing import Any

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import sessions_models, usage_routes
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_sessions_support import _append_jsonl, _wait_record_notification
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _observe_screen_requests,
    _wait_screen_requests_consumed,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect


async def _selection(page: playwright.async_api.Page) -> str:
    return await page.evaluate("getSelection().toString()")


async def _hold(page: playwright.async_api.Page, target: playwright.async_api.Locator) -> None:
    await target.hover()
    await page.mouse.down()


def _speech(role: str, text: str) -> dict[str, Any]:
    return {"type": role, "timestamp": "2026-09-04T00:00:01Z", "cwd": "/home/aki/kept", "message": {"content": text}}


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("view", ["conversation", "all"])
@pytest.mark.parametrize("omitted", [False, True], ids=["whole", "tail-only"])
async def test_arriving_speech_keeps_the_selection_press_and_disclosure(
    screen_harness: _ScreenHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, omitted: bool, view: str
) -> None:
    if omitted:
        monkeypatch.setattr(sessions_models, "DETAIL_RECORD_BYTES", 2600)
    path = tmp_path / "claude" / "projects" / "-home-aki-kept" / "kept.jsonl"
    speeches = [_speech("user" if number % 2 else "assistant", f"発話{number}" + "。" * 40) for number in range(12)]
    queue = await serve_sessions.subscribe(screen_harness.sessions_context.state)
    _append_jsonl(path, speeches)
    await _wait_record_notification(screen_harness, queue, path)
    page = screen_harness.page
    await page.set_viewport_size({"width": 1280, "height": 400})
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator(f"#sessions .session-item[data-path={json.dumps(str(path))}]").click()
    if view == "all":
        await page.locator("#session-conversation").uncheck()
    detail = page.locator("#detail")

    def event(number: int) -> playwright.async_api.Locator:
        return detail.locator("details.event", has_text=f"発話{number}。")

    async def arrive(number: int) -> None:
        _append_jsonl(path, [_speech("assistant", f"発話{number}" + "。" * 40)])
        await _expect(event(number)).to_have_count(1)

    await _expect(detail.locator(".session-omitted")).to_have_count(int(omitted))
    await event(9).locator(":scope > summary").click()
    await _expect(event(9)).not_to_have_attribute("open", "")
    await page.locator("#session-search").fill("発話10")
    body = event(10).locator("pre, .event-markdown")
    await body.select_text()
    selected = await _selection(page)
    assert "発話10。" in selected
    for number in (12, 13):
        await arrive(number)
        assert await _selection(page) == selected
    await _expect(event(9)).not_to_have_attribute("open", "")
    await _expect(event(10)).to_have_class(re.compile("event-search-match"))
    assert await page.evaluate("CSS.highlights.get('session-search').size") == 1
    line = await event(10).get_attribute("data-record-line")
    assert await event(10).locator(".event-link").get_attribute("href") == await page.evaluate(
        "line => { const url = new URL(location.href); url.searchParams.set('line', line); url.searchParams.set('ordinal', '0');"
        " return url.href; }",
        line,
    )

    await event(11).evaluate("node => node.scrollIntoView({block: 'center'})")
    await _hold(page, event(11).locator(":scope > summary .event-kind"))
    await arrive(14)
    await page.mouse.up()
    await _expect(event(11)).not_to_have_attribute("open", "")


@pytest.mark.asyncio(loop_scope="session")
async def test_other_session_changes_keep_the_selection_and_press(screen_harness: _ScreenHarness, tmp_path: Path) -> None:
    projects = tmp_path / "claude" / "projects"
    kept = projects / "-home-aki-kept" / "kept.jsonl"
    _append_jsonl(kept, [_speech("user", "残る会話")])
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    item = page.locator(f"#sessions .session-item[data-path={json.dumps(str(kept))}]")
    host = item.locator(".session-host")
    await _expect(item).to_be_visible()

    async def arrive(name: str) -> None:
        added = projects / f"-home-aki-{name}" / f"{name}.jsonl"
        _append_jsonl(added, [{**_speech("user", "届いた会話"), "cwd": f"/home/aki/{name}"}])
        await _expect(page.locator("#sessions .session-cwd", has_text=f"aki/{name}")).to_have_count(1)

    await host.select_text()
    selected = await _selection(page)
    assert selected
    await arrive("first")
    assert await _selection(page) == selected
    await _hold(page, item.locator(".session-cwd"))
    await arrive("second")
    await page.mouse.up()
    await _expect(page.locator("#detail")).to_contain_text("残る会話")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_updates_keep_the_pressed_reference(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    parent = _entry_path(harness.root, "parent.md")

    def write(note: str) -> None:
        parent.write_text(
            f"---\ntype: awi\nstate: inbox\ndepends_on: [child.md]\nnote: {note}\n---\n\n親の本文\n", encoding="utf-8"
        )

    write("最初の値")
    _entry_path(harness.root, "child.md").write_text("---\ntype: awi\nstate: inbox\n---\n\n子の本文\n", encoding="utf-8")
    await _observe_screen_requests(page)
    await page.goto(harness.base_url + "/?filename=parent.md")
    metadata = page.locator("#detail-metadata")
    link = metadata.get_by_role("link", name="child.md")
    await _expect(link).to_be_visible()
    reference = page.locator(".wi-reference-dialog")

    await _hold(page, link)
    async with page.expect_response(re.compile(r"/api/entries/parent\.md")):
        await page.evaluate("window.dispatchEvent(new Event('focus'))")
    await _wait_screen_requests_consumed(page, ("/api/events",))
    await page.mouse.up()
    await _expect(reference).to_contain_text("子の本文")
    await page.keyboard.press("Escape")
    await _expect(reference).to_have_count(0)

    await _hold(page, link)
    write("変えた値")
    await page.evaluate("window.dispatchEvent(new Event('focus'))")
    await _expect(metadata).to_contain_text("変えた値")
    await page.mouse.up()
    await _expect(reference).to_contain_text("子の本文")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_settings_reload_keeps_the_selected_path(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.clock.install()
    await _observe_screen_requests(page)
    await page.goto(screen_harness.base_url + "/settings")
    await page.locator('#settings-group-links button[data-group="other"]').click()
    block = page.locator("#screen-settings [data-path]").first
    for opened, part in ((False, ".settings-current-values"), (True, ".settings-row-body p")):
        if opened:
            await block.locator("summary").click()
        await block.locator(part).first.select_text()
        selected = await _selection(page)
        assert selected
        async with page.expect_response(re.compile("/api/settings")):
            await page.clock.fast_forward(30_100)
        await _wait_screen_requests_consumed(page, ())
        assert await _selection(page) == selected


@pytest.mark.asyncio(loop_scope="session")
async def test_changed_payg_amount_keeps_the_keyboard_position(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    used = 5.0

    def budgets() -> dict[str, dict[str, float]]:
        return {engine: {"budget_usd": 20, "used_usd": used} for engine in ("claude", "codex")}

    async def rate(_host: str) -> dict[str, dict[str, object]]:
        return {"rate": {"jpy_per_usd": 150, "reference_date": "2026-12-02"}}

    async def update() -> None:
        await screen_harness.prepare_values()
        await page.evaluate("document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'usage'}}))")

    monkeypatch.setattr(usage_routes, "_payg_budgets", budgets)
    screen_harness.observations.register("rate", rate, 1800)
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    readings = page.locator("#usage-payg .metric-reading[data-tooltip]")
    await _expect(readings).to_have_count(2)
    await readings.first.focus()
    used = 6.0
    await update()
    await _expect(readings.first).to_contain_text("USD 6")
    await _expect(readings.first).to_be_focused()
    await page.keyboard.press("Tab")
    await _expect(readings.last).to_be_focused()
