import asyncio
import functools
import json
import os
from pathlib import Path
from urllib.parse import urlencode

import playwright.async_api
import pytest

from agent_toolkit._atk import run_skill_execution
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve import sessions_models, sessions_remote
from agent_toolkit._common import automated_prompt, skill_modes
from agent_toolkit._common.message_format import auto_message
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measure_all
from agent_toolkit._testing.serve_browser_sessions_support import _show_all_events, _wait_record_notification
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _hold_event_subscription,
    _hold_route,
    _isolate_screen_server,
    _pause_clock,
    _step_read_retry,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [
    pytest.mark.browser,
]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("pending", ["list", "detail"])
async def test_mobile_session_keeps_list_visible_after_return_during_fetch(
    screen_harness: _ScreenHarness, pending: str
) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": 320, "height": 720})
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    record_path = record.as_posix()
    item = page.locator(f'#sessions .session-item[data-path="{record_path}"]')
    query = urlencode({"host": "browser-test", "engine": "claude", "path": record_path})
    started = asyncio.Event()
    release = asyncio.Event()
    pattern = "**/api/sessions/list" if pending == "list" else "**/api/sessions/detail?*"
    handler = functools.partial(_hold_route, started=started, release=release)
    await page.route(pattern, handler)
    try:
        await page.goto(screen_harness.base_url + "/sessions?" + query, wait_until="domcontentloaded")
        await started.wait()
        expect = playwright.async_api.expect
        sidebar = page.locator("#sessions-sidebar")
        await expect(sidebar).to_be_hidden()
        await page.locator("#sessions-menu-btn").click()
        await expect(sidebar).to_be_visible()
        await expect(page.locator("#sessions-app main")).to_be_hidden()
        if pending == "list":
            await expect(page.locator("#sessions-list-loading")).to_be_visible()
            await expect(page.locator("#sessions-filter")).to_be_focused()
        release.set()
        await expect(page.locator("#detail .event").first).to_be_attached()
        await expect(item).to_be_visible()
        await expect(page.locator("#sessions-app main")).to_be_hidden()
        await item.click()
        await expect(sidebar).to_be_hidden()
        await expect(page.locator("#detail-title")).to_be_focused()
        await expect(page.locator("#detail .event").first).to_be_visible()
    finally:
        release.set()
        await page.unroute(pattern, handler)


@pytest.mark.asyncio(loop_scope="session")
async def test_closed_tool_summaries_show_distinct_name_suffixes(screen_harness: _ScreenHarness) -> None:
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    prefix = "mcp__agents_server__get_pending_user_"
    names = [prefix + suffix for suffix in ("messages", "requests", "results")]
    long_input = "検索入力" * 100 + "入力の末尾"
    long_result = "行の結果\n" * 20 + "結果の末尾"
    messages = [
        {"type": "user", "message": {"content": "次の作業を確認"}},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "name": name, "input": {"filter": long_input if index == 2 else "pending"}}
                    for index, name in enumerate(names)
                ]
            },
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "content": text} for text in ("完了", long_result)]},
        },
    ]
    for message in messages:
        message.update(cwd="/home/aki/proj", timestamp="2026-09-01T00:00:01Z")
    queue = await serve_sessions.subscribe(screen_harness.sessions_context.state)
    record.write_text("".join(json.dumps(message) + "\n" for message in messages), encoding="utf-8")
    await _wait_record_notification(screen_harness, queue, record)
    browser = screen_harness.page.context.browser
    assert browser is not None
    for width in [320, 390, 1280]:
        # スマホでは、リンクのボタンの幅が増えて名前が縮み、スクロールバーは幅を取らない。 pyfltr: allow-comment(判断の理由)
        phone = width < 1280
        viewport: playwright.async_api.ViewportSize = {"width": width, "height": 900}
        async with await browser.new_context(viewport=viewport, is_mobile=phone, has_touch=phone) as context:
            page = await context.new_page()
            await page.goto(screen_harness.base_url + "/sessions")
            # 英数字の幅が広いフォントしかない環境でも、名前の末尾が切れないことを確かめる。 pyfltr: allow-comment(判断の理由)
            await page.add_style_tag(content=':root { --font-family-base: "Liberation Mono", "DejaVu Sans Mono", monospace; }')
            await page.locator('#sessions .session-item[data-engine="claude"]').click()
            await _show_all_events(page)
            labels = page.locator("#detail > details.kind-tool_call:not([open]) .event-name")
            await playwright.async_api.expect(labels).to_have_text(names)
            calls = page.locator("#detail > details.kind-tool_call")
            if width == 1280:
                occupied = await measure_all(
                    calls, "rows => rows.at(-1).getBoundingClientRect().bottom - rows[0].getBoundingClientRect().top"
                )
                assert occupied < 207
                summary = calls.first.locator("summary")
                await playwright.async_api.expect(summary.locator(".event-time")).to_be_visible()
                await playwright.async_api.expect(summary.locator("a.event-link")).to_be_visible()
                await summary.press("Enter")
                await playwright.async_api.expect(calls.first).to_have_attribute("open", "")
                await playwright.async_api.expect(calls.first.locator("pre")).to_contain_text("pending")
                await playwright.async_api.expect(summary).to_be_focused()
                await summary.press("Enter")
                await playwright.async_api.expect(labels).to_have_text(names)
                results = page.locator("#detail > details.kind-tool_result")
                await playwright.async_api.expect(results).to_have_count(2)
                gap = await page.evaluate(
                    """() => {
                      const row = document.querySelector("#detail > details.kind-tool_result");
                      return row.getBoundingClientRect().top - row.previousElementSibling.getBoundingClientRect().bottom;
                    }"""
                )
                assert 0 <= gap <= 1
                for row, content in ((results.first, "完了"), (results.last, long_result), (calls.last, "入力の末尾")):
                    summary = row.locator("summary")
                    await summary.press("Enter")
                    await playwright.async_api.expect(row.locator("pre")).to_contain_text(content)
                    await playwright.async_api.expect(summary).to_be_focused()
                    await summary.press("Enter")
            for label in await labels.all():
                assert await measure(
                    label,
                    """(label, index) => {
                    const text = label.querySelector("bdi").firstChild;
                    const suffixStart = new Range();
                    suffixStart.setStart(text, index);
                    suffixStart.setEnd(text, index + 1);
                    const bounds = label.getBoundingClientRect();
                    const firstLetter = suffixStart.getBoundingClientRect();
                    // 名前が縮むと、先頭に1文字分の「…」が入る。 pyfltr: allow-comment(判断の理由)
                    return firstLetter.left - firstLetter.width >= bounds.left - 1 && firstLetter.right <= bounds.right + 1;
                }""",
                    len(prefix),
                )


@pytest.mark.asyncio(loop_scope="session")
async def test_closed_events_share_row_height_regardless_of_kind(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width in [320, 390, 1280]:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/sessions")
            await page.locator('#sessions .session-item[data-engine="codex"]').click()
            await _show_all_events(page)
            expect = playwright.async_api.expect
            await expect(page.locator("#detail > details.kind-tool_call")).to_have_count(2)
            opened = page.locator("#detail > details.event[open]")
            for remaining in range(await opened.count(), 0, -1):
                await opened.first.locator(":scope > summary").click()
                await expect(opened).to_have_count(remaining - 1)
            rows = page.locator("#detail > details.event")
            metrics = await measure_all(
                rows,
                """rows => rows.map(row => ({
                  kind: row.className.match(/kind-(\\S+)/)[1],
                  preview: row.querySelector(":scope > summary .event-input-summary") !== null,
                  height: row.querySelector(":scope > summary").getBoundingClientRect().height,
                  top: row.getBoundingClientRect().top,
                  labelFits: (label => label.scrollWidth <= label.clientWidth)(
                    row.querySelector(":scope > summary .event-kind")),
                }))""",
            )
            kinds = {metric["kind"] for metric in metrics}
            assert {"user", "developer", "assistant", "thinking", "tool_result", "tool_call", "compact_boundary"} <= kinds
            assert all(metric["labelFits"] for metric in metrics), metrics
            assert {metric["preview"] for metric in metrics} == {True, False}
            assert len({metric["height"] for metric in metrics}) == 1, metrics
            pitches = {round(after["top"] - before["top"], 1) for before, after in zip(metrics, metrics[1:], strict=False)}
            assert len(pitches) == 1, metrics
            if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                await page.locator("#detail").screenshot(path=Path(directory) / f"closed-event-rows-{width}.png")


@pytest.mark.asyncio(loop_scope="session")
async def test_event_disclosure_mark_follows_the_text_as_the_user_chose(screen_harness: _ScreenHarness) -> None:
    # ユーザーが試作で選んだ位置（20261222-215459-201.mdのui3-loop-log.png）。 pyfltr: allow-comment(判断の理由)
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    # 英数字の幅が広い、CIのフォントで確かめる。 pyfltr: allow-comment(判断の理由)
    await page.add_style_tag(content=':root { --font-family-base: "Liberation Mono", "DejaVu Sans Mono", monospace; }')
    await page.locator('#sessions .session-item[data-engine="claude"]').click()
    await _show_all_events(page)
    rows = page.locator("#detail > details.event")
    await playwright.async_api.expect(page.locator("#detail > details.kind-tool_call").first).to_be_visible()
    row_metrics = """rows => rows.map(row => {
      const summary = row.querySelector(":scope > summary");
      const after = getComputedStyle(summary, "::after");
      const texts = [...summary.children]
        .filter(child => !child.matches(".event-link") && child.getClientRects().length);
      const link = summary.querySelector(".event-link");
      const style = getComputedStyle(summary);
      const end = link ? link.getBoundingClientRect().left :
        summary.getBoundingClientRect().right - parseFloat(style.paddingRight);
      const mark = parseFloat(style.columnGap) + parseFloat(after.marginLeft) + parseFloat(after.width);
      return {
        kind: row.className,
        outside: Math.min(
          row.getBoundingClientRect().left - row.parentElement.getBoundingClientRect().left,
          row.parentElement.getBoundingClientRect().right - row.getBoundingClientRect().right,
        ),
        before: getComputedStyle(summary, "::before").content,
        after: after.content,
        size: parseFloat(after.width),
        linkOverflow: link ? link.getBoundingClientRect().right - summary.getBoundingClientRect().right : 0,
        room: end - Math.max(...texts.map(child => child.getBoundingClientRect().right)) - mark,
      };
    })"""
    calls = page.locator("#detail > details.kind-tool_call")
    names = calls.locator(".event-name bdi")
    linked = calls.last.locator(".event-input-summary")
    await linked.evaluate("node => { node.innerHTML = `<a href='#'>${'20261222-215459-201.md '.repeat(5)}</a>`; }")
    for width in [320, 360, 390, 520, 900, 1280]:
        async with _at_viewport(page, width, 900):
            for name in ("Bash", "WebSearch", "mcp__plugin_agent-toolkit_agents_server__start"):
                await names.evaluate_all("(nodes, name) => nodes.forEach(node => { node.textContent = name; })", name)
                for metric in await measure_all(rows, row_metrics):
                    assert (metric["before"], metric["after"]) == ("none", '""'), metric
                    # 発話の外側の白い余白はユーザーの指定（20261222-222546-840.md、20261227-170817-048.md）。
                    # pyfltr: allow-comment(判断の理由)
                    assert metric["outside"] >= 8, metric
                    assert metric["size"] > 0 and metric["room"] >= -1 and metric["linkOverflow"] <= 0, (name, metric)
                if name == "Bash":
                    assert await measure(calls.first.locator(".event-input-summary"), "node => node.clientWidth") >= 30
                    for row in await calls.all():
                        assert await measure(row.locator(".event-name"), "node => node.scrollWidth <= node.clientWidth")
                    # 文字の幅の端数で切れないよう、最小まで縮めた要約の隣に、名前が広がれる幅を残す。
                    # pyfltr: allow-comment(判断の理由)
                    spare = await measure(
                        calls.last.locator(".event-name"),
                        """node => {
                          const summary = node.parentElement.querySelector(".event-input-summary");
                          const least = parseFloat(getComputedStyle(summary).minInlineSize);
                          return summary.getBoundingClientRect().right - least - node.getBoundingClientRect().left
                            - node.querySelector("bdi").getBoundingClientRect().width;
                        }""",
                    )
                    assert spare >= 4, spare
                summary = calls.first.locator(":scope > summary")
                await summary.press("Enter")
                await playwright.async_api.expect(summary).to_be_focused()
            if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                await page.locator("#detail").screenshot(path=Path(directory) / f"event-disclosure-mark-{width}.png")


@pytest.mark.asyncio(loop_scope="session")
async def test_session_list_omits_message_preview(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    first_item = page.locator("#sessions .session-item").first
    await first_item.wait_for(state="visible")

    listing = await page.locator("#sessions").inner_text()
    await playwright.async_api.expect(first_item.locator(".session-host")).to_have_text("browser-test")
    assert "Claudeの発話" not in listing
    assert "Codexの発話" not in listing
    await first_item.click()
    await playwright.async_api.expect(page.locator("#detail")).to_contain_text("の発話")


@pytest.mark.asyncio(loop_scope="session")
async def test_session_details_open_the_initial_work_but_not_empty_developer_or_followup(
    screen_harness: _ScreenHarness,
) -> None:
    (codex_record,) = (screen_harness.root.parent / "codex").rglob("rollout-*.jsonl")
    resources = auto_message("リソース案内", source="agent-toolkit", kind="plugin-resources")
    delivery = auto_message("最初の作業依頼", source="agents-server", kind="delivery")
    followup = auto_message("後からの追送", source="agents-server", kind="delivery")
    entries = [
        {"type": "session_meta", "payload": {"cwd": "/work"}},
        {"type": "response_item", "payload": {"type": "additional_tools", "role": "developer", "tools": []}},
        *[
            {
                "type": "response_item",
                "payload": {"type": "message", "role": role, "content": [{"type": "input_text", "text": text}]},
            }
            for role, text in (
                ("developer", " "),
                ("developer", "通常の開発者入力"),
                ("user", f"{resources}\n\n{delivery}"),
                ("user", followup),
            )
        ],
    ]
    codex_record.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator('#sessions .session-item[data-engine="codex"]').click()
    await _show_all_events(page)
    expect = playwright.async_api.expect
    await expect(page.locator("#detail .event")).to_have_count(4)
    await expect(page.locator("#detail .kind-developer:not([open])")).to_have_count(2)
    developer_input = page.get_by_text("通常の開発者入力", exact=True)
    await expect(developer_input).to_be_hidden()
    await page.locator("#detail .kind-developer").filter(has_text="通常の開発者入力").locator("summary").click()
    await expect(developer_input).to_be_visible()
    await expect(page.locator("#detail .kind-injected[open]")).to_contain_text("最初の作業依頼")
    await expect(page.locator("#detail .kind-injected:not([open])")).to_have_count(1)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("engine", ["claude", "codex"])
async def test_session_details_open_run_skill_goal(screen_harness: _ScreenHarness, engine: str) -> None:
    goal = automated_prompt.wrap(
        run_skill_execution.build_goal(skill_modes.PROCESS_WI, "single-lane"),
        source=automated_prompt.SOURCE_RUN_SKILL,
        kind=automated_prompt.KIND_GOAL,
    )
    followup = auto_message("後からの追送", source="agents-server", kind="delivery")
    root = screen_harness.root.parent
    if engine == "claude":
        (record,) = (root / "claude" / "projects").glob("*/*.jsonl")
        entries = [
            {"type": "user", "cwd": "/home/aki/proj", "message": {"role": "user", "content": text}} for text in (goal, followup)
        ]
    else:
        (record,) = (root / "codex").rglob("rollout-*.jsonl")
        entries = [
            {"type": "session_meta", "payload": {"cwd": "/work"}},
            *[
                {
                    "type": "response_item",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
                }
                for text in (goal, followup)
            ],
        ]
    record.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator(f'#sessions .session-item[data-engine="{engine}"]').first.click()
    await _show_all_events(page)
    expect = playwright.async_api.expect
    initial = page.locator("#detail .kind-injected[open]")
    await expect(initial.locator(":scope > pre")).to_have_count(1)
    await expect(initial.locator(":scope > pre")).to_contain_text("工程を完遂する")
    await expect(initial.locator(":scope > pre")).to_contain_text("<atk-auto")
    await expect(initial.locator("details")).to_have_count(0)
    await expect(page.locator("#detail .kind-injected:not([open])")).to_have_count(1)
    if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
        await page.screenshot(path=Path(directory) / f"007-{engine}.png")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "両エンジンの保存会話を実ブラウザーで一覧から表示する代表。"
        "単独起動では共有Chromium準備と回収も同じ試験に計上する（Linux CPU実測0.811秒）。"
    ),
)
async def test_session_screen_lists_and_renders_both_engines(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    harness.page.set_default_timeout(3_000)
    await harness.page.goto(harness.base_url + "/sessions")

    items = harness.page.locator("#sessions .session-item")
    await items.nth(1).wait_for(state="visible")
    assert await items.count() == 2
    listing = await harness.page.locator("#sessions").inner_text()
    await playwright.async_api.expect(items.first.locator(".session-host")).to_have_text("browser-test")
    assert "aki/proj" in listing
    assert "Claudeの発話" not in listing
    assert "11111111-2222-3333-4444-555555555555" not in listing

    for selector in ("#sessions .engine-badge", ".engine-filter", "#host-status", "#list-status"):
        assert await harness.page.locator(selector).count() == 0, selector

    await harness.page.locator("#sessions-filter").fill("aaaaaaaa")
    await harness.page.wait_for_function("document.querySelectorAll('#sessions .session-item').length === 1")
    assert await harness.page.locator('#sessions .session-item[data-engine="codex"]').count() == 1

    await harness.page.locator("#sessions .session-item").first.click()
    await _show_all_events(harness.page)
    await harness.page.locator("#detail .event").first.wait_for(state="visible")
    assert "Codexの発話" in await harness.page.locator("#detail").inner_text()
    developer = harness.page.locator("#detail .kind-developer")
    compacted = harness.page.locator("#detail .kind-compact_boundary")
    assert "開発者" in await developer.locator("summary").inner_text()
    assert "コンテキスト圧縮" in await compacted.locator("summary").inner_text()
    assert not await developer.evaluate("element => element.open")
    assert not await compacted.evaluate("element => element.open")
    assert await harness.page.locator("#detail-title").inner_text() == "Codex"
    await playwright.async_api.expect(harness.page.locator("#session-context")).to_have_text("/home/aki/other")
    shell_summary = harness.page.locator("#detail .kind-tool_call", has_text="shell").locator("summary")
    assert "pwd" in await shell_summary.inner_text()
    broken_summary = harness.page.locator("#detail .kind-tool_call", has_text="broken").locator("summary")
    assert "invalid-json" not in await broken_summary.inner_text()

    await harness.page.locator("#sessions-filter").fill("Claudeの発話")
    await harness.page.locator('#sessions .session-item[data-engine="claude"]').wait_for(state="visible")
    assert await harness.page.locator('#sessions .session-item[data-engine="claude"]').count() == 1

    await harness.page.locator("#sessions-filter").fill("/home/aki/proj")
    await harness.page.wait_for_function("document.querySelectorAll('#sessions .session-item').length === 1")
    assert await harness.page.locator('#sessions .session-item[data-engine="claude"]').count() == 1

    await harness.page.locator("#sessions-filter").fill("browser-test")
    await harness.page.wait_for_function("document.querySelectorAll('#sessions .session-item').length === 3")

    await harness.page.locator("#sessions-filter").fill("")
    await harness.page.wait_for_function("document.querySelectorAll('#sessions .session-item').length === 2")
    await harness.page.set_viewport_size({"width": 390, "height": 844})
    await harness.page.locator("#sessions-menu-btn").click()
    await harness.page.locator('#sessions .session-item[data-engine="claude"]').click()
    await _show_all_events(harness.page)
    await harness.page.locator("#detail .kind-thinking").wait_for(state="visible")
    tool_call = harness.page.locator("#detail .kind-tool_call").first
    assert "ツール呼び出し" in await tool_call.locator(".event-kind").inner_text()
    header_metrics = await measure(
        tool_call.locator("summary"),
        """element => {
          const lineCount = child => {
            const range = document.createRange();
            range.selectNodeContents(child);
            return new Set(Array.from(range.getClientRects(), rect => rect.top)).size;
          };
          const kind = element.querySelector('.event-kind');
          const time = element.querySelector('.event-time');
          const name = element.querySelector('.event-name');
          const input = element.querySelector('.event-input-summary');
          const inputStyle = getComputedStyle(input);
          return {
            kindLines: lineCount(kind),
            timeLines: lineCount(time),
            name: name.textContent,
            nameFits: name.scrollWidth <= name.clientWidth,
            inputOverflow: input.scrollWidth > input.clientWidth,
            inputTextOverflow: inputStyle.textOverflow,
            inputWhiteSpace: inputStyle.whiteSpace,
          };
        }""",
    )
    assert header_metrics == {
        "kindLines": 1,
        "timeLines": 1,
        "name": "Bash",
        "nameFits": True,
        "inputOverflow": True,
        "inputTextOverflow": "ellipsis",
        "inputWhiteSpace": "nowrap",
    }

    thinking = harness.page.locator("#detail .kind-thinking")
    assert not await thinking.evaluate("element => element.open")
    detail_text = await harness.page.locator("#detail").inner_text()
    assert "Claudeの発話" in detail_text
    assert "Claudeの思考" not in detail_text
    await thinking.locator("summary").click()
    assert "Claudeの思考" in await thinking.inner_text()
    assert "Bash" in detail_text
    tool_summaries = await harness.page.locator("#detail .kind-tool_call summary").all_inner_texts()
    assert any("Bash" in summary and "ls" in summary and "pwd" not in summary for summary in tool_summaries)
    assert any("Read" in summary and "/tmp/input.md" in summary for summary in tool_summaries)
    assert any("Search" in summary and "needle" in summary for summary in tool_summaries)
    await playwright.async_api.expect(harness.page.locator("#session-record-facts")).to_contain_text("入力 12")

    assert "解析できない行が1件あります" in detail_text


@pytest.mark.asyncio(loop_scope="session")
async def test_session_details_use_exclusive_default_closed_sections(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator('#sessions .session-item[data-engine="claude"]').click()
    await page.locator("#session-conversation").wait_for(state="visible")
    await _show_all_events(page)
    sections = page.locator('#detail details[data-exclusive-event="true"]')
    await sections.nth(1).wait_for(state="visible")

    assert not await sections.nth(0).evaluate("element => element.open")
    assert not await sections.nth(1).evaluate("element => element.open")
    await sections.nth(0).locator("summary").click()
    assert await sections.nth(0).evaluate("element => element.open")
    await sections.nth(1).locator("summary").click()
    await playwright.async_api.expect(sections.nth(0)).not_to_have_attribute("open", "")
    await playwright.async_api.expect(sections.nth(1)).to_have_attribute("open", "")


@pytest.mark.cpu_limit(
    1.5,
    reason=("挿入本文だけを閉じ、一覧の検索値と通常発話を保つ。実ブラウザーの観測とトレース回収が必要（CPU最大実測0.612秒）。"),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_runtime_inserted_accordion(screen_harness: _ScreenHarness) -> None:
    records_root = screen_harness.root.parent
    claude_path = records_root / "claude" / "projects" / "-home-aki-proj" / "11111111-2222-3333-4444-555555555555.jsonl"
    original_claude = claude_path.read_text(encoding="utf-8")
    claude_injected = [
        {"type": "user", "isMeta": True, "message": {"content": "構造標識の自動本文"}},
        {"type": "user", "message": {"content": [{"type": "text", "text": "Base directory for this skill: /plugin"}]}},
    ]
    claude_path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in claude_injected) + original_claude,
        encoding="utf-8",
    )
    codex_path = next((records_root / "codex" / "sessions").rglob("rollout-*.jsonl"))
    original_codex = codex_path.read_text(encoding="utf-8").splitlines(keepends=True)
    codex_injected = {
        "type": "response_item",
        "payload": {"type": "message", "role": "developer", "content": [{"text": "You are Codex, an agent based on GPT-6."}]},
    }
    codex_path.write_text(
        original_codex[0] + json.dumps(codex_injected, ensure_ascii=False) + "\n" + "".join(original_codex[1:]),
        encoding="utf-8",
    )

    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    summaries = await page.evaluate("async () => (await (await fetch('/api/sessions/list')).json()).sessions")
    assert {item["engine"]: item["first_user_message"] for item in summaries} == {
        "claude": "Claudeの発話",
        "codex": "Codexの発話",
    }

    await page.locator('#sessions .session-item[data-engine="claude"]').click()
    await _show_all_events(page)
    injected = page.locator("#detail .kind-injected")
    await injected.nth(1).wait_for(state="visible")
    assert await injected.count() == 2
    assert not await injected.nth(0).evaluate("element => element.open")
    assert await page.locator("#detail .kind-user").first.evaluate("element => element.open")
    assert "自動挿入" in await injected.nth(0).locator("summary").inner_text()
    await injected.nth(0).locator("summary").click()
    assert "構造標識の自動本文" in await injected.nth(0).locator("pre").inner_text()
    await injected.nth(1).locator("summary").click()
    await playwright.async_api.expect(injected.nth(0)).not_to_have_attribute("open", "")
    await playwright.async_api.expect(injected.nth(1)).to_have_attribute("open", "")

    await page.locator('#sessions .session-item[data-engine="codex"]').click()
    await _show_all_events(page)
    codex_injected_section = page.locator("#detail .kind-injected")
    await codex_injected_section.wait_for(state="visible")
    assert not await codex_injected_section.evaluate("element => element.open")
    assert not await page.locator("#detail .kind-developer").evaluate("element => element.open")


@pytest.mark.asyncio(loop_scope="session")
async def test_session_details_open_utterances_before_secondary_events(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    await page.locator('#sessions .session-item[data-engine="codex"]').click()
    await _show_all_events(page)

    for kind in ("user", "assistant", "developer"):
        section = page.locator(f"#detail .kind-{kind}").first
        await section.wait_for(state="visible")
        assert (await section.evaluate("element => element.open")) == (kind != "developer")


@pytest.mark.asyncio(loop_scope="session")
async def test_session_search_scope_follows_focus_and_metadata_is_shown(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/sessions")
    expect = playwright.async_api.expect
    scope = page.locator("#sessions-filter-scope")
    search = page.get_by_role("searchbox", name="セッションを検索")
    await expect(scope).to_be_hidden()
    await expect(page.get_by_role("searchbox", name="セッションを検索")).to_have_accessible_description(
        "発話・作業ディレクトリ・ホスト・識別子・パス・ラベル"
    )
    await search.focus()
    await expect(scope).to_be_visible()
    await page.keyboard.press("Escape")
    await expect(scope).to_be_hidden()
    await expect(search).to_be_focused()

    await page.locator('#sessions .session-item[data-engine="claude"]').click()
    await expect(page.locator("#detail > .event").first).to_be_visible()
    await expect(page.locator("#session-context")).to_be_visible()
    await expect(page.locator("#session-reading").get_by_label("記録内検索")).to_be_visible()
    await expect(page.locator("#session-origin")).to_be_hidden()
    before = await measure(page.locator("#session-context"), "element => getComputedStyle(element, '::before').content")
    assert before == "none"


@pytest.mark.asyncio(loop_scope="session")
async def test_narrow_detail_shows_host_and_start_without_disclosure(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": 390, "height": 800})
    try:
        await page.goto(screen_harness.base_url + "/sessions")
        item = page.locator('#sessions .session-item[data-engine="claude"]').first
        host = await item.get_attribute("data-host")
        await item.click()
        await expect(page.locator("#sessions-sidebar")).to_be_hidden()
        origin = page.locator("#session-origin")
        await expect(origin).to_be_visible()
        await expect(origin).to_contain_text("開始 ")
        if host:
            await expect(origin).to_contain_text(host)
        await expect(page.locator("#session-record-meta details")).to_have_count(0)
    finally:
        await page.set_viewport_size({"width": 1280, "height": 800})


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_full_text_search_keeps_matches_and_only_retries_temporary_records(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    records: list[list[str]] = []
    queries: list[dict] = []

    async def list_sessions(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        payload = await response.json()
        if not records:
            records.extend([[entry["host"], entry["engine"], entry["path"]] for entry in payload["sessions"]])
        await route.fulfill(response=response)

    async def search(route: playwright.async_api.Route) -> None:
        payload = route.request.post_data_json
        assert isinstance(payload, dict)
        queries.append(payload)
        if len(queries) == 1:
            await route.fulfill(
                json={
                    "matches": records[:1],
                    "incomplete": True,
                    "unavailable": [records[0][0]],
                    "retry": {records[1][0]: [records[1][2]]},
                }
            )
        else:
            await route.fulfill(json={"matches": records[1:], "incomplete": False, "unavailable": [], "retry": {}})

    await page.route("**/api/sessions/list", list_sessions)
    await page.route("**/api/sessions/search", search)
    await page.goto(screen_harness.base_url + "/sessions")
    expect = playwright.async_api.expect
    items = page.locator("#sessions .session-item")
    await expect(items).to_have_count(2)
    await page.locator("#sessions-filter").fill("fixture-search-unsupplied")
    await expect(page.locator("#sessions-search-status")).to_contain_text("検索できない記録があります。")
    for path in (records[0][2], records[1][2]):
        await expect(page.locator(f'#sessions .session-item[data-path="{path}"]')).to_be_visible()
    assert len(queries) == 2
    assert queries[1]["retry"] == {records[1][0]: [records[1][2]]}
    await expect(page.locator("#update-status")).to_be_hidden()


_TEXT_LEFT = "node => { const range = document.createRange(); range.selectNodeContents(node); return range.getBoundingClientRect().left; }"


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_full_text_search_waits_for_explicit_resume_after_screen_switch(
    screen_harness: _ScreenHarness,
) -> None:
    page = screen_harness.page
    attempts = 0
    noticed = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def search(route: playwright.async_api.Route) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            noticed.set()
            await release.wait()
            await route.fulfill(json={"matches": [], "incomplete": True, "retry": {"browser-test": None}})
        else:
            await route.fulfill(json={"matches": [], "incomplete": False})
            finished.set()

    await page.route("**/api/sessions/search", search)
    await page.goto(screen_harness.base_url + "/sessions")
    expect = playwright.async_api.expect
    # 一覧が変わると検索をやり直すため、一覧が届いてから数える。 pyfltr: allow-comment(判断の理由)
    await expect(page.locator("#sessions .session-item").first).to_be_visible()
    await page.clock.install()
    await page.locator("#sessions-filter").fill("fixture-search-unsupplied")
    nav = page.get_by_role("navigation", name="画面")
    try:
        await noticed.wait()
        await nav.get_by_role("link", name="レビューの記録").click()
        assert attempts == 1
    finally:
        release.set()
    await page.clock.fast_forward(31_000)
    await nav.get_by_role("link", name="セッション").click()
    status = page.locator("#sessions-search-status")
    await expect(status).to_have_text("検索を中断しました。")
    status_left = await measure(status, _TEXT_LEFT)
    assert attempts == 1
    await page.get_by_role("button", name="検索を再開").click()
    await finished.wait()
    empty = page.locator("#sessions-empty p")
    await expect(empty).to_be_visible()
    assert await measure(empty, _TEXT_LEFT) == status_left
    assert attempts == 2


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_search_typed_before_the_first_list_is_repeated_only_for_that_list(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    listed, searched = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def listing(route: playwright.async_api.Route) -> None:
        await listed.wait()
        await route.continue_()

    async def search(route: playwright.async_api.Route) -> None:
        nonlocal attempts
        attempts += 1
        await route.fulfill(json={"matches": [], "incomplete": False, "unavailable": []})
        searched.set()

    await page.route("**/api/sessions/list", listing)
    await page.route("**/api/sessions/search", search)
    await page.goto(screen_harness.base_url + "/sessions")
    try:
        await page.locator("#sessions-filter").fill("not-in-fixture-metadata")
        await searched.wait()
    finally:
        listed.set()
    await playwright.async_api.expect(page.locator("#detail .event").first).to_be_visible()
    await playwright.async_api.expect(page.locator("#sessions-empty")).to_be_visible()
    assert attempts == 2


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_session_list_refresh_preserves_interrupted_search(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    records: list[dict] = []
    changed = False
    updated = asyncio.Event()
    attempts = 0

    async def listing(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        data = await response.json()
        if not records:
            records.extend(data["sessions"])
        if changed:
            data["sessions"].append({**records[0], "path": "/fixture/new-record.jsonl"})
            data["warnings"] = [{"host": records[0]["host"], "reason": "一覧の更新を確認"}]
        await route.fulfill(response=response, json=data)
        if changed:
            updated.set()

    async def search(route: playwright.async_api.Route) -> None:
        nonlocal attempts
        attempts += 1
        record = records[0]
        match = [record[key] for key in ("host", "engine", "path")]
        await route.fulfill(
            json={
                "matches": [match],
                "incomplete": True,
                "unavailable": [record["host"]],
                "retry": {record["host"]: [record["path"]]},
            }
        )

    await page.route("**/api/sessions/list", listing)
    await page.route("**/api/sessions/search", search)
    await page.goto(screen_harness.base_url + "/sessions")
    expect = playwright.async_api.expect
    await expect(page.locator("#detail .event").first).to_be_visible()
    await page.clock.install()
    await page.locator("#sessions-filter").fill("not-in-fixture-metadata")
    status = page.locator("#sessions-search-status")
    await expect(status).to_contain_text("検索できない記録")
    nav = page.get_by_role("navigation", name="画面")
    await nav.get_by_role("link", name="レビューの記録").click()
    await expect(status).to_have_text("検索を中断しました。")
    changed = True
    await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    # 隠れた画面の読み取りは1つずつ送るため、応答が遅いと、ほかの画面の分の後まで届かない。 pyfltr: allow-comment(判断の理由)
    await updated.wait()
    await expect(page.locator("#warnings")).to_contain_text("一覧の更新を確認")
    await nav.get_by_role("link", name="セッション").click()
    await expect(status).to_have_text("検索を中断しました。")
    await expect(page.get_by_role("button", name="検索を再開")).to_be_visible()
    assert attempts == 1


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("width", [320, 1280])
@pytest.mark.parametrize("failure", ["temporary", "permission", "unknown"])
async def test_session_list_remote_warning_and_recovery(screen_harness: _ScreenHarness, width: int, failure: str) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await _pause_clock(page)
    host = "test-offline-peer"
    attempts = 0

    async def remote_runner(_host: str, _op: str, _argv: list[str]) -> str:
        match failure:
            case "temporary":
                raise ConnectionError("模擬の中断")
            case "permission":
                raise PermissionError("模擬の拒否")
            case _:
                raise RuntimeError("模擬の異常")

    root = screen_harness.root
    ctx = sessions_models.SessionsContext("local", root, root, (host,), remote_runner, sessions_models.SessionsState())
    entries, warning = await sessions_remote._remote_sessions(ctx, host)
    assert not entries and warning is not None

    async def listing(route: playwright.async_api.Route) -> None:
        nonlocal attempts
        attempts += 1
        base = await route.fetch()
        content = await base.json()
        if failure != "temporary" or attempts <= 2:
            content["warnings"] = [warning]
            if failure == "temporary":
                content["sessions"].append({**content["sessions"][0], "host": host, "path": "/records/previous.jsonl"})
        else:
            content["sessions"].append({**content["sessions"][0], "host": host, "path": "/records/recovered-list.jsonl"})
        await route.fulfill(response=base, json=content)

    pattern = "**/api/sessions/list"
    await page.route(pattern, listing)
    async with _hold_event_subscription(page):
        await page.goto(screen_harness.base_url + "/sessions", wait_until="domcontentloaded")
        expect = playwright.async_api.expect
        await _step_read_retry(page, lambda: attempts, count=1)
        await expect(page.locator(".session-item").first).to_be_visible()
        if failure == "temporary":
            await _step_read_retry(page, lambda: attempts)
            notice = page.locator("#update-status")
            await expect(notice).to_contain_text(host)
            await expect(page.locator('.session-item[data-path="/records/previous.jsonl"]')).to_have_count(1)
            await expect(notice.get_by_role("button", name="再取得")).to_be_visible()
        else:
            notice = page.locator("#warnings")
            await expect(notice).to_contain_text(host)
            await expect(notice).to_contain_text("権限を確認" if failure == "permission" else "「atk serve」のログに原因")
        assert await measure(notice, "(el) => el.scrollWidth <= el.clientWidth")
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=Path(directory) / f"093627-session-list-{failure}-{width}.png")
        if failure == "temporary":
            await _step_read_retry(page, lambda: attempts, count=3)
            await expect(page.locator('.session-item[data-path="/records/recovered-list.jsonl"]')).to_be_visible()
            await expect(notice).to_be_hidden()
            assert attempts == 3
        else:
            await page.clock.run_for(3_500)
            assert attempts == 1


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("width", [320, 1280])
async def test_session_search_keeps_focused_result_during_refresh(screen_harness: _ScreenHarness, width: int) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 800})
    records: list[list[str]] = []
    refresh = asyncio.Event()
    release = asyncio.Event()
    detail = asyncio.Event()

    async def listing(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        data = await response.json()
        first = data["sessions"][0]
        data["sessions"] = [
            first,
            *[{**first, "path": f"/fixture/{i}.jsonl", "parent_path": None, "label": f"会話{i}"} for i in range(1, 20)],
        ]
        if refresh.is_set():
            for i in (1, 0):
                data["sessions"].insert(0, {**first, "path": f"/fixture/new{i}.jsonl", "parent_path": None})
        records[:] = [[entry["host"], entry["engine"], entry["path"]] for entry in data["sessions"]]
        await route.fulfill(response=response, json=data)

    async def search(route: playwright.async_api.Route) -> None:
        if refresh.is_set():
            await release.wait()
        payload = route.request.post_data_json
        assert isinstance(payload, dict)
        await route.fulfill(json={"matches": records if payload["query"] == "body-only" else []})

    if width == 1280:
        await page.route("**/api/sessions/detail?*", functools.partial(_hold_route, started=asyncio.Event(), release=detail))
    await page.route("**/api/sessions/list", listing)
    await page.route("**/api/sessions/search", search)
    await page.goto(screen_harness.base_url + "/sessions")
    expect = playwright.async_api.expect
    items = page.locator("#sessions .session-item")
    await expect(items).to_have_count(20)
    box = page.get_by_role("searchbox", name="セッションを検索")
    async with page.expect_response("**/api/sessions/search"):
        await box.fill("body-only")
    detail.set()
    if width == 1280:
        await expect(page.locator("#detail .event").first).to_be_visible()
    status = page.locator("#sessions-search-status")
    await expect(status).to_be_hidden()
    focused = page.locator('#sessions .session-item[data-path="/fixture/9.jsonl"]')
    await box.press("Tab")
    for _ in range(9):
        await page.keyboard.press("Tab")
    await expect(focused).to_be_focused()
    refresh.set()
    try:
        async with page.expect_request("**/api/sessions/search"):
            await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        await expect(status).to_be_visible()
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=Path(directory) / f"refresh-{width}.png")
        await expect(focused).to_be_focused()
        await expect(focused).to_be_in_viewport(ratio=1)
    finally:
        release.set()
    await expect(items.first).to_have_attribute("data-path", "/fixture/new0.jsonl")
    await expect(focused).to_be_focused()
    if directory:
        await page.screenshot(path=Path(directory) / f"updated-{width}.png")
    await expect(focused).to_be_in_viewport(ratio=1)
    await box.fill("another-query")
    await expect(page.locator("#sessions-empty")).to_be_visible()
    await expect(items).to_have_count(0)
