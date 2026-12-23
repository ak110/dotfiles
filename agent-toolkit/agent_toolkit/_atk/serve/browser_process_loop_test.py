import asyncio
import functools
import json
import os
import pathlib
import re
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk.loop import supervisor_records
from agent_toolkit._atk.serve import process_loop_status
from agent_toolkit._common import state_paths
from agent_toolkit._common.message_format import auto_message
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _browser_fixture,
    _hold_route,
    _serve,
)

pytestmark = [pytest.mark.browser]

_SESSIONS = (
    "33333333-0000-4000-8000-000000000001",
    "33333333-0000-4000-8000-000000000002",
    "33333333-0000-4000-8000-000000000003",
)
_PER_GENERATION = 130
_REFRESH_LOG = "document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'loop-log'}}))"


def _write_orchestrators(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, running: bool) -> list[str]:
    """3世代のオーケストレーターの記録（各世代130往復）を作り、全発話を古い順に返す。  pyfltr: allow-comment"""
    state_root = tmp_path / "state" / "agent-toolkit"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_root)
    supervisor = state_root / "process-loop" / "supervisor"
    supervisor.mkdir(parents=True)
    texts: list[str] = []
    history = []
    for generation, session_id in enumerate(_SESSIONS, 1):
        history.append({"generation": generation, "session_id": session_id, "started_at": 0, "reason": "起動"})
        lines = []
        for index in range(_PER_GENERATION):
            wake, answer = f"世代{generation}の伝言{index}", f"世代{generation}の応答{index}"
            texts += [wake, answer]
            lines.append({"type": "user", "timestamp": "2026-12-06T00:00:00Z", "message": {"content": wake}})
            lines.append(
                {
                    "type": "assistant",
                    "timestamp": "2026-12-06T00:00:01Z",
                    "message": {"content": [{"type": "tool_use", "id": f"t{index}", "name": "Bash", "input": {}}]},
                }
            )
            lines.append(
                {
                    "type": "assistant",
                    "timestamp": "2026-12-06T00:00:02Z",
                    "message": {"content": [{"type": "text", "text": answer}]},
                }
            )
        record = tmp_path / "claude" / "projects" / "-orchestrator" / f"{session_id}.jsonl"
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
    (supervisor / "state.json").write_text(
        json.dumps({"supervisor_id": "supervisor", "orchestrators": history}, ensure_ascii=False), encoding="utf-8"
    )
    if running:
        identity = ProcessIdentity.of(os.getpid())
        assert identity is not None
        (supervisor / "runner.json").write_text(json.dumps({"pid": os.getpid(), "process": identity.payload()}))
    return texts


def _app(tmp_path: pathlib.Path) -> object:
    plans = tmp_path / "plans"
    plans.mkdir()
    return _browser_app(tmp_path, plans)


def _summary_value(status: playwright.async_api.Locator, label: str) -> playwright.async_api.Locator:
    term = status.locator("#process-loop-status-summary dt").get_by_text(label, exact=True)
    return term.locator("xpath=following-sibling::dd[1]")


async def _status_layout(page: playwright.async_api.Page) -> dict[str, typing.Any]:
    """状況欄の開閉の並びと要点の行の位置・幅・文字の大きさを、同じ描画の中で比べられる形で返す。  pyfltr: allow-comment"""
    return await page.evaluate(
        """() => {
          const box = node => node.getBoundingClientRect().toJSON();
          const status = document.getElementById("process-loop-status");
          const tools = status.querySelector(".process-loop-status-tools");
          const summary = document.getElementById("process-loop-status-summary");
          const place = document.getElementById("process-loop-place");
          const style = getComputedStyle(status);
          return {
            status: box(status),
            rows: [...status.children].filter(row => row.getBoundingClientRect().height > 0).length,
            content: {left: box(tools).left, right: box(tools).right,
              top: status.getBoundingClientRect().top + parseFloat(style.paddingTop)},
            paddingBottom: parseFloat(style.paddingBottom),
            borderBottom: parseFloat(style.borderBottomWidth),
            place: place && !place.hidden ? box(place) : null,
            headings: status.querySelectorAll("h1, h2, h3, h4, h5, h6").length,
            tools: box(tools),
            stamp: box(document.getElementById("process-loop-status-at")),
            summary: box(summary),
            overflow: summary.scrollWidth - summary.clientWidth,
            items: [...summary.children].map(item => ({
              ...box(item),
              contentRight: Math.max(item.getBoundingClientRect().left,
                ...[...item.children].map(child => child.getBoundingClientRect().right)),
              term: box(item.querySelector("dt")),
            })),
            summarySize: parseFloat(getComputedStyle(summary).fontSize),
            appTop: box(document.getElementById("process-loop-app")).top,
          };
        }"""
    )


def _assert_status_is_compact(layout: dict[str, typing.Any]) -> None:
    """欄は2行で、場所の選択と値が操作より上にあって重ならず、横にあふれず、直下から本文を読める。  pyfltr: allow-comment"""
    assert layout["headings"] == 0, layout
    assert layout["rows"] == 2, layout
    tools = layout["tools"]
    items = layout["items"]
    assert len(items) == 2 and layout["overflow"] <= 1, layout
    place = layout["place"]
    wrapped = place and place["bottom"] <= items[0]["top"]
    assert items[0]["top"] <= (place["bottom"] if wrapped else layout["content"]["top"]) + items[0]["height"], layout
    if place:
        assert wrapped or items[0]["left"] >= place["right"], layout
        assert place["right"] <= layout["content"]["right"] + 1, layout
    assert tools["top"] >= max(item["bottom"] for item in items), layout
    if layout["stamp"]["height"]:
        assert layout["stamp"]["top"] < tools["bottom"] and layout["stamp"]["bottom"] > tools["top"], layout
    for previous, item in zip(items, items[1:], strict=False):
        assert item["left"] >= previous["right"] or item["top"] >= previous["bottom"], layout
        assert item["contentRight"] <= layout["content"]["right"] + 1, layout
    bottom = max(item["bottom"] for item in items)
    assert layout["status"]["bottom"] <= max(bottom, tools["bottom"]) + layout["paddingBottom"] + layout["borderBottom"] + 1
    assert layout["appTop"] <= layout["status"]["bottom"] + 0.5, layout


@pytest.mark.cpu_limit(1.0, reason="数百件の発話を実ブラウザーで描画し、上へのスクロールで3世代を読み足す")
@pytest.mark.asyncio(loop_scope="session")
async def test_transcript_opens_at_newest_and_loads_older_pages_upward(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _write_orchestrators(tmp_path, monkeypatch, running=True)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-log-button").click()
        events = page.locator("#process-loop-transcript > .event")
        newest = events.filter(has_text=texts[-1])
        await expect(newest).to_be_in_viewport()
        assert await events.count() < len(texts)
        await expect(page.locator(".screen:not([hidden]) nav.app-nav a[aria-current='page']")).to_have_text("process-loop")
        response = await page.request.get(f"http://127.0.0.1:{port}/api/process-loop/status")
        assert response.ok
        resources = await response.json()
        assert "load" not in resources and "pressure" not in resources
        assert list(resources["windows"][0]) == ["adopted_regular"]

        anchor = events.first
        anchor_text = await anchor.locator(".markdown-body, pre").first.inner_text()
        top_before = await anchor.evaluate("element => element.getBoundingClientRect().top")
        loaded = await events.count()
        await page.locator("#process-loop-app").evaluate("element => { element.scrollTop = 0; }")
        await expect(events).not_to_have_count(loaded)
        same = events.filter(has_text=anchor_text).first
        top_after = await same.evaluate("element => element.getBoundingClientRect().top")
        assert abs(top_after - top_before) > 0
        assert await page.locator("#process-loop-app").evaluate("element => element.scrollTop") > 0

        for _ in range(10):
            if await events.count() == len(texts):
                break
            await page.locator("#process-loop-app").evaluate("element => { element.scrollTop = 0; }")
            await page.wait_for_timeout(100)
        assert await events.locator(".markdown-body, pre").all_inner_texts() == texts
        # pyfltr: allow-comment 状況欄は稼働だけで低く保ち、欄の中にスクロールバーを出さない。
        status = await page.locator("#process-loop-status").evaluate(
            "element => ({height: element.getBoundingClientRect().height / innerHeight,"
            " scroll: element.scrollHeight - element.clientHeight,"
            " label: Math.max(...[...element.querySelectorAll('#process-loop-status-summary dt')].map(term => {"
            " const range = document.createRange(); range.selectNodeContents(term); return range.getClientRects().length; }))})"
        )
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-status.png")
        assert status["scroll"] <= 1
        assert status["height"] <= 0.25
        _assert_status_is_compact(await _status_layout(page))
        assert status["label"] == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_new_utterances_appear_while_screen_is_open(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    record = tmp_path / "claude" / "projects" / "-orchestrator" / f"{_SESSIONS[-1]}.jsonl"
    expect = playwright.async_api.expect
    status_release = asyncio.Event()
    hold_status = functools.partial(_hold_route, started=asyncio.Event(), release=status_release)
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        # pyfltr: allow-comment 状況欄の表示を発話の初回表示より後にし、状況欄が伸びて発話の欄が縮む順序に固定する。
        await page.route("**/api/process-loop/status*", hold_status, times=1)
        await page.clock.install()
        # pyfltr: allow-comment 状況欄の取得時に欄を広げ、発話の欄を末尾とみなす距離より大きく縮める。
        await page.set_viewport_size({"width": 360, "height": 800})
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-log-button").click()
        events = page.locator("#process-loop-transcript > .event")
        scroller = page.locator("#process-loop-app")
        try:
            await expect(events.last).to_contain_text(f"世代3の応答{_PER_GENERATION - 1}")
            height_before = await scroller.evaluate("element => element.clientHeight")
        finally:
            await page.locator("#process-loop-status-summary").evaluate("el => el.style.minHeight = '8rem'")
            status_release.set()
        await expect(page.locator("#process-loop-status-summary")).to_contain_text("オーケストレーター")
        # pyfltr: allow-comment 縮んだ量が末尾とみなす距離（48px）を超えないと、追従を保つ処理を通らない。
        assert height_before - await scroller.evaluate("element => element.clientHeight") > 48
        await expect(events.last).to_be_in_viewport()
        with record.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    {"type": "assistant", "message": {"content": [{"type": "text", "text": "後から足した応答"}]}},
                    ensure_ascii=False,
                )
                + "\n"
            )
        await page.clock.fast_forward(11_000)
        await expect(events.last).to_contain_text("後から足した応答")
        await expect(events.last).to_be_in_viewport()


@pytest.mark.cpu_limit(1.0, reason="空の表示から数百件の発話を読み、上へのスクロールで先頭まで読み足す")
@pytest.mark.asyncio(loop_scope="session")
async def test_utterances_arriving_after_an_empty_screen_can_be_read_to_the_first(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _write_orchestrators(tmp_path, monkeypatch, running=True)
    state = tmp_path / "state" / "agent-toolkit" / "process-loop" / "supervisor" / "state.json"
    saved = state.read_text(encoding="utf-8")
    state.unlink()
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-log-button").click()
        await expect(page.locator("#process-loop-transcript")).to_contain_text("オーケストレーターの発話はまだありません。")
        state.write_text(saved, encoding="utf-8")
        await page.clock.fast_forward(11_000)
        events = page.locator("#process-loop-transcript > .event")
        await expect(events.last).to_contain_text(texts[-1])
        for _ in range(20):
            if await events.count() == len(texts):
                break
            await page.locator("#process-loop-app").evaluate("element => { element.scrollTop = 0; }")
            await page.wait_for_timeout(100)
        assert await events.locator(".markdown-body, pre").all_inner_texts() == texts


@pytest.mark.asyncio(loop_scope="session")
async def test_stopped_supervisor_shows_only_state(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _write_orchestrators(tmp_path, monkeypatch, running=False)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/")
        await page.locator("nav.app-nav").get_by_role("link", name="process-loop").click()
        assert page.url == f"http://127.0.0.1:{port}/process-loop"
        await page.locator("#process-loop-log-button").click()
        await expect(page.locator("#process-loop-transcript > .event").filter(has_text=texts[-1])).to_be_in_viewport()
        status = page.locator("#process-loop-status")
        await expect(_summary_value(status, "スーパーバイザー")).to_have_text("停止")
        await expect(status).not_to_contain_text("atk wi process-loop run")
        assert await page.title() == "process-loop - atk serve"


@pytest.mark.asyncio(loop_scope="session")
async def test_automated_rows_are_closed_on_load_and_refresh(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    record = tmp_path / "claude" / "projects" / "-orchestrator" / f"{_SESSIONS[-1]}.jsonl"

    def append(text: str) -> None:
        with record.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "user", "message": {"content": text}}, ensure_ascii=False) + "\n")

    append("<system-reminder>フックの本文</system-reminder>")
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-log-button").click()
        transcript = page.locator("#process-loop-transcript")
        hook = transcript.locator(".kind-injected").filter(has_text="フックの本文")
        await expect(hook.locator("pre")).to_be_hidden()
        await expect(transcript.locator(".kind-assistant").last.locator(".event-markdown")).to_be_visible()
        await hook.locator("summary").click()
        await expect(hook.locator("pre")).to_be_visible()
        append("[スーパーバイザーから 00:05]\n伝言の本文")
        await page.clock.fast_forward(11_000)
        wake = transcript.locator(".kind-injected").filter(has_text="伝言の本文")
        await expect(wake).to_be_attached()
        await expect(wake.locator("pre")).to_be_hidden()
        await wake.locator("summary").click()
        await expect(wake.locator("pre")).to_be_visible()
        await expect(wake).not_to_have_class(re.compile(r"\bevent-audit\b"))
        append(
            auto_message(
                "[スーパーバイザーから 01:05]\n- [end-9] 担当 worker-a のturnが終わった。\n- 定期: キューの再判定の期日。\n"
                f"- [audit-7] {supervisor_records.AUDIT_LINE_QUIET}\n状態: completed\n- 監査の返却の箇条書き",
                source="agents-server",
                kind="delivery",
            )
        )
        append(
            auto_message(
                f"[スーパーバイザーから 02:05]\n- [audit-8] {supervisor_records.AUDIT_LINE_FINDINGS}\n- 統合の見送り",
                source="agents-server",
                kind="delivery",
            )
        )
        await page.clock.fast_forward(11_000)
        audits = transcript.locator(".event-audit")
        await expect(audits).to_have_count(2)
        await expect(audits.first).not_to_have_class(re.compile(r"\bevent-audit-findings\b"))
        await expect(audits.first.locator("summary .event-input-summary")).to_have_text("監査: 伝言なし・他あり")
        await expect(audits.first.locator("summary .event-kind")).to_have_text("自動挿入")
        await expect(audits.last).to_have_class(re.compile(r"\bevent-audit-findings\b"))
        await expect(audits.last.locator("summary .event-input-summary")).to_have_text("監査: 伝言あり")
        await page.set_viewport_size({"width": 320, "height": 640})
        await expect(audits.first.locator("summary .event-kind")).to_be_hidden()
        preview = audits.first.locator("summary .event-input-summary")
        assert await preview.evaluate("node => node.scrollWidth <= node.clientWidth"), "320pxでも省略されない"


@pytest.mark.asyncio(loop_scope="session")
async def test_lost_connection_notice_is_readable_and_clears_without_new_utterances(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _write_orchestrators(tmp_path, monkeypatch, running=False)
    expect = playwright.async_api.expect
    pattern = "**/api/process-loop/transcript*"
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-log-button").click()
        await expect(page.locator("#process-loop-transcript .event").last).to_contain_text(texts[-1])
        await page.route(pattern, lambda route: route.abort())
        await page.evaluate(_REFRESH_LOG)
        notice = page.locator("#update-status")
        await expect(notice).to_contain_text("から応答がありませんでした。", timeout=15_000)
        await expect(notice).not_to_contain_text("fetch")
        await page.unroute(pattern)
        await expect(notice).to_be_hidden(timeout=15_000)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("content_type", "body"),
    [("application/json", '{"events": ['), ("text/html", "<!doctype html><title>login</title>")],
    ids=["cut-json", "proxy-page"],
)
async def test_unreadable_answer_is_explained_in_japanese_until_it_is_readable(
    browser: playwright.async_api.Browser,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    content_type: str,
    body: str,
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    expect = playwright.async_api.expect
    pattern = "**/api/process-loop/transcript*"
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-log-button").click()
        await page.locator("#process-loop-transcript .event").last.wait_for()
        await page.route(pattern, lambda route: route.fulfill(content_type=content_type, body=body))
        await page.evaluate(_REFRESH_LOG)
        notice = page.locator("#update-status")
        await expect(notice).to_contain_text("からの応答を読み取れませんでした。", timeout=15_000)
        await expect(notice).not_to_contain_text(re.compile("JSON|token"))
        await page.unroute(pattern)
        await expect(notice).to_be_hidden(timeout=15_000)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("failure_host", [None, "fixture-remote"])
async def test_continuing_failures_do_not_create_another_request(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failure_host: str | None
) -> None:
    """失敗が続いていても、画面にユーザーへの依頼を重ねない。  pyfltr: allow-comment"""
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    state_path = tmp_path / "state" / "agent-toolkit" / "process-loop" / "supervisor" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    now = 1_796_562_000
    state["failure_streaks"] = {
        "launch": {
            "reason": "agy: agy CLI failed",
            "since": now - 2400,
            "notified": True,
            "logged": True,
            "label": "オーケストレーターの起動",
            "last": now - 60,
            "hint": "atk agents listで管理サービスが応答するかと、理由のengineを使えるかを確かめる",
        },
        "stops": {
            "reason": "起動しても止まる",
            "since": now - 1800,
            "logged": True,
            "label": "オーケストレーター",
            "last": now - 60,
            "hint": "atk wi process-loop logs（前景起動では起動元の端末）で止まった理由を確かめる",
        },
        "send": {
            "reason": "send_failed",
            "since": now - 600,
            "notified": False,
            "label": "オーケストレーターへの送信",
            "show_reason": False,
            "last": now - 60,
        },
        "wake_receipt": {
            "reason": "配送の成否を確定できない",
            "since": now - 1800,
            "logged": True,
            "label": "起こしの受理照会",
            "last": now - 60,
            "hint": "配送IDを次の点検で確認する",
        },
        "wake_release": {
            "reason": "終了と解放を確定できない",
            "since": now - 1800,
            "logged": True,
            "label": "前任の書き込みの解放確認",
            "last": now - 60,
            "hint": "前任の正式な終了を次の点検で確認する",
        },
    }
    state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(process_loop_status, "clock", lambda: now)
    monkeypatch.setattr(process_loop_status, "_history", lambda *_args, **_kwargs: process_loop_status.History({}, {}))
    monkeypatch.setattr(process_loop_status, "orchestrator_display", lambda *_args: "停止")
    (state_path.parent / "judgment.json").write_text("{}", encoding="utf-8")
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        if failure_host is not None:

            async def add_host(route: playwright.async_api.Route) -> None:
                response = await route.fetch()
                await route.fulfill(response=response, json={**await response.json(), "host": failure_host})

            await page.route("**/api/process-loop/status*", add_host)
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-log-button").click()
        status = page.locator("#process-loop-status")
        await expect(_summary_value(status, "スーパーバイザー")).to_have_text("稼働中")
        await expect(status.locator("dt")).to_have_count(2)
        await expect(status).not_to_contain_text(re.compile("要打ち手|失敗|atk agents|atk wi|回答待ち|診断"))
