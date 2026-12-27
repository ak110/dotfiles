import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import sessions_models, usage_routes
from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
    _valid_diagram_markdown,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measured_box
from agent_toolkit._testing.serve_browser_mermaid_support import MERMAID_CDN_URL, route_mermaid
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
    await page.locator("#session-context").select_text()
    selected = await _selection(page)
    assert "/home/aki/kept" in selected
    await arrive(12)
    assert await _selection(page) == selected
    await event(9).locator(":scope > summary").click()
    await _expect(event(9)).not_to_have_attribute("open", "")
    await page.locator("#session-search").fill("発話10")
    body = event(10).locator("pre, .event-markdown")
    await body.select_text()
    selected = await _selection(page)
    assert "発話10。" in selected
    for number in (13, 14):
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
    await arrive(15)
    await page.mouse.up()
    await _expect(event(11)).not_to_have_attribute("open", "")


@pytest.mark.asyncio(loop_scope="session")
async def test_other_session_changes_keep_the_selection_and_press(screen_harness: _ScreenHarness, tmp_path: Path) -> None:
    projects = tmp_path / "claude" / "projects"
    kept = projects / "-home-aki-kept" / "kept.jsonl"
    _append_jsonl(kept, [_speech("user", "残る会話")])
    page = screen_harness.page
    await _observe_screen_requests(page)
    await page.goto(screen_harness.base_url + "/sessions")
    item = page.locator(f"#sessions .session-item[data-path={json.dumps(str(kept))}]")
    host = item.locator(".session-host")
    await _expect(item).to_be_visible()

    def added(name: str) -> playwright.async_api.Locator:
        return page.locator("#sessions .session-cwd", has_text=f"aki/{name}")

    def add(name: str) -> None:
        path = projects / f"-home-aki-{name}" / f"{name}.jsonl"
        speech = {**_speech("user", "届いた会話"), "cwd": f"/home/aki/{name}", "timestamp": "2026-09-05T00:00:01Z"}
        _append_jsonl(path, [speech])

    await host.select_text()
    selected = await _selection(page)
    assert selected
    add("first")
    await _expect(added("first")).to_have_count(1)
    assert await _selection(page) == selected
    box = await measured_box(item)
    await _hold(page, item.locator(".session-cwd"))
    async with page.expect_response("**/api/sessions/list"):
        add("second")
    await _wait_screen_requests_consumed(page, ())
    assert await measured_box(item) == box, "新しい会話が上に届いても、押している行は動かない"
    await page.mouse.up()
    await _expect(page.locator("#detail")).to_contain_text("残る会話")
    await _expect(added("second")).to_have_count(1)
    after = await measured_box(item)
    assert box is not None and after is not None and after["y"] > box["y"]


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
    await _observe_screen_requests(page, "/api/entries/parent.md")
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
    await _observe_screen_requests(page, "/api/settings")
    await page.goto(screen_harness.base_url + "/settings")
    await page.locator('#settings-group-links button[data-group="other"]').click()
    path = page.locator("#screen-settings [data-path]").first

    async def keeps(target: playwright.async_api.Locator) -> None:
        await target.select_text()
        selected = await _selection(page)
        assert selected
        async with page.expect_response(re.compile("/api/settings")):
            await page.clock.fast_forward(30_100)
        await _wait_screen_requests_consumed(page, ())
        assert await _selection(page) == selected

    await keeps(path.locator(".settings-current-values"))
    await path.locator("summary").click()
    await keeps(path.locator(".settings-row-body p").first)
    setting = page.locator("#screen-settings [data-setting]:visible:has(.settings-default-value:not([hidden]))").first
    await setting.locator("summary").first.click()
    await keeps(setting.locator(".settings-default-value"))
    await page.locator('#settings-group-links button[data-group="models"]').click()
    models = page.locator('#screen-settings [data-setting$="_models"]').first
    await models.locator("summary").first.click()
    await keeps(models.get_by_text("現在の候補").first)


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


@pytest.mark.asyncio(loop_scope="session")
async def test_reading_the_tail_follows_speech_that_pushes_out_the_oldest(
    screen_harness: _ScreenHarness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions_models, "DETAIL_RECORD_BYTES", 5200)
    path = tmp_path / "claude" / "projects" / "-home-aki-kept" / "kept.jsonl"
    queue = await serve_sessions.subscribe(screen_harness.sessions_context.state)
    _append_jsonl(path, [_speech("user", f"発話{number:02}" + "。" * 40) for number in range(40)])
    await _wait_record_notification(screen_harness, queue, path)
    page = screen_harness.page
    await page.set_viewport_size({"width": 1280, "height": 500})
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator(f"#sessions .session-item[data-path={json.dumps(str(path))}]").click()
    events = page.locator("#detail > details.event")
    await _expect(page.locator("#detail .session-omitted")).to_have_count(1)
    scroller = page.locator("#screen-sessions main")
    await scroller.evaluate("node => { node.scrollTop = node.scrollHeight; }")
    count = await events.count()
    body = events.last.locator("pre, .event-markdown")
    await body.select_text()
    selected = await _selection(page)
    for number in range(40, 46):
        _append_jsonl(path, [_speech("user", f"発話{number}" + "。" * 40)])
        await _expect(events.last).to_contain_text(f"発話{number}。")
        assert await events.count() == count
        assert await measure(scroller, "node => node.scrollHeight - node.scrollTop - node.clientHeight") <= 1
    assert "発話39。" in selected and await _selection(page) == selected


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_late_reference_names_keep_the_latest_warning_and_link(screen_harness: _ScreenHarness, tmp_path: Path) -> None:
    projects = tmp_path / "claude" / "projects"
    kept = projects / "-home-aki-kept" / "kept.jsonl"
    _append_jsonl(kept, [_speech("user", "残る会話")])
    page = screen_harness.page
    warning = "前の警告"
    released = asyncio.Event()

    async def listing(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        payload = await response.json()
        for entry in payload["sessions"]:
            if entry["path"] == str(kept):
                entry.update(label="前からある作業 legacy-note.md", warning=warning)
        await route.fulfill(response=response, json=payload)

    async def names(route: playwright.async_api.Route) -> None:
        await released.wait()
        await route.fulfill(json={"names": ["legacy-note.md"]})

    await page.route("**/api/sessions/list", listing)
    await page.route("**/api/wi-reference-names", names)
    async with page.expect_request("**/api/wi-reference-names"):
        await page.goto(screen_harness.base_url + "/sessions")
    row = page.locator(".session-tree-row", has=page.locator(f".session-item[data-path={json.dumps(str(kept))}]"))
    await _expect(row.locator(".session-warning")).to_contain_text(warning)
    warning = "後の警告"
    _append_jsonl(projects / "-home-aki-other" / "other.jsonl", [_speech("user", "届いた会話")])
    await _expect(row.locator(".session-warning")).to_contain_text(warning)
    released.set()
    await _expect(row.get_by_role("link", name="legacy-note.md", exact=True)).to_be_visible()
    await _expect(row.locator(".session-warning")).to_contain_text(warning)
    await _expect(row.locator(".session-cwd")).to_have_count(1)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("kind", ["awi", "uwi"])
async def test_work_item_updates_keep_the_unchanged_paragraphs(browser_harness: _BrowserHarness, kind: str) -> None:
    harness = browser_harness
    page = harness.page
    parent = _entry_path(harness.root, "parent.md")
    child = "20260102-030405-001.md"
    head = "" if kind == "awi" else "# 質問\n\n"

    def write(note: str, *added: str) -> None:
        body = "\n\n".join(["残る段落", f"参照 {child} を読む", *added])
        parent.write_text(f"---\ntype: {kind}\nstate: inbox\nnote: {note}\n---\n\n{head}{body}\n", encoding="utf-8")

    write("最初の値")
    _entry_path(harness.root, child).write_text("---\ntype: awi\nstate: inbox\n---\n\n子の本文\n", encoding="utf-8")
    await page.goto(harness.base_url + "/?filename=parent.md")
    content = page.locator("#detail-content")
    paragraph = content.get_by_text("残る段落")
    await paragraph.select_text()
    selected = await _selection(page)
    assert "残る段落" in selected
    write("次の値")
    await page.evaluate("window.dispatchEvent(new Event('focus'))")
    await _expect(page.locator("#detail-metadata")).to_contain_text("次の値")
    assert await _selection(page) == selected
    write("次の値", "足した段落")
    await page.evaluate("window.dispatchEvent(new Event('focus'))")
    await _expect(content).to_contain_text("足した段落")
    assert await _selection(page) == selected
    assert await content.locator("p").all_inner_texts() == ["残る段落", f"参照 {child} を読む", "足した段落"]

    await _hold(page, content.get_by_role("link", name=child))
    write("最後の値", "書き直した段落")
    await page.evaluate("window.dispatchEvent(new Event('focus'))")
    await _expect(content).to_contain_text("書き直した段落")
    await page.mouse.up()
    await _expect(page.locator(".wi-reference-dialog")).to_contain_text("子の本文")


@pytest.mark.asyncio(loop_scope="session")
async def test_plan_updates_keep_the_unchanged_paragraphs(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    screen_harness.plan_path.write_text("# 計画\n\n残る段落\n\n前の段落\n", encoding="utf-8")
    await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
    preview = page.locator("#preview")
    await preview.get_by_text("残る段落").select_text()
    selected = await _selection(page)
    assert "残る段落" in selected
    await screen_harness.notify_file_update("# 計画\n\n足した段落\n\n残る段落\n\n後の段落\n")
    await _expect(preview.locator("p")).to_have_text(["足した段落", "残る段落", "後の段落"])
    assert await _selection(page) == selected


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_question_updates_keep_the_title_and_the_pressed_choice(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "question.md")

    def write(note: str, *choices: str) -> None:
        value = json.dumps(
            {"question": "どちらにしますか？", "choices": [{"label": choice} for choice in choices], "body": "背景"}
        )
        question, _extra, _type = uwi_thread.question_input_from_json(value)
        thread = uwi_thread.new_question_thread(question)
        path.write_text(
            f"---\ntype: uwi\nstate: inbox\nquestion_type: choice\nnote: {note}\n---\n\n{thread.render()}", encoding="utf-8"
        )

    async def arrive(note: str, *choices: str) -> None:
        write(note, *choices)
        await page.evaluate("window.dispatchEvent(new Event('focus'))")
        await _expect(page.locator("#detail-metadata")).to_contain_text(note)

    write("最初の値", "左", "右")
    await page.goto(browser_harness.base_url + "/?filename=question.md")
    choices = page.locator("#answer-choices button")
    await _expect(choices).to_have_text(["左", "右"])
    await page.locator("#detail-filename").select_text()
    selected = await _selection(page)
    await arrive("次の値", "左", "右")
    assert selected == "question.md" and await _selection(page) == selected
    await _hold(page, choices.first)
    await arrive("三つ目の値", "左", "右")
    await page.mouse.up()
    await _expect(page.locator("#answer-input")).to_have_value("左")
    await page.locator("#answer-input").fill("")
    await arrive("四つ目の値", "左", "上")
    await _expect(choices).to_have_text(["左", "上"])
    await choices.last.click()
    await _expect(page.locator("#answer-input")).to_have_value("上")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_plan_updates_below_a_diagram_keep_the_reading_position(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await route_mermaid(page)
    drawable = asyncio.Event()

    async def hold(route: playwright.async_api.Route) -> None:
        await drawable.wait()
        await route.fallback()

    await page.route(MERMAID_CDN_URL, hold)

    def plan(last: str) -> str:
        return _valid_diagram_markdown("図") + "\n\n".join(f"段落{number}の本文" for number in range(40)) + f"\n\n{last}\n"

    screen_harness.plan_path.write_text(plan("最初の末尾"), encoding="utf-8")
    await page.goto(screen_harness.base_url + "/plans?host=browser-test&path=plan.md")
    preview = page.locator("#preview")
    diagram = preview.locator(".diagram-mermaid svg")
    reading = preview.get_by_text("段落12の本文")
    await reading.evaluate("node => node.scrollIntoView({block: 'center'})")
    before = await measured_box(reading)
    assert await diagram.count() == 0
    drawable.set()
    for last in ("最初の末尾", "末尾0", "末尾1", "末尾2"):
        if last != "最初の末尾":
            await screen_harness.notify_file_update(plan(last))
        await _expect(preview).to_contain_text(last)
        await _expect(diagram).to_be_visible()
        await _expect(preview.locator(".svg-output")).to_have_js_property("complete", True)
        await page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        after = await measured_box(reading)
        assert before is not None and after is not None and abs(after["y"] - before["y"]) <= 1


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_usage_sections_that_stay_are_not_moved(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    now = int(time.time())
    failing = ["peer"]
    window = {
        "engine": "claude",
        "window_id": "weekly_all",
        "scope": "all",
        "used_percent": 40,
        "resets_at": now + 259_200,
        "observed_at": now,
        "duration_seconds": 604_800,
    }

    async def usage(route: playwright.async_api.Route) -> None:
        remote = {host: {"error": "模擬の中断"} for host in failing}
        await route.fulfill(json={"windows": [window], "payg_remote_hosts": failing, "remote_usage": remote})

    await page.route("**/api/usage", usage)
    await page.clock.set_fixed_time(now)
    await page.goto(screen_harness.base_url + "/usage")
    notice = page.get_by_text("peerの利用枠を取得できません。模擬の中断")
    await _expect(notice).to_be_visible()
    await page.evaluate("""() => {
        window.moved = 0;
        const stays = document.getElementById("usage-claude").closest("section");
        new MutationObserver(records => {
          for (const {addedNodes, removedNodes} of records) {
            if ([...addedNodes, ...removedNodes].includes(stays)) window.moved += 1;
          }
        }).observe(document.getElementById("usage-content"), {childList: true});
    }""")
    for hosts in ([], ["peer"]):
        failing[:] = hosts
        await page.evaluate("document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'usage'}}))")
        await _expect(notice).to_have_count(len(hosts))
    assert await page.evaluate("window.moved") == 0
