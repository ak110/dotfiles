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
from agent_toolkit._testing.serve_browser_layout_support import (
    assert_identifiers_unbroken,
    assert_no_brackets_at_line_edges,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401  # pylint: disable=unused-import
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
          const style = getComputedStyle(status);
          return {
            status: box(status),
            content: {left: status.getBoundingClientRect().left + parseFloat(style.paddingLeft),
              right: status.getBoundingClientRect().right - parseFloat(style.paddingRight)},
            paddingBottom: parseFloat(style.paddingBottom),
            borderBottom: parseFloat(style.borderBottomWidth),
            headings: status.querySelectorAll("h1, h2, h3, h4, h5, h6").length,
            tools: box(tools),
            toggles: [...tools.querySelectorAll(":scope > details > summary")].map(box),
            stamp: box(document.getElementById("process-loop-status-at")),
            summary: box(summary),
            itemGap: parseFloat(getComputedStyle(summary.children[0]).marginRight),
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
    """状況欄が見出しの行を持たず、開閉の並びを要点の1行目へ回り込ませた高さに収まることを確かめる。  pyfltr: allow-comment

    欄の高さの上限をpxの定数で固定すると、描画環境のフォントの字幅で折り返しの行数が変わって外れる
    （390px幅で手元122.5px、CIのDebian 147.5px）。高さを決める並び方の規則を同じ描画の中で比べる。
    """
    assert layout["headings"] == 0, layout
    tools = layout["tools"]
    assert tools["top"] <= layout["status"]["top"] + layout["items"][0]["height"], layout
    assert all(toggle["top"] < tools["bottom"] and toggle["bottom"] > tools["top"] for toggle in layout["toggles"]), layout
    assert layout["stamp"]["top"] < tools["bottom"] and layout["stamp"]["bottom"] > tools["top"], layout
    items = layout["items"]
    for previous, item in zip(items, items[1:], strict=False):
        if item["top"] < previous["bottom"] - 0.5:
            continue
        # pyfltr: allow-comment 開閉の並びの横の行では、残りの幅は開閉の並びの左端までになる。
        beside_tools = previous["top"] < tools["bottom"] and previous["bottom"] > tools["top"]
        right = tools["left"] if beside_tools else layout["content"]["right"]
        width = item["contentRight"] - item["left"]
        assert previous["contentRight"] + layout["itemGap"] + width > right - 0.5, (previous, item, layout)
    for item in items:
        assert item["height"] < 2 * item["term"]["height"] or item["width"] >= layout["content"]["right"] - item["left"] - 0.5
    # pyfltr: allow-comment 開閉の並びの下の行は、開閉の並びの左端で折り返さず欄の幅を使う。
    below = [item for item in items if item["top"] >= tools["bottom"]]
    assert all(item["left"] <= layout["content"]["left"] + 0.5 for item in below[:1]), layout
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
        events = page.locator("#process-loop-transcript > .event")
        newest = events.filter(has_text=texts[-1])
        await expect(newest).to_be_in_viewport()
        assert await events.count() < len(texts)
        await expect(page.locator(".screen:not([hidden]) nav.app-nav a[aria-current='page']")).to_have_text("process-loop")
        response = await page.request.get(f"http://127.0.0.1:{port}/api/process-loop/status")
        assert response.ok
        resources = await response.json()
        assert resources["load"] == [0.25, 8] and resources["pressure"] == [4, 0, 0.0]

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
        # pyfltr: allow-comment 状況欄は要点の行と畳んだ内訳だけで低く保ち、欄の中にスクロールバーを出さない。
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
        await page.route("**/api/process-loop/status", hold_status, times=1)
        await page.clock.install()
        # pyfltr: allow-comment 狭い幅で状況欄を折り返させ、発話の欄が末尾とみなす距離より大きく縮むようにする。
        await page.set_viewport_size({"width": 360, "height": 800})
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        events = page.locator("#process-loop-transcript > .event")
        scroller = page.locator("#process-loop-app")
        try:
            await expect(events.last).to_contain_text(f"世代3の応答{_PER_GENERATION - 1}")
            height_before = await scroller.evaluate("element => element.clientHeight")
        finally:
            status_release.set()
        await expect(page.locator("#process-loop-status-at")).to_contain_text("集計")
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
async def test_stopped_supervisor_shows_start_command(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _write_orchestrators(tmp_path, monkeypatch, running=False)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/")
        await page.locator("nav.app-nav").get_by_role("link", name="process-loop").click()
        assert page.url == f"http://127.0.0.1:{port}/process-loop"
        await expect(page.locator("#process-loop-transcript > .event").filter(has_text=texts[-1])).to_be_in_viewport()
        # pyfltr: allow-comment 停止と起動の手は要打ち手の1か所だけに示し、停止の結果として確かめられない要因を並べない。
        actions = _summary_value(page.locator("#process-loop-status"), "要打ち手")
        await expect(actions).to_have_text("スーパーバイザーの停止（atk wi process-loop run で起動）")
        await expect(page.get_by_text("スーパーバイザーが止まっています")).to_have_count(0)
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
@pytest.mark.parametrize("failure_host", [None, "fixture-remote"])
async def test_failures_that_continue_show_the_operation_reason_and_what_to_do(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failure_host: str | None
) -> None:
    """失敗継続の通知から開いた時に、続いている操作と理由、打てる手が要打ち手に出る。  pyfltr: allow-comment"""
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
    monkeypatch.setattr(process_loop_status, "_history", lambda *_args, **_kwargs: ({}, {}))
    monkeypatch.setattr(process_loop_status, "_queue", lambda _ops: [])
    monkeypatch.setattr(process_loop_status, "_usage", lambda _now: {"Claude": False, "Codex": False})
    monkeypatch.setattr(process_loop_status, "_alternatives", lambda _usage, _now: {})
    monkeypatch.setattr(process_loop_status, "_orchestrator_stopped", lambda *_args: True)
    monkeypatch.setattr(process_loop_status.status_resources, "queue_pressure", lambda _now: (2, 0, 0))
    monkeypatch.setattr(process_loop_status.status_resources, "load_pressure", lambda: (0.0, 2))
    (state_path.parent / "judgment.json").write_text("{}", encoding="utf-8")
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        if failure_host is not None:

            async def add_host(route: playwright.async_api.Route) -> None:
                response = await route.fetch()
                await route.fulfill(response=response, json={**await response.json(), "host": failure_host})

            await page.route("**/api/process-loop/status", add_host)
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        actions = _summary_value(page.locator("#process-loop-status"), "要打ち手")
        await expect(actions).to_contain_text("オーケストレーターの起動の失敗（")
        await expect(actions).to_contain_text(
            "agy: agy CLI failed）：atk agents listで管理サービスが応答するかと、理由のengineを使えるかを確かめる"
        )
        if failure_host is not None:
            await expect(actions).to_contain_text(f"{failure_host} で atk wi process-loop logs")
        # 通知の上限前の失敗は自動の試し直しで解けることが多いため出さない。  # pyfltr: allow-comment
        await expect(actions).not_to_contain_text("オーケストレーターへの送信")
        await expect(actions).not_to_contain_text("send_failed")
        await expect(actions).not_to_contain_text("起こしの受理照会")
        await expect(actions).not_to_contain_text("前任の書き込みの解放確認")
        # pyfltr: allow-comment 起動の失敗の行が同じ状態を示すため、オーケストレーターの「停止」は重ねて出さない。
        await expect(actions).not_to_contain_text("オーケストレーターの停止")
        # 項目の文の中にも読点があるため、1項目1行で並べる。  # pyfltr: allow-comment
        lines = (await actions.inner_text()).split("\n")
        assert len(lines) == 2, lines
        assert lines[0].startswith("オーケストレーターの起動の失敗（"), lines
        assert lines[1].startswith("オーケストレーターの失敗（") and lines[1].endswith("止まった理由を確かめる"), lines
        # 折り返した2行目以降は字下げし、次の項目の行頭と見分けられるようにする。  # pyfltr: allow-comment
        await page.set_viewport_size({"width": 390, "height": 900})
        starts = await actions.locator(".process-loop-status-failure").first.evaluate(
            """item => {
              const range = document.createRange();
              range.selectNodeContents(item);
              const lefts = [...new Set([...range.getClientRects()].map(rect => Math.round(rect.top)))].map(top =>
                Math.min(...[...range.getClientRects()].filter(rect => Math.round(rect.top) === top).map(rect => rect.left)));
              return lefts;
            }"""
        )
        assert len(starts) >= 2 and all(left > starts[0] for left in starts[1:]), starts
        # 打てる手のコマンドと日時は、どの幅でも途中で折らない。  # pyfltr: allow-comment
        for width in (1280, 390):
            await page.set_viewport_size({"width": width, "height": 900})
            await assert_identifiers_unbroken(
                page,
                context=f"要打ち手（幅{width}）",
                required=("atk agents list", "atk wi process-loop logs", "agy: agy CLI failed"),
            )
            # pyfltr: allow-comment 識別子を次の行へ送っても、行末に開き括弧、行頭に閉じ括弧・句読点を残さない。
            lines = await assert_no_brackets_at_line_edges(actions, context=f"要打ち手（幅{width}）")
            if width == 390:
                assert len(lines) > 2, lines
            if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                await page.screenshot(
                    path=pathlib.Path(directory) / f"process-loop-diagnostic-{failure_host or 'local'}-{width}.png"
                )
        await page.locator("#process-loop-status-details summary").click()
        details = page.locator("#process-loop-status-values")
        diagnostics = details.locator("dt").get_by_text("次の点検で確認", exact=True).locator("xpath=following-sibling::dd[1]")
        await expect(diagnostics).to_have_count(2)
        await expect(diagnostics.first).to_be_visible()
        await expect(diagnostics).to_contain_text(["配送IDを次の点検で確認する", "前任の正式な終了を次の点検で確認する"])
