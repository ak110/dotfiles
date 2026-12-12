import json
import os
import pathlib
import re
from types import SimpleNamespace
from typing import Any

import playwright.async_api
import pytest

from agent_toolkit._atk.loop import judgment
from agent_toolkit._atk.serve import process_loop_status
from agent_toolkit._atk.serve.browser_process_loop_test import _SESSIONS, _app, _summary_value, _write_orchestrators
from agent_toolkit._atk.serve.process_loop_intervene_test import _Launches, _repos
from agent_toolkit._common import usage_forecast
from agent_toolkit._testing.serve_browser_records_support import _record_lanes
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_app,
    _browser_fixture,
    _hold_route,
    _serve,
)

pytestmark = [pytest.mark.browser]


def _detail_value(status: playwright.async_api.Locator, label: str) -> playwright.async_api.Locator:
    term = status.locator("#process-loop-status-values dt").get_by_text(label, exact=True)
    return term.locator("xpath=following-sibling::dd[1]")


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
    judgment.update_lane_reason(supervisor, _SESSIONS[-1], "対象が重なる")
    # pyfltr: allow-comment 撤去前のオーケストレーターが書いた打ち手（action）が残っていても、要打ち手には出さない。
    recorded = json.loads((supervisor / "judgment.json").read_text(encoding="utf-8"))
    recorded["action"] = {"text": "ユーザー判断が必要", "at": at}
    (supervisor / "judgment.json").write_text(json.dumps(recorded, ensure_ascii=False), encoding="utf-8")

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
    # pyfltr: allow-comment 旧版のホストの集計は要打ち手に回答待ちのUWIを含むため、その形でも件数の欄と重ねずに描画する。
    collect = process_loop_status.collect

    def legacy_collect(*args: Any, **kwargs: Any) -> dict[str, Any]:
        data = collect(*args, **kwargs)
        data["actions"]["回答待ちのUWI"] = True
        return data

    monkeypatch.setattr(process_loop_status, "collect", legacy_collect)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        url = f"http://127.0.0.1:{port}/process-loop"
        await page.goto(url)
        status = page.locator("#process-loop-status")
        cells = status.locator("#process-loop-windows td")
        await expect(cells).to_have_text(["0件", "1件", "0件", "1件", "1件", "1件", "1件", "1件", "1件", "1件"])
        await expect(_summary_value(status, "処理可能なWI")).to_have_text("1件")
        await expect(_summary_value(status, "着手できる通常のAWI")).to_have_text("1件")
        await expect(_summary_value(status, "回答待ちのUWI")).to_have_text("1件")
        # pyfltr: allow-comment 回答待ちのUWIは要打ち手に重ねず、件数の欄で強調する。
        await expect(_summary_value(status, "要打ち手")).not_to_contain_text("回答待ち")
        await expect(_summary_value(status, "回答待ちのUWI").locator("xpath=..")).to_have_class(
            re.compile("process-loop-status-attention")
        )
        await expect(_detail_value(status, "マージ用AWI ready")).to_have_text("0件")
        await expect(_detail_value(status, "マージ用AWI 保留")).to_have_text("1件")
        await expect(_detail_value(status, "マージ用AWI 処理中")).to_have_text("0件")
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
        await expect(status).not_to_contain_text("ユーザー判断が必要")
        await expect(page.locator("#process-loop-transcript > .event").last).to_contain_text(texts[-1])

        await page.reload()
        await expect(status).to_contain_text("対象が重なる")
        assert run_times == [at]
        stamp = page.locator("#process-loop-status-at")
        value_before = await stamp.inner_text()
        _record_lanes({"lane-2": ()})
        now = at + 1800
        await page.clock.fast_forward(11_000)
        await expect(stamp).not_to_have_text(value_before)
        await expect(cells).to_have_text(["0件", "1件", "0件", "1件", "0件", "1件", "1件", "2件", "0件", "1件"])
        await expect(status).to_contain_text("古い記録")
        await expect(status).not_to_contain_text("Claude・予算内の従量課金")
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
        ready = _summary_value(status, "処理可能なWI")
        await expect(ready).to_have_text("0件")
        await expect(_summary_value(status, "着手できる通常のAWI")).to_have_text("0件")
        await expect(status).to_contain_text("記録なし")
        await expect(status).to_contain_text("0本")
        await expect(actions).to_have_text("なし")

        (supervisor / "judgment.json").write_text("{broken", encoding="utf-8")
        now = start + 1800
        await page.clock.fast_forward(11_000)
        # pyfltr: allow-comment 判断の記録はレーンを増やさない理由だけを持つため、読めない時はその欄だけを「未確認」にする。
        await expect(_detail_value(status, "レーンを増やさない理由")).to_have_text("未確認")
        await expect(actions).to_have_text("なし")
        (supervisor / "judgment.json").write_text("{}", encoding="utf-8")
        records = [dict(kind="awi", state="processing", ready=True, answered=None)]
        now = start + 3600
        await page.clock.fast_forward(11_000)
        await expect(ready).to_have_text("1件")
        await expect(_summary_value(status, "着手できる通常のAWI")).to_have_text("0件")
        await expect(actions).to_have_text("残りが減らない")
        await expect(_detail_value(status, "レーンを増やさない理由")).to_have_text("記録なし")

        records.extend(
            [
                dict(kind="awi", state="inbox", ready=True, answered=None),
                dict(kind="awi", state="inbox", ready=True, answered=None, merge_branch="feat/x"),
                dict(kind="awi", state="inbox", ready=False, answered=None),
            ]
        )
        now = start + 5400
        await page.clock.fast_forward(11_000)
        await expect(ready).to_have_text("3件")
        await expect(_summary_value(status, "着手できる通常のAWI")).to_have_text("1件")

        records = []
        now = start + 7200
        await page.clock.fast_forward(11_000)
        await expect(actions).to_have_text("なし")

        records = None
        now = start + 9000
        await page.clock.fast_forward(11_000)
        await expect(ready).to_have_text("未確認")
        await expect(_summary_value(status, "着手できる通常のAWI")).to_have_text("未確認")
        await expect(status.locator("#process-loop-windows td").nth(0)).to_have_text("未確認")
        # pyfltr: allow-comment 確かめられない要因は列挙せず、該当が無いと言い切らない。
        await expect(actions).to_have_text("未確認")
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
        await expect(_summary_value(status, "稼働中のレーン")).to_have_text("4本")
        await expect(_detail_value(status, "通常のレーンのWI")).to_have_text("10件・4件・1件")
        await expect(_detail_value(status, "統合レーン")).to_have_text("1本")
        for width in (320, 1280):
            await page.set_viewport_size({"width": width, "height": 640})
            outside = await _within_status_without_scrolling(status, "要打ち手", "稼働中のレーン")
            assert not outside, f"{width}pxで{outside}が状態欄の表示範囲の外にある"
            # pyfltr: allow-comment 介入・内訳はタッチで押すため、狭い画面でも押せる高さを保つ。
            for toggle in ("#process-loop-intervene", "#process-loop-status-details"):
                box = await status.locator(f"{toggle} > summary").bounding_box()
                assert box and box["height"] >= 24, f"{width}pxで{toggle}の高さが{box}"
                # pyfltr: allow-comment 広げた範囲の上端と下端の付近を押しても、他の要素に隠れずその操作に当たる。
                for y in (box["y"] + 1, box["y"] + box["height"] - 1):
                    hit = await page.evaluate(
                        "([x, y, selector]) => document.elementFromPoint(x, y)?.closest(selector) !== null",
                        [box["x"] + box["width"] / 2, y, f"{toggle} > summary"],
                    )
                    assert hit, f"{width}pxで{toggle}の高さ{y}を押しても当たらない"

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
        await status.get_by_text("診断", exact=True).click()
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
        await expect(_detail_value(status, "通常のレーンのWI")).to_have_text("未確認")


@pytest.mark.asyncio(loop_scope="session")
async def test_overview_shows_the_latest_report_and_keeps_history_separate(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _Launches(_repos(tmp_path)[0]).install(monkeypatch)
    history = tmp_path / "state" / "agent-toolkit" / "process-loop" / "supervisor" / "report-history.json"
    first = {
        "at": 1796562000,
        "session": _SESSIONS[0],
        "text": "## 公開時期は未定\n\nWindowsでの検証が終わり次第、公開を判断します。",
    }
    second = {
        "at": 1796563800,
        "session": _SESSIONS[1],
        "text": "## dotfilesの設定画面を統合しました\n\n- 次の公開は17時の見込みです。\n- [変更点](https://example.org/)",
    }
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        report = page.locator("#process-loop-report")
        notice = page.locator("#process-loop-report-state")
        select = page.locator("#process-loop-history")
        await expect(page.locator("#process-loop-transcript")).to_be_hidden()
        await expect(notice).to_contain_text("まだ報告はありません")
        history.write_text(json.dumps([first]), encoding="utf-8")
        await page.clock.fast_forward(11_000)
        await expect(report.locator("h2")).to_have_text("公開時期は未定")
        history.write_text(json.dumps([second, first]), encoding="utf-8")
        await page.clock.fast_forward(11_000)
        await expect(report.locator("li")).to_have_count(2)
        await expect(report.locator("a")).to_have_attribute("href", "https://example.org/")
        await expect(report).not_to_contain_text("公開時期は未定")
        for width in (1280, 320):
            await page.set_viewport_size({"width": width, "height": 800})
            await expect(report.locator("h2")).to_be_in_viewport()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                await page.screenshot(path=pathlib.Path(directory) / f"process-loop-overview-{width}.png")
            await page.locator("#process-loop-status-details > summary").press("Enter")
            table = page.locator("#process-loop-windows")
            await expect(table).to_be_visible()
            assert await table.evaluate("node => node.getBoundingClientRect().right <= innerWidth")
            await page.locator("#process-loop-status-values summary").last.press("Tab")
            await expect(select).to_be_focused()
            await expect(table).to_be_hidden()
            await select.press("Shift+Tab")
            await expect(page.locator("#process-loop-status-details > summary")).to_be_focused()
            await page.keyboard.press("Shift+Tab")
            intervention = page.locator("#process-loop-intervene > summary")
            await expect(intervention).to_be_focused()
            await intervention.press("Enter")
            await expect(page.locator("#process-loop-intervene-form")).to_be_visible()
            await intervention.press("Shift+Tab")
            await expect(page.locator("#process-loop-log-button")).to_be_focused()
            await expect(page.locator("#process-loop-intervene-form")).to_be_hidden()
        await select.press("ArrowDown")
        await expect(report).to_contain_text("Windowsでの検証")
        history.write_text("{", encoding="utf-8")
        await page.clock.fast_forward(11_000)
        await expect(notice).to_contain_text("前回取得")
        await expect(report).to_contain_text("Windowsでの検証")
        await page.locator("#process-loop-log-button").press("Enter")
        await expect(page.locator("#process-loop-transcript > .event").last).to_be_in_viewport()
        await page.locator("#process-loop-overview-button").press("Enter")
        await expect(report).to_contain_text("Windowsでの検証")
