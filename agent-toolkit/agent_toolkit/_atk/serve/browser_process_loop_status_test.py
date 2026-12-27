import asyncio
import datetime
import json
import os
import pathlib
import re
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk.loop import orchestrator_status, repository_counts, scheduled_release
from agent_toolkit._atk.serve import process_loop_status, retained
from agent_toolkit._atk.serve.browser_process_loop_test import _SESSIONS, _app, _summary_value, _write_orchestrators
from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_browser_layout_support import measure, measure_all, measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_app,
    _browser_fixture,
    _fetch_json,
    _hold_route,
    _serve,
)

pytestmark = [pytest.mark.browser]


@pytest.mark.asyncio(loop_scope="session")
async def test_status_updates_at_boundary_without_new_utterances(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    start = 1_796_562_000
    now = start
    display: str | None = "動作中"
    monkeypatch.setattr(process_loop_status, "clock", lambda: now)
    monkeypatch.setattr(orchestrator_status, "orchestrator_display", lambda *_args: display)
    expect = playwright.async_api.expect
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))

    async def refresh_boundary() -> None:
        store.request("loop-status")
        while (store.get("loop-status").value or {}).get("at") != now:
            await asyncio.sleep(0.01)

    async with _serve(app, browser) as (_context, page, port):
        await page.clock.install(time=datetime.datetime.fromtimestamp(start, datetime.UTC))
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        status = page.locator("#process-loop-status")
        orchestrator = _summary_value(status, "オーケストレーター")
        stamp = page.locator("#process-loop-status-at")
        await expect(orchestrator).to_have_text("動作中")
        hidden = page.locator("#process-loop-status-summary > .visually-hidden")
        await expect(hidden).to_have_text(["スーパーバイザー稼働中", "オーケストレーター動作中"])
        await expect(stamp).to_be_hidden()
        await page.clock.fast_forward(1_801_000)
        await expect(stamp).to_contain_text("前回集計")
        now += 1800
        display = "停止"
        await refresh_boundary()
        await page.clock.fast_forward(11_000)
        await expect(orchestrator).to_have_text("停止")
        await expect(hidden).to_have_text(["スーパーバイザー稼働中"])
        await expect(orchestrator).to_be_in_viewport(ratio=1)
        for updated, expected in (
            ("待機中", "待機中"),
            (None, "待機中"),
            ("起動待ち 12:30", "起動待ち 12:30"),
            ("解除待ち 2026-12-21 21:00", "解除待ち 2026-12-21 21:00"),
            ("解除待ち", "解除待ち"),
        ):
            display = updated
            now += 1800
            await refresh_boundary()
            await page.clock.fast_forward(11_000)
            await expect(orchestrator).to_have_text(expected)
        await expect(stamp).to_be_hidden()


def _iso(day: int, hour: int) -> str:
    return scheduled_release._iso(datetime.datetime(2026, 12, day, hour).timestamp())


@pytest.mark.cpu_limit(1.0, reason="3幅の概要を描画し、履歴と停止のタブをキーボードで切り替える")
@pytest.mark.asyncio(loop_scope="session")
async def test_overview_shows_the_latest_report_and_keeps_history_separate(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    history = tmp_path / "state" / "agent-toolkit" / "process-loop" / "supervisor" / "report-history.json"
    history.parent.mkdir(parents=True, exist_ok=True)
    history.with_name("scheduled-releases.json").write_text(
        json.dumps({"cut": {"slot": _iso(1, 3), "cutoff": _iso(1, 2), "status": "未処理（公開担当の終了待ち）"}}),
        encoding="utf-8",
    )
    filename = "20261212-192036-001.md"
    wi_entry_files.entry_path(tmp_path, filename).write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n# 報告から読むWI\n", encoding="utf-8"
    )
    first = {
        "at": 1796562000,
        "session": _SESSIONS[0],
        "text": "## 公開時期は未定\n\nWindowsでの検証が終わり次第、公開を判断します。\n\n20261212-192036-001.md 報告から読むWI",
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
        previous = page.locator("#report-previous")
        newer = page.locator("#report-next")
        latest = page.locator("#report-latest")
        await expect(page.locator("#process-loop-transcript")).to_be_hidden()
        await expect(notice).to_contain_text("まだ報告はありません")
        summary = page.locator("#scheduled-releases summary")
        await summary.press("Enter")
        await expect(page.locator("#scheduled-releases p")).to_contain_text(
            "2026-12-01 03:00便（締切 2026-12-01 02:00）: 未処理"
        )
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "release.png")
        await page.locator("#scheduled-releases p").select_text()
        chosen = await page.evaluate("getSelection().toString()")
        async with page.expect_response("**/api/process-loop/reports*"):
            await page.clock.fast_forward(11_000)
        await page.evaluate("new Promise(requestAnimationFrame)")
        assert chosen and await page.evaluate("getSelection().toString()") == chosen
        await expect(summary).to_be_focused()
        history.with_name("scheduled-releases.json").write_text(
            json.dumps({"cut": {"slot": _iso(1, 3), "cutoff": _iso(1, 2), "status": "公開済み"}}), encoding="utf-8"
        )
        await page.clock.fast_forward(11_000)
        await expect(page.locator("#scheduled-releases p")).to_contain_text("公開済み")
        await expect(summary).to_be_focused()
        await page.keyboard.press("Enter")
        await expect(page.locator("#scheduled-releases p")).to_be_hidden()
        overview = page.get_by_role("tab", name="概要")
        directives = page.get_by_role("tab", name="指示")
        log = page.get_by_role("tab", name="ログ")
        await expect(overview).to_have_attribute("aria-selected", "true")
        for theme in ("light", "dark"):
            await page.emulate_media(color_scheme=theme)
            selected = await measure(overview, "el => getComputedStyle(el).color")
            assert selected != await measure(log, "el => getComputedStyle(el).color")
            assert await measure(overview, "el => getComputedStyle(el).borderBottomColor") == selected
            if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                await page.screenshot(path=pathlib.Path(directory) / f"tabs-{theme}.png")
        await overview.press("ArrowRight")
        repositories = page.get_by_role("tab", name="リポジトリ")
        await expect(repositories).to_be_focused()
        await expect(page.locator("#process-loop-repositories-state")).to_contain_text("リポジトリはありません")
        await repositories.press("ArrowRight")
        await expect(directives).to_be_focused()
        await expect(directives).to_have_attribute("aria-selected", "true")
        await directives.press("ArrowRight")
        await expect(log).to_be_focused()
        await expect(log).to_have_attribute("aria-selected", "true")
        await log.press("ArrowLeft")
        await expect(directives).to_be_focused()
        await directives.press("ArrowLeft")
        await repositories.press("ArrowLeft")
        await expect(overview).to_be_focused()
        history.write_text(json.dumps([first]), encoding="utf-8")
        await page.clock.fast_forward(11_000)
        await expect(report.locator("h2")).to_have_text("公開時期は未定")
        history.write_text(json.dumps([second, first]), encoding="utf-8")
        await page.clock.fast_forward(11_000)
        await expect(report.locator("li")).to_have_count(2)
        await expect(report.locator("a")).to_have_attribute("href", "https://example.org/")
        await expect(report.locator("a")).to_have_attribute("target", "_blank")
        await expect(report.locator("a")).to_have_attribute("rel", "noopener noreferrer")
        await expect(report).not_to_contain_text("公開時期は未定")
        second["text"] = "## 次のリリース\n17時の見込み"
        second["next_release"] = {"dotfiles": [{"filename": filename, "title": "画面の改善"}]}
        history.write_text(json.dumps([second, first]), encoding="utf-8")
        await page.clock.fast_forward(11_000)
        await expect(report.locator("h2")).to_have_text("次のリリース")
        await expect(report).to_contain_text("17時の見込み")
        await expect(report.get_by_role("link", name=filename)).to_be_visible()
        await expect(report).to_contain_text("画面の改善")
        other = "20261212-192036-002.md"
        second["text"] = f"## 次のリリース\n- {filename} 画面の改善\n## 進行中の変更\n{other}の続き"
        second["next_release"]["dotfiles"].append({"filename": other, "title": "`atk serve`の修正"})
        history.write_text(json.dumps([second, first]), encoding="utf-8")
        await page.clock.fast_forward(11_000)
        await expect(report.get_by_role("link", name=other)).to_have_count(2)
        await expect(report.get_by_role("link", name=filename)).to_have_count(1)
        await expect(report.locator("h3 + ul > li")).to_have_text(f"{other} atk serveの修正")
        await expect(report.locator("h3 + ul code")).to_have_text("atk serve")
        for width in (1280, 360, 320):
            await page.set_viewport_size({"width": width, "height": 800})
            await expect(report.locator("h2").first).to_be_in_viewport()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                await page.screenshot(path=pathlib.Path(directory) / f"process-loop-overview-{width}.png")
            boxes = [await measured_box(button) for button in (previous, newer, latest)]
            assert len({box and box["y"] for box in boxes}) == 1, f"{width}pxで点検報告の操作が分かれる: {boxes}"
            row = await measured_box(page.locator("#process-loop-history"))
            assert row and boxes[-1]
            assert abs(boxes[-1]["x"] + boxes[-1]["width"] - row["x"] - row["width"]) < 1, "操作が行末にない"
            status = page.locator("#process-loop-status")
            summary = status.locator("#process-loop-status-summary")
            await expect(summary.locator("dt")).to_have_text(["スーパーバイザー", "オーケストレーター"])
            await expect(page.get_by_role("tab", name="停止", exact=True)).to_be_visible()
            excluded = "稼働中のレーン|採用（通常AWI・30分）|要打ち手|回答待ちのUWI|期間別実績|マージ用AWI|診断"
            assert not re.search(excluded, await status.text_content() or "")
            await previous.press("Shift+Tab")
            await expect(overview).to_be_focused()
            await overview.press("ArrowLeft")
            await expect(page.locator("#process-loop-intervene-button")).to_be_focused()
            await expect(page.locator("#process-loop-intervene")).to_be_visible()
            await page.keyboard.press("ArrowRight")
            await expect(overview).to_be_focused()
            await expect(page.locator("#process-loop-intervene")).to_be_hidden()
        await expect(newer).to_be_disabled()
        await expect(latest).to_be_disabled()
        await previous.press("Enter")
        await expect(previous).to_be_disabled()
        await report.get_by_role("link", name=filename).click()
        await expect(page.locator(".wi-reference-dialog")).to_contain_text("報告から読むWI")
        await page.keyboard.press("Escape")
        third = {**second, "at": 1796565600, "text": "新着報告"}
        history.write_text(json.dumps([third, second, first]), encoding="utf-8")
        await report.get_by_text("Windowsでの検証").select_text()
        chosen = await page.evaluate("getSelection().toString()")
        # 新着は選択中の報告の表示を変えない。同じ応答で届く便の状態を後から変え、その表示を新着が届いた合図にする。
        # pyfltr: allow-comment(判断の理由)
        async with page.expect_response("**/api/process-loop/reports*"):
            await page.clock.fast_forward(11_000)
        history.with_name("scheduled-releases.json").write_text(
            json.dumps({"cut": {"slot": _iso(1, 3), "cutoff": _iso(1, 2), "status": "公開を確認済み"}}), encoding="utf-8"
        )
        await page.clock.fast_forward(11_000)
        await expect(page.locator("#scheduled-releases p")).to_contain_text("公開を確認済み")
        await expect(newer).to_be_enabled()
        await expect(page.locator("#scheduled-releases p")).to_have_count(1)
        await page.evaluate("new Promise(requestAnimationFrame)")
        assert "Windowsでの検証" in chosen and await page.evaluate("getSelection().toString()") == chosen
        await expect(report).to_contain_text("Windowsでの検証")
        await newer.click()
        await expect(report).to_contain_text("dotfiles")
        await latest.click()
        await expect(report).to_contain_text("新着報告")
        await previous.click()
        await previous.click()
        await expect(report).to_contain_text("Windowsでの検証")
        history.write_text("{", encoding="utf-8")
        await page.clock.fast_forward(11_000)
        await expect(notice).to_contain_text("前回取得")
        await expect(report).to_contain_text("Windowsでの検証")
        await page.locator("#process-loop-log-button").press("Enter")
        await expect(page.locator("#process-loop-transcript > .event").last).to_be_in_viewport()
        await page.locator("#process-loop-overview-button").press("Enter")
        await expect(report).to_contain_text("Windowsでの検証")


@pytest.mark.asyncio(loop_scope="session")
async def test_publisher_guidance_is_left_to_the_cli(
    browser: playwright.async_api.Browser,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_toolkit._atk import config_settings, publisher, publisher_gate  # noqa: PLC0415
    from agent_toolkit._atk.loop import publisher_status, snapshot  # noqa: PLC0415

    _write_orchestrators(tmp_path, monkeypatch, running=True)
    repo = "github.com/example/project"
    owner = publisher.Publisher("peer", "dev", "Linux")
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: {repo: {}})
    monkeypatch.setattr(publisher, "get_publisher", lambda _repo: owner)
    monkeypatch.setattr(publisher_gate, "publisher_state", lambda _owner: "stopped")
    wi_entry_files.entry_path(tmp_path, "20261201-120000-001.md").write_text(
        f"---\ntype: awi\nstate: inbox\ntarget_repo: {repo}\nmerge_branch: example\n---\n\n# Changes\n", encoding="utf-8"
    )
    (guidance,) = publisher_status.notices(lambda: snapshot.scan_entries(tmp_path))
    assert f"publisher {owner} 停止" in guidance and "取り込み待ち 1件" in guidance
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        for width in (1280, 390, 320):
            async with _at_viewport(page, width, 900):
                await page.goto(f"http://127.0.0.1:{port}/process-loop")
                await playwright.async_api.expect(page.locator("#process-loop-status")).to_contain_text("稼働中")
                overview = page.locator("#process-loop-overview")
                await playwright.async_api.expect(overview).to_contain_text("まだ報告はありません。")
                assert "publisher" not in await page.locator("#process-loop-app").inner_text()
                _, status = await _fetch_json(page, "/api/process-loop/status")
                assert "publisher_notices" not in status


@pytest.mark.cpu_limit(1.5, reason="概要・ログ・指示の空の表示を実ブラウザーで描き、寸法と色を比べる")
@pytest.mark.asyncio(loop_scope="session")
async def test_empty_tabs_look_the_same(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    (tmp_path / "state" / "agent-toolkit" / "process-loop" / "supervisor" / "state.json").unlink()
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        for width in [390, 1280]:
            async with _at_viewport(page, width, 900):
                await page.goto(f"http://127.0.0.1:{port}/process-loop")
                measured = {}
                for tab, text in (
                    ("overview", "まだ報告はありません。"),
                    ("log", "オーケストレーターの発話はまだありません。"),
                    ("directives", "続けて守る指示はありません。"),
                ):
                    await page.locator(f"#process-loop-{tab}-button").click()
                    empty = page.get_by_text(text, exact=True)
                    await playwright.async_api.expect(empty).to_be_visible()
                    measured[tab] = await measure(
                        empty,
                        """element => {
                          const style = getComputedStyle(element);
                          const box = element.getBoundingClientRect();
                          const panel = element.closest('.ui-panel').getBoundingClientRect();
                          return {
                            text: [style.color, style.fontSize, style.lineHeight, box.left],
                            place: [box.top - panel.top, panel.top, panel.height - box.height],
                          };
                        }""",
                    )
                assert measured["overview"] == measured["log"], measured
                # 指示の空の文は面の見出しの下に置くため、上端と面の高さはそろわない。 pyfltr: allow-comment(判断の理由)
                assert measured["overview"]["text"] == measured["directives"]["text"], measured


def _lanes(used: int, stopped: int, limit: int) -> dict[str, object]:
    states = {"担当が動作中": used - stopped, "担当停止": stopped, "回収待ち": 0}
    return {"used": used, "limit": limit, "states": states, "text": ""}


def _repository(
    name: str, counts: tuple[int, int, int], used: int = 0, stopped: int = 0, surplus: dict[str, object] | None = None
) -> dict[str, object]:
    return {
        "name": f"github.com/example/{name}",
        "summary": "",
        "repo": f"github.com/example/{name}",
        "branch": None,
        "short_name": None,
        "counts": dict(zip(("unstarted", "waiting", "processing"), counts, strict=True)),
        "lanes": {**_lanes(used, stopped, 5), **({} if surplus is None else {"surplus": surplus})},
    }


@pytest.mark.parametrize("width", (1280, 700, 320))
@pytest.mark.asyncio(loop_scope="session")
async def test_repositories_tab_shows_the_counts_of_each_repository(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    rows: list[dict[str, object]] | None = [
        _repository("alpha", (3, 1, 47), used=3, stopped=1, surplus=_lanes(2, 1, 2)),
        _repository("warehouse-inventory-synchronizer", (128, 0, 1024), surplus=_lanes(1, 0, 1)),
        *(_repository(f"repo-{number}", (0, 0, 0)) for number in range(18)),
    ]
    monkeypatch.setattr(repository_counts, "read", lambda *_args: rows)
    expect = playwright.async_api.expect
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))
    async with _serve(app, browser) as (_context, page, port):
        await page.set_viewport_size({"width": width, "height": 640})
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await expect(_summary_value(page.locator("#process-loop-status"), "オーケストレーター")).not_to_have_text("取得中…")
        await expect(page.locator("#process-loop-repositories-body > tr")).to_have_count(20)
        await page.get_by_role("tab", name="リポジトリ").press("Enter")
        table = page.get_by_role("table", name="リポジトリごとのWIの件数とレーン数")
        await expect(table.get_by_role("row")).to_have_count(21)
        first = table.get_by_role("row", name="alpha")
        await expect(first.get_by_role("cell")).to_have_text(
            ["3", "1", "47", "3 / 5動作中 2担当停止 1余り枠 2 / 2動作中 1担当停止 1"]
        )
        await expect(table.get_by_role("row", name="warehouse").get_by_role("cell").last).to_have_text(
            "0 / 5余り枠 1 / 1動作中 1"
        )
        await expect(table.get_by_text("余り枠")).to_have_count(2)
        tops = await measure_all(first.locator(".process-loop-lane-states"), "els => els.map(el => el.getBoundingClientRect())")
        assert tops[1]["top"] >= tops[0]["bottom"]
        assert await measure(page.locator(".process-loop-body"), "el => el.scrollWidth <= el.clientWidth")
        name = await measured_box(first.get_by_role("rowheader"))
        count = await measured_box(first.get_by_role("cell").first)
        assert name is not None and count is not None and abs(name["y"] - count["y"]) < 1
        header = table.get_by_role("columnheader", name="未着手")
        await table.get_by_role("row").last.scroll_into_view_if_needed()
        await expect(header).not_to_be_in_viewport()
        await expect(page.get_by_role("tab", name="リポジトリ")).to_be_in_viewport(ratio=1)
        await table.get_by_role("row", name="repo-17").get_by_role("rowheader").select_text()
        selected = await page.evaluate("getSelection().toString()")
        assert "repo-17" in selected
        rows = [_repository("alpha", (5, 1, 47)), *rows[1:]]
        store.request("loop-repositories")
        await expect(first.get_by_role("cell").first).to_have_text("5")
        assert await page.evaluate("getSelection().toString()") == selected
        rows = None
        store.request("loop-repositories")
        await expect(page.locator("#process-loop-repositories-state")).to_contain_text("前回取得した内容です")
        await expect(first).to_be_attached()
        state = page.locator("#process-loop-repositories-state")
        for restored, message in (
            ([_repository("alpha", (4, 0, 0))], ""),
            ([], "process-loopの対象のリポジトリはありません。"),
        ):
            rows = restored
            store.request("loop-repositories")
            await expect(state).to_have_text(message)
            rows = None
            store.request("loop-repositories")
            await expect(state).to_contain_text("前回取得した内容です")
            rows = restored
            store.request("loop-repositories")
            await expect(state).to_have_text(message)
            await expect(state).to_be_visible(visible=bool(message))
            await expect(page.locator("#process-loop-repositories-body > tr")).to_have_count(len(restored))


@pytest.mark.asyncio(loop_scope="session")
async def test_every_tab_fits_the_width_of_the_body(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    word = "w" * 300
    text = f"- {word}\n\n`{word}`\n\n```text\n{word}\n```\n\n| a | b |\n| - | - |\n| {word} | {word} |"
    for path in (tmp_path / "claude" / "projects" / "-orchestrator").glob("*.jsonl"):
        message = {"content": [{"type": "text", "text": text}]}
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps({"type": "assistant", "timestamp": "2026-12-06T00:00:03Z", "message": message}) + "\n")
    surplus = _lanes(12, 2, 12)
    rows: list[dict[str, object]] = []
    monkeypatch.setattr(repository_counts, "read", lambda *_args: rows)
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))
    expect = playwright.async_api.expect
    async with _serve(app, browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.get_by_role("tab", name="リポジトリ").click()
        body = page.locator(".process-loop-body")
        fits = "el => [el.scrollWidth - el.clientWidth, document.documentElement.scrollWidth - innerWidth]"
        listed = page.locator("#process-loop-repositories-body")
        rows = [
            _repository(name, (128, 10, 1024), used=12, stopped=2, surplus=extra)
            for name, extra in (("alpha", None), ("beta", surplus), ("w" * 31, None), ("x" * 31, surplus))
        ]
        store.request("loop-repositories")
        for row in ("alpha", "beta", "w" * 31, "x" * 31):
            await expect(listed).to_contain_text(row)
        for width in (320, 640, 673, 700, 768, 850, 900, 1280):
            await page.set_viewport_size({"width": width, "height": 800})
            over, document = await measure(body, fits)
            assert over <= 0 and document <= 0, width
        spoken = page.locator("#process-loop-transcript .event-markdown").last
        for tab in ("概要", "指示", "ログ", "停止"):
            await page.get_by_role("tab", name=tab, exact=True).click()
            if tab == "ログ":
                await expect(spoken).to_contain_text(word)
            for width in (320, 640, 673, 700, 768, 850, 900, 1280):
                await page.set_viewport_size({"width": width, "height": 800})
                over, document = await measure(body, fits)
                assert over <= 0 and document <= 0, (width, tab)
                if tab == "ログ":
                    cut = await measure(
                        spoken,
                        "el => [el, ...el.querySelectorAll('*')].filter(e => e.scrollWidth > e.clientWidth + 1"
                        " && getComputedStyle(e).display !== 'inline' && getComputedStyle(e).overflowX !== 'auto')"
                        ".map(e => e.tagName)",
                    )
                    assert not cut, (width, cut)


@pytest.mark.asyncio(loop_scope="session")
async def test_status_is_limited_to_the_running_states_and_leaves_room_for_the_body(
    browser: playwright.async_api.Browser,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    summary = "未割当2件、レーンに割り当て済み3件。レーン 使用中2/上限3（担当が動作中1・担当停止1）"
    rows = [{"name": f"github.com/example/project-{i}", "summary": summary} for i in range(8)]
    monkeypatch.setattr(repository_counts, "read", lambda *_args: rows)
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        for width, height in ((1280, 800), (320, 640), (320, 200)):
            async with _at_viewport(page, width, height):
                await page.goto(f"http://127.0.0.1:{port}/process-loop")
                status = page.locator("#process-loop-status")
                expect = playwright.async_api.expect
                await expect(_summary_value(status, "オーケストレーター")).not_to_have_text("取得中…")
                summary_list = status.locator("#process-loop-status-summary")
                await expect(summary_list.locator("dt")).to_have_text(["スーパーバイザー", "オーケストレーター"])
                assert await measure(summary_list, "el => el.scrollHeight <= el.clientHeight")
                if height > 200:
                    box = await measured_box(status)
                    assert box is not None and box["height"] <= 160
                body = page.locator(".process-loop-body")
                await body.scroll_into_view_if_needed()
                await expect(body).to_be_in_viewport()
                assert await measure(body, "el => el.clientHeight >= parseFloat(getComputedStyle(el).lineHeight)")
                await page.locator("#process-loop-intervene-button").click()
                submit = page.locator("#process-loop-drain-button")
                await expect(submit).to_be_enabled()
                await submit.focus()
                await submit.scroll_into_view_if_needed()
                await expect(submit).to_be_in_viewport(ratio=0.99)
                overflow = await page.evaluate(
                    "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
                )
                assert overflow <= 0
