import asyncio
import functools
import json
import os
import pathlib
import re
import shutil
import sys
import typing
from types import SimpleNamespace

import playwright.async_api
import pytest

from agent_toolkit._atk.loop import judgment, supervisor_records
from agent_toolkit._atk.serve import process_loop_remote, process_loop_status, wi_operations
from agent_toolkit._common import host_homes, state_paths, usage_forecast
from agent_toolkit._common.message_format import auto_message
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing.serve_browser_layout_support import (
    assert_identifiers_unbroken,
    assert_no_brackets_at_line_edges,
)
from agent_toolkit._testing.serve_browser_records_support import _record_lanes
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
    """状況欄の見出しの行と要点の行の位置・幅・文字の大きさを、同じ描画の中で比べられる形で返す。  pyfltr: allow-comment"""
    return await page.evaluate(
        """() => {
          const box = node => node.getBoundingClientRect().toJSON();
          const parts = node => [...node.children].map(part => ({
            ...box(part),
            contentRight: Math.max(part.getBoundingClientRect().left,
              ...[...part.children].map(child => child.getBoundingClientRect().right)),
          }));
          const head = document.querySelector("#process-loop-status .process-loop-status-head");
          const status = document.getElementById("process-loop-status");
          const summary = document.getElementById("process-loop-status-summary");
          const style = getComputedStyle(status);
          return {
            status: box(status),
            rowGap: parseFloat(style.rowGap),
            paddingBottom: parseFloat(style.paddingBottom),
            borderBottom: parseFloat(style.borderBottomWidth),
            head: box(head),
            headGap: parseFloat(getComputedStyle(head).columnGap),
            headParts: parts(head).map(part => ({...part, contentRight: part.right})),
            toggles: [...status.querySelectorAll(":scope > details > summary")].map(box),
            summary: box(summary),
            columnGap: parseFloat(getComputedStyle(summary).columnGap),
            items: parts(summary).map((item, index) => ({...item, term: box(summary.children[index].querySelector("dt"))})),
            headingSize: parseFloat(getComputedStyle(document.getElementById("process-loop-status-heading")).fontSize),
            summarySize: parseFloat(getComputedStyle(summary).fontSize),
            appTop: box(document.getElementById("process-loop-app")).top,
          };
        }"""
    )


def _assert_wraps_only_when_full(parts: list[dict[str, typing.Any]], right: float, gap: float) -> None:
    """次の行へ折り返した要素が、前の行の残りの幅に入らなかったことを確かめる。  pyfltr: allow-comment"""
    for previous, part in zip(parts, parts[1:], strict=False):
        if part["top"] >= previous["bottom"] - 0.5:
            assert previous["contentRight"] + gap + part["contentRight"] - part["left"] > right - 0.5, (previous, part)


def _assert_status_is_compact(layout: dict[str, typing.Any]) -> None:
    """状況欄が、見出しの行と要点の行を詰めて折り返した高さに収まることを確かめる。  pyfltr: allow-comment

    欄の高さの上限をpxの定数で固定すると、描画環境のフォントの字幅で折り返しの行数が変わって外れる
    （390px幅で手元122.5px、CIのDebian 147.5px。手元では見出しと集計時刻が列の幅に1pxの余りで収まる）。
    高さを決める並び方の規則を同じ描画の中で比べる。
    """
    first = layout["headParts"][0]
    assert all(toggle["top"] < first["bottom"] and toggle["bottom"] > first["top"] for toggle in layout["toggles"]), layout
    _assert_wraps_only_when_full(layout["headParts"], layout["head"]["right"], layout["headGap"])
    items = layout["items"]
    _assert_wraps_only_when_full(items, layout["summary"]["right"], layout["columnGap"])
    for item in items:
        assert item["height"] < 2 * item["term"]["height"] or item["width"] >= layout["summary"]["width"] - 0.5, layout
    assert layout["summary"]["top"] <= layout["head"]["bottom"] + layout["rowGap"] + 0.5, layout
    assert layout["summary"]["bottom"] <= max(item["bottom"] for item in items) + 0.5, layout
    assert layout["status"]["bottom"] <= layout["summary"]["bottom"] + layout["paddingBottom"] + layout["borderBottom"] + 0.5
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


async def _within_status_without_scrolling(status: playwright.async_api.Locator, *labels: str) -> list[str]:
    """先頭までスクロールした状態欄の表示範囲に、見出しか値が収まらないラベルを返す。  pyfltr: allow-comment"""
    return await status.evaluate(
        """(element, labels) => {
          element.scrollTop = 0;
          const box = element.getBoundingClientRect();
          const bottom = box.top + element.clientHeight;
          const terms = [...element.querySelectorAll("dt")];
          return labels.filter(label => {
            const term = terms.find(item => item.textContent.includes(label));
            const value = term?.nextElementSibling;
            if (!term || value?.tagName !== "DD") return true;
            return term.getBoundingClientRect().top < box.top || value.getBoundingClientRect().bottom > bottom + 1;
          });
        }""",
        list(labels),
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_status_updates_at_boundary_without_new_utterances(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _write_orchestrators(tmp_path, monkeypatch, running=True)
    supervisor = tmp_path / "state" / "agent-toolkit" / "process-loop" / "supervisor"
    at = 1_796_562_000
    now = at + 1799
    run_times: list[float] = []
    _record_lanes({"lane-1": ()})
    monkeypatch.setattr(process_loop_status, "clock", lambda: now)

    def reading(*, now: float):
        return {"observed_at": now, "resets_at": now + 7 * 86400}, usage_forecast.Forecast("sufficient", percent=99)

    monkeypatch.setattr(process_loop_status.claude_quota_guard, "observed", reading)
    resolve = process_loop_status.config.resolve_for_current_account
    monkeypatch.setattr(
        process_loop_status.config,
        "resolve_for_current_account",
        lambda key: "true" if key == "claude_worker_quota_guard" else resolve(key),
    )
    monkeypatch.setattr(
        process_loop_status.config, "parse_unresolved_model_candidates", lambda _stage: [("claude", "sonnet", "medium")]
    )
    monkeypatch.setattr(process_loop_status.codex_connection, "provider_entries", lambda _role: ())
    claude = process_loop_status.claude_connection
    monkeypatch.setattr(claude, "managed", lambda: True)
    monkeypatch.setattr(claude, "isolation_env_files", tuple)
    monkeypatch.setattr(claude, "subscription_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(claude, "_api_env_file", lambda kind: ("fixture", None) if kind == "payg" else (None, None))

    def budget(_engine: str) -> SimpleNamespace:
        return SimpleNamespace(allowed=now < at + 1800, budget_usd=10.0, used_usd=10.0)

    monkeypatch.setattr(claude.config_resolution, "payg_budget_status", budget)
    monkeypatch.setattr(claude, "payg_budget_status", budget)
    monkeypatch.setattr(process_loop_status.status_resources, "queue_pressure", lambda _now: (2, 6, 12))
    monkeypatch.setattr(process_loop_status.status_resources, "load_pressure", lambda: (5.0, 2))
    state_file = supervisor / "state.json"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    state["orchestrator"] = _SESSIONS[-1]
    state["orchestrators"][0]["started_at"] = at - 10
    state["orchestrators"][1].update(predecessor=_SESSIONS[0], started_at=at - 5)
    state_file.write_text(json.dumps(state), encoding="utf-8")
    judgment.update(supervisor, _SESSIONS[-1], "lane_reason", "対象が重なる")
    judgment.update(supervisor, _SESSIONS[-1], "action", "ユーザー判断が必要")

    def history(_notes: pathlib.Path, stamp: float, *, observations: bool = False):
        if observations:
            return {}, {"waiting.md": at}
        run_times.append(stamp)
        return {"new.md": at - 1, "another.md": at + 1}, {"adopted.md": at - 3601}

    monkeypatch.setattr(process_loop_status, "_history", history)
    records = [
        dict(filename="waiting.md", kind="awi", state="inbox", ready=True, answered=None, awaiting_observation=True),
        dict(
            filename="incoming.md",
            kind="awi",
            state="hold",
            ready=False,
            answered=None,
            awaiting_observation=False,
            merge_branch=True,
        ),
        dict(filename="question.md", kind="uwi", state="inbox", ready=False, answered=False, awaiting_observation=False),
    ]
    monkeypatch.setattr(process_loop_status, "_queue", lambda _ops: records)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        url = f"http://127.0.0.1:{port}/process-loop"
        await page.goto(url)
        status = page.locator("#process-loop-status")
        await expect(status).to_contain_text(
            "採用 0件（マージ用AWIを含めると 0件）、統合済み（観測待ち） 1件、新規 1件、交代 1件"
        )
        await expect(status).to_contain_text(
            "採用 1件（マージ用AWIを含めると 1件）、統合済み（観測待ち） 1件、新規 1件、交代 1件"
        )
        await expect(_summary_value(status, "処理可能なWI")).to_have_text("1件（うち通常のAWI 1件）")
        await expect(_summary_value(status, "回答待ちのUWI")).to_have_text("1件")
        await expect(status).to_contain_text("ready 0件、保留 1件、処理中 0件")
        await expect(status).to_contain_text("対象が重なる")
        await expect(status).to_contain_text("現在のレーン構成")
        await expect(status).to_contain_text("停止：週次枠の保護")
        await expect(status).to_contain_text("Claude・予算内の従量課金")
        await expect(status).not_to_contain_text("Claude・サブスクリプション")
        await expect(status).to_contain_text("1本")
        await expect(status).to_contain_text("6件（2枠、最長 12秒）")
        await expect(status).to_contain_text("5.00（2コア）")
        # pyfltr: allow-comment 確かめられない要因は内訳の各欄が「未確認」と示すため、要打ち手には並べない。
        await expect(_summary_value(status, "要打ち手")).not_to_contain_text("未確認: ")
        await expect(status).to_contain_text("ユーザー判断が必要")
        await expect(page.locator("#process-loop-transcript > .event").last).to_contain_text(texts[-1])

        await page.reload()
        await expect(status).to_contain_text("ユーザー判断が必要")
        assert run_times == [at]
        stamp = page.locator("#process-loop-status-at")
        value_before = await stamp.inner_text()
        judgment.update(supervisor, _SESSIONS[-1], "action", "")
        _record_lanes({"lane-2": ()})
        now = at + 1800
        await page.clock.fast_forward(11_000)
        await expect(stamp).not_to_have_text(value_before)
        await expect(status).to_contain_text(
            "採用 0件（マージ用AWIを含めると 0件）、統合済み（観測待ち） 0件、新規 1件、交代 0件"
        )
        await expect(status).to_contain_text("古い記録")
        await expect(status).not_to_contain_text("Claude・予算内の従量課金")
        await expect(status).not_to_contain_text("ユーザー判断が必要")
        assert run_times == [at, at + 1800]


@pytest.mark.asyncio(loop_scope="session")
async def test_status_distinguishes_absence_from_unavailable_input(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    supervisor = tmp_path / "state" / "agent-toolkit" / "process-loop" / "supervisor"
    start = 1_796_562_000
    now = start
    records: list[dict[str, object]] | None = []

    def history(_notes: pathlib.Path, _now: float, *, observations: bool = False):
        return ({}, {}) if records is not None else None

    monkeypatch.setattr(process_loop_status, "clock", lambda: now)
    monkeypatch.setattr(process_loop_status, "_history", history)
    monkeypatch.setattr(process_loop_status, "_queue", lambda _ops: records)
    monkeypatch.setattr(process_loop_status, "_usage", lambda _now: {"Claude": False, "Codex": False})
    monkeypatch.setattr(process_loop_status, "_alternatives", lambda _usage, _now: {})
    monkeypatch.setattr(process_loop_status, "_orchestrator_stopped", lambda *_args: False)
    monkeypatch.setattr(process_loop_status.status_resources, "queue_pressure", lambda _now: (2, 0, 0))
    monkeypatch.setattr(process_loop_status.status_resources, "load_pressure", lambda: (0.0, 2))
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        status = page.locator("#process-loop-status")
        actions = _summary_value(status, "要打ち手")
        await expect(_summary_value(status, "処理可能なWI")).to_have_text("0件（うち通常のAWI 0件）")
        await expect(status).to_contain_text("記録なし")
        await expect(status).to_contain_text("0本")
        await expect(actions).to_have_text("なし")

        (supervisor / "judgment.json").write_text("{broken", encoding="utf-8")
        now = start + 1800
        await page.clock.fast_forward(11_000)
        # pyfltr: allow-comment 確かめられない要因は列挙せず、該当が無いと言い切らない。
        await expect(actions).to_have_text("未確認")
        (supervisor / "judgment.json").write_text("{}", encoding="utf-8")
        records = [dict(kind="awi", ready=True, answered=None)]
        now = start + 3600
        await page.clock.fast_forward(11_000)
        await expect(actions).to_have_text("残りが減らない")

        records = []
        now = start + 5400
        await page.clock.fast_forward(11_000)
        await expect(actions).to_have_text("なし")

        records = None
        now = start + 7200
        await page.clock.fast_forward(11_000)
        await expect(status).to_contain_text(
            "採用 未確認（マージ用AWIを含めると 未確認）、統合済み（観測待ち） 未確認、新規 未確認"
        )
        await expect(actions).not_to_contain_text("未確認: ")


@pytest.mark.cpu_limit(1.0, reason="レーン数の表示を2幅で描き、内訳を開いた状態を2つの高さで描き直して測る")
@pytest.mark.asyncio(loop_scope="session")
async def test_lane_counts_separate_integration_lanes_and_stack_on_narrow_screens(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    merges = [f"20261207-120000-00{index}.md" for index in range(2)]
    lanes = {
        "lane-1": frozenset(f"20261207-010000-{index:03}.md" for index in range(10)),
        "lane-2": frozenset(f"20261207-020000-{index:03}.md" for index in range(4)),
        "lane-3": frozenset({"20261207-030000-000.md"}),
        "merge": frozenset(merges),
    }
    merge_names: frozenset[str] | None = frozenset(merges)
    usage: dict[str, bool | None] = {"Claude": False, "Codex": False}
    start = 1_796_562_000
    now = start
    monkeypatch.setattr(process_loop_status, "clock", lambda: now)
    monkeypatch.setattr(process_loop_status, "_history", lambda *_args, **_kwargs: ({}, {}))
    monkeypatch.setattr(process_loop_status, "_queue", lambda _ops: [])
    monkeypatch.setattr(process_loop_status, "_merge_names", lambda _ops: merge_names)
    monkeypatch.setattr(process_loop_status, "_usage", lambda _now: usage)
    monkeypatch.setattr(process_loop_status, "_alternatives", lambda _usage, _now: {})
    _record_lanes(lanes)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        status = page.locator("#process-loop-status")
        await expect(status).to_contain_text("4本（通常のレーンのWI 10・4・1件、統合レーン 1本）")
        for width in (320, 1280):
            await page.set_viewport_size({"width": width, "height": 640})
            outside = await _within_status_without_scrolling(status, "要打ち手", "稼働中のレーン")
            assert not outside, f"{width}pxで{outside}が状態欄の表示範囲の外にある"

        # 要因の多くが未確認になっても、  pyfltr: allow-comment
        # レーンの行と要打ち手の見出しは欄の先頭の表示範囲に残る。  pyfltr: allow-comment
        usage = {"Claude": None, "Codex": None}
        monkeypatch.setattr(process_loop_status.status_resources, "queue_pressure", lambda _now: None)
        monkeypatch.setattr(process_loop_status.status_resources, "load_pressure", lambda: None)
        now = start + 1800
        await page.set_viewport_size({"width": 320, "height": 640})
        await page.reload()
        actions = status.locator("dt", has_text="要打ち手").locator("xpath=following-sibling::dd[1]")
        await expect(actions).to_have_text(re.compile(r"^オーケストレーターの停止"), timeout=1000)
        assert not await _within_status_without_scrolling(status, "稼働中のレーン"), "要打ち手が長い時にレーンの行が欄の外"
        await status.evaluate("element => { element.scrollTop = 0; }")
        box, term_box = await status.bounding_box(), await status.locator("dt", has_text="要打ち手").bounding_box()
        assert box is not None and term_box is not None
        bottom = box["y"] + await status.evaluate("element => element.clientHeight")
        assert term_box["y"] + term_box["height"] <= bottom + 1, "要打ち手が長い時に見出しが欄の外"
        # pyfltr: allow-comment 以降は要因が確認できた通常の状態で、内訳の開閉と狭い画面の配置を測る。
        usage = {"Claude": False, "Codex": False}
        monkeypatch.setattr(process_loop_status.status_resources, "queue_pressure", lambda _now: (2, 0, 0))
        monkeypatch.setattr(process_loop_status.status_resources, "load_pressure", lambda: (0.0, 2))
        now = start + 3600
        await page.set_viewport_size({"width": 360, "height": 800})
        await page.reload()
        await expect(actions).not_to_contain_text("未確認")
        label = status.locator("#process-loop-status-summary dt", has_text="稼働中のレーン")
        value = label.locator("xpath=following-sibling::dd[1]")
        label_box, value_box = await label.bounding_box(), await value.bounding_box()
        section_box = await status.bounding_box()
        assert label_box is not None and value_box is not None and section_box is not None
        assert value_box["x"] + value_box["width"] <= section_box["x"] + section_box["width"] + 0.5
        await status.locator("#process-loop-status-details > summary").click()
        # pyfltr: allow-comment 内訳を開いても状況欄の高さは変わらず、発話欄が画面の3割以上残る。
        for height in (800, 640):
            await page.set_viewport_size({"width": 360, "height": height})
            opened = await status.evaluate(
                """element => ({status: element.getBoundingClientRect().height,
                  app: document.getElementById("process-loop-app").clientHeight / innerHeight})"""
            )
            assert opened["app"] >= 0.3, opened
            assert opened["status"] == section_box["height"], opened
            if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                await page.screenshot(path=pathlib.Path(directory) / f"process-loop-status-open-360x{height}.png")
        await page.set_viewport_size({"width": 360, "height": 800})
        detail_label = status.locator("#process-loop-status-values dt", has_text="検証枠の待ち")
        detail_value = detail_label.locator("xpath=following-sibling::dd[1]")
        detail_label_box, detail_value_box = await detail_label.bounding_box(), await detail_value.bounding_box()
        assert detail_label_box is not None and detail_value_box is not None
        assert detail_value_box["y"] >= detail_label_box["y"] + detail_label_box["height"]
        stamp = status.locator("#process-loop-status-at")
        for width in (320, 360):
            await page.set_viewport_size({"width": width, "height": 800})
            line_height = await stamp.evaluate("element => parseFloat(getComputedStyle(element).lineHeight)")
            stamp_box = await stamp.bounding_box()
            assert stamp_box is not None
            assert stamp_box["height"] < 2 * line_height, f"{width}pxで集計時刻が折り返した"
        await page.set_viewport_size({"width": 1280, "height": 800})
        detail_label_box, detail_value_box = await detail_label.bounding_box(), await detail_value.bounding_box()
        assert detail_label_box is not None and detail_value_box is not None
        beside = detail_value_box["x"] > detail_label_box["x"] + detail_label_box["width"]
        assert beside and abs(detail_value_box["y"] - detail_label_box["y"]) < 1, "1280pxで内訳の見出しと値が2列に並ばない"

        merge_names = None
        now = start + 5400
        await page.set_viewport_size({"width": 1280, "height": 800})
        await page.reload()
        await expect(status).to_contain_text("4本（WIの件数は未確認）")


@pytest.mark.asyncio(loop_scope="session")
async def test_supervisor_on_another_host_is_shown_with_its_host(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """serveのホストで止まっていても、別のホストで動くスーパーバイザーの発話と稼働を表示する。

    内訳にそのホストを示す。  pyfltr: allow-comment
    """
    texts = _write_orchestrators(tmp_path, monkeypatch, running=False)
    remote = tmp_path / "remote-supervisor"
    shutil.copytree(tmp_path / "state" / "agent-toolkit" / "process-loop" / "supervisor", remote)
    identity = ProcessIdentity.of(os.getpid())
    assert identity is not None
    (remote / "runner.json").write_text(json.dumps({"pid": os.getpid(), "process": identity.payload()}), encoding="utf-8")
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    operations = wi_operations.Operations(tmp_path / "notes")

    async def supervisor_host(_context: object, local_running: bool) -> str | None:
        assert local_running is False
        return "scorpionfish04"

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        assert host == "scorpionfish04"
        if op == process_loop_remote.STATUS:
            return {"status": process_loop_status.collect(operations, remote, args["at"], args["previous"])}
        return process_loop_remote.payload(op, args, directory=remote)

    monkeypatch.setattr(process_loop_remote, "supervisor_host", supervisor_host)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.set_viewport_size({"width": 360, "height": 640})
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await expect(page.locator("#process-loop-transcript > .event").last).to_contain_text(texts[-1])
        await expect(_summary_value(page.locator("#process-loop-status"), "要打ち手")).not_to_contain_text(
            "スーパーバイザーの停止、"
        )
        details = page.locator("#process-loop-status-details")
        await details.locator("summary").click()
        host = details.locator("dt").get_by_text("スーパーバイザーのホスト", exact=True)
        await expect(host.locator("xpath=following-sibling::dd[1]")).to_have_text("scorpionfish04")
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-remote-host-360x640.png")


def _host_records(tmp_path: pathlib.Path, name: str, generation: int, count: int) -> tuple[pathlib.Path, list[str]]:
    directory = tmp_path / "hosts" / name
    directory.mkdir(parents=True)
    session = f"44444444-0000-4000-8000-{generation:012d}"
    orchestrators = [{"generation": generation, "session_id": session, "started_at": 0, "reason": "起動"}]
    (directory / "state.json").write_text(json.dumps({"orchestrators": orchestrators}), encoding="utf-8")
    texts = [f"{name}の応答{index}" for index in range(count)]
    lines = [
        {"type": "assistant", "timestamp": "2026-12-08T00:00:00Z", "message": {"content": [{"type": "text", "text": text}]}}
        for text in texts
    ]
    record = tmp_path / "claude" / "projects" / "-hosts" / f"{session}.jsonl"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
    return directory, texts


@pytest.mark.cpu_limit(1.0, reason="1ページを超える発話を描画し、ホストを替えながら読み直す")
@pytest.mark.asyncio(loop_scope="session")
async def test_switching_the_supervisor_host_replaces_the_utterances(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """表示するホストが替わると、新しいホストの発話だけに置き換わる。

    世代の大小と古い側の読み込み中の切り替えによらない。  pyfltr: allow-comment
    """
    local = _write_orchestrators(tmp_path, monkeypatch, running=False)
    hosts = {
        "host-a": _host_records(tmp_path, "host-a", 7, 210),
        "host-b": _host_records(tmp_path, "host-b", 1, 3),
        "host-c": _host_records(tmp_path, "host-c", 9, 2),
    }
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    current: dict[str, str | None] = {"host": "host-a"}

    async def supervisor_host(_context: object, _local_running: bool) -> str | None:
        return current["host"]

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        assert op == process_loop_remote.TRANSCRIPT
        return process_loop_remote.payload(op, args, directory=hosts[host][0])

    monkeypatch.setattr(process_loop_remote, "supervisor_host", supervisor_host)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        events = page.locator("#process-loop-transcript > .event")
        await expect(events.last).to_contain_text(hosts["host-a"][1][-1])

        for host, expected in (("host-b", hosts["host-b"][1]), ("host-c", hosts["host-c"][1]), (None, local)):
            current["host"] = host
            await page.clock.fast_forward(11_000)
            await expect(events.last).to_contain_text(expected[-1])
            if host is not None:
                await expect(events).to_have_count(len(expected))
            await expect(page.locator("#process-loop-transcript")).not_to_contain_text("host-a")

        current["host"] = "host-a"
        await page.clock.fast_forward(11_000)
        await expect(events.last).to_contain_text(hosts["host-a"][1][-1])
        current["host"] = "host-b"
        await page.locator("#process-loop-app").evaluate("element => { element.scrollTop = 0; }")
        await expect(events).to_have_count(len(hosts["host-b"][1]))
        await expect(page.locator("#process-loop-transcript")).not_to_contain_text("host-a")


@pytest.mark.cpu_limit(1.0, reason="1ページを超える発話を描画し、古いページの応答を保留したままホストを替える")
@pytest.mark.asyncio(loop_scope="session")
async def test_host_switch_while_an_older_page_is_pending_hides_the_old_hosts_utterances(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧ホストが古いページの要求を受理して応答を保留している間にホストが替わっても、状況欄と発話欄のホストは揃う。

    旧ホストの発話は状況欄が新しいホストを示した時点で外れ、保留が解けた後の応答でも戻らない。  pyfltr: allow-comment
    """
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    hosts = {"host-a": _host_records(tmp_path, "host-a", 7, 210), "host-b": _host_records(tmp_path, "host-b", 1, 3)}
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    operations = wi_operations.Operations(tmp_path / "notes")
    current = {"host": "host-a"}
    accepted = asyncio.Event()
    release = asyncio.Event()

    async def supervisor_host(_context: object, _local_running: bool) -> str | None:
        return current["host"]

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        directory = hosts[host][0]
        if op == process_loop_remote.STATUS:
            return {"status": process_loop_status.collect(operations, directory, args["at"], args["previous"])}
        if host == "host-a" and args.get("before") is not None:
            accepted.set()
            await release.wait()
        return process_loop_remote.payload(op, args, directory=directory)

    monkeypatch.setattr(process_loop_remote, "supervisor_host", supervisor_host)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        transcript = page.locator("#process-loop-transcript")
        details = page.locator("#process-loop-status-details")
        await details.locator("summary").click()
        host_term = details.locator("dt").get_by_text("スーパーバイザーのホスト", exact=True)
        status_host = host_term.locator("xpath=following-sibling::dd[1]")
        await expect(transcript.locator(".event").last).to_contain_text(hosts["host-a"][1][-1])
        await expect(status_host).to_have_text("host-a")

        await page.locator("#process-loop-app").evaluate("element => { element.scrollTop = 0; }")
        await asyncio.wait_for(accepted.wait(), timeout=5)
        current["host"] = "host-b"
        await page.clock.fast_forward(11_000)
        await expect(status_host).to_have_text("host-b")
        await expect(transcript).not_to_contain_text("host-a")
        await expect(transcript.locator(".event")).to_have_count(len(hosts["host-b"][1]))
        await expect(transcript.locator(".event").last).to_contain_text(hosts["host-b"][1][-1])
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-host-switch-pending-older-status.png")
            await details.locator("summary").click()
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-host-switch-pending-older-transcript.png")
            await details.locator("summary").click()

        release.set()
        await page.clock.fast_forward(11_000)
        await expect(status_host).to_have_text("host-b")
        await expect(transcript).not_to_contain_text("host-a")
        await expect(transcript.locator(".event")).to_have_count(len(hosts["host-b"][1]))


@pytest.mark.cpu_limit(1.0, reason="1ページを超える発話を描画し、応答を保留・遅延させながらホストを3回替える")
@pytest.mark.asyncio(loop_scope="session")
async def test_utterances_follow_the_latest_status_host_across_consecutive_switches(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """発話欄は状況欄が最後に示したホストの発話だけを採る。

    A→B→Cと続けて替わりBの応答が後から届く場合と、状況欄より遅れて旧ホストの応答が返る場合を含む。  pyfltr: allow-comment
    """
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    hosts = {
        "host-a": _host_records(tmp_path, "host-a", 7, 210),
        "host-b": _host_records(tmp_path, "host-b", 1, 3),
        "host-c": _host_records(tmp_path, "host-c", 9, 2),
    }
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    operations = wi_operations.Operations(tmp_path / "notes")
    # pyfltr: allow-comment 状況欄と発話はそれぞれ要求ごとにホストを決めるため、両者を別々に替えて遅れを作る。
    current = {"status": "host-a", "transcript": "host-a"}
    hold_b = asyncio.Event()
    b_accepted = asyncio.Event()
    release_b = asyncio.Event()

    async def supervisor_host(_context: object, _local_running: bool) -> str | None:
        caller = sys._getframe(1).f_code.co_name  # pylint: disable=protected-access
        return current["transcript" if caller == "process_loop_transcript" else "status"]

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        directory = hosts[host][0]
        if op == process_loop_remote.STATUS:
            return {"status": process_loop_status.collect(operations, directory, args["at"], args["previous"])}
        if host == "host-b" and hold_b.is_set():
            b_accepted.set()
            await release_b.wait()
        return process_loop_remote.payload(op, args, directory=directory)

    monkeypatch.setattr(process_loop_remote, "supervisor_host", supervisor_host)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        transcript = page.locator("#process-loop-transcript")
        events = transcript.locator(".event")
        details = page.locator("#process-loop-status-details")
        await details.locator("summary").click()
        host_term = details.locator("dt").get_by_text("スーパーバイザーのホスト", exact=True)
        status_host = host_term.locator("xpath=following-sibling::dd[1]")
        await expect(events.last).to_contain_text(hosts["host-a"][1][-1])
        await expect(status_host).to_have_text("host-a")

        # pyfltr: allow-comment A→B（Bの最新のページの応答を保留）→C。Bの応答はCの表示の後に届く。
        hold_b.set()
        current.update(status="host-b", transcript="host-b")
        await page.clock.fast_forward(11_000)
        await asyncio.wait_for(b_accepted.wait(), timeout=5)
        await expect(status_host).to_have_text("host-b")
        await expect(transcript).not_to_contain_text("host-a")
        current.update(status="host-c", transcript="host-c")
        await page.clock.fast_forward(11_000)
        await expect(status_host).to_have_text("host-c")
        await expect(events).to_have_count(len(hosts["host-c"][1]))
        await expect(events.last).to_contain_text(hosts["host-c"][1][-1])
        release_b.set()
        hold_b.clear()
        await page.clock.fast_forward(11_000)
        await expect(status_host).to_have_text("host-c")
        await expect(transcript).not_to_contain_text("host-b")
        await expect(events).to_have_count(len(hosts["host-c"][1]))

        # pyfltr: allow-comment 状況欄はAへ替わったが、発話の応答はまだBを返す。Bの発話を採らずに読み直し中と示す。
        current.update(status="host-a", transcript="host-b")
        await page.clock.fast_forward(11_000)
        await expect(status_host).to_have_text("host-a")
        await expect(transcript).to_contain_text("host-aへ替わったため、発話を読み直しています。")
        await expect(events).to_have_count(0)
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-host-lagging-status.png")
            await details.locator("summary").click()
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-host-lagging-transcript.png")
            await details.locator("summary").click()
        current["transcript"] = "host-a"
        await page.clock.fast_forward(11_000)
        await expect(events.last).to_contain_text(hosts["host-a"][1][-1])
        await expect(status_host).to_have_text("host-a")
        await expect(transcript).not_to_contain_text("host-b")


@pytest.mark.asyncio(loop_scope="session")
async def test_failures_that_continue_show_the_operation_reason_and_what_to_do(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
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
            "hint": "journalctl --user -u atk-process-loop.serviceで止まった理由を確かめる",
        },
        "send": {
            "reason": "send_failed",
            "since": now - 600,
            "notified": False,
            "label": "オーケストレーターへの送信",
            "show_reason": False,
            "last": now - 60,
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
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        actions = _summary_value(page.locator("#process-loop-status"), "要打ち手")
        await expect(actions).to_contain_text("オーケストレーターの起動の失敗（")
        await expect(actions).to_contain_text(
            "agy: agy CLI failed）：atk agents listで管理サービスが応答するかと、理由のengineを使えるかを確かめる"
        )
        # 通知の上限前の失敗は自動の試し直しで解けることが多いため出さない。  # pyfltr: allow-comment
        await expect(actions).not_to_contain_text("オーケストレーターへの送信")
        await expect(actions).not_to_contain_text("send_failed")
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
                required=("atk agents list", "journalctl --user -u atk-process-loop.service", "agy: agy CLI failed"),
            )
            # pyfltr: allow-comment 識別子を次の行へ送っても、行末に開き括弧、行頭に閉じ括弧・句読点を残さない。
            lines = await assert_no_brackets_at_line_edges(actions, context=f"要打ち手（幅{width}）")
            if width == 390:
                assert len(lines) > 2, lines
