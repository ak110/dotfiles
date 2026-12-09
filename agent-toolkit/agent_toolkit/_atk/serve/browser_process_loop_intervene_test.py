"""process-loop画面の介入の起動と、狭い画面で「最新の状況」の欄を低く保つことを実ブラウザーで確かめる。  pyfltr: allow-comment

実際の`atk run-skill`は起動せず、serveの中のプロセスの起動を置き換える。
"""

import os
import pathlib
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import process_loop_status
from agent_toolkit._atk.serve.browser_process_loop_test import _app, _write_orchestrators
from agent_toolkit._atk.serve.process_loop_intervene_test import _Launches, _repos
from agent_toolkit._testing.serve_browser_records_support import _record_lanes
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _serve,
)

pytestmark = [pytest.mark.browser]

# pyfltr: allow-comment 変更前の390px幅では、この状況で欄の高さが約216pxあり、発話の欄の上端が画面の3分の1近くまで下がっていた。
_NARROW_STATUS_MAX_PX = 140


def _steady_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """要打ち手が1件だけの、要因を全て確認できた状況にそろえる。  pyfltr: allow-comment"""
    _record_lanes({"lane-1": frozenset({"20261207-010000-000.md", "20261207-010000-001.md"}), "lane-2": frozenset()})
    monkeypatch.setattr(process_loop_status, "clock", lambda: 1_796_562_000)
    monkeypatch.setattr(process_loop_status, "_history", lambda *_args, **_kwargs: ({}, {}))
    monkeypatch.setattr(process_loop_status, "_queue", lambda _ops: [])
    monkeypatch.setattr(process_loop_status, "_merge_names", lambda _ops: frozenset())
    monkeypatch.setattr(process_loop_status, "_usage", lambda _now: {"Claude": False, "Codex": False})
    monkeypatch.setattr(process_loop_status, "_alternatives", lambda _usage, _now: {})
    monkeypatch.setattr(process_loop_status.status_resources, "queue_pressure", lambda _now: (2, 0, 0))
    monkeypatch.setattr(process_loop_status.status_resources, "load_pressure", lambda: (0.0, 2))


async def _layout(page: playwright.async_api.Page) -> dict[str, typing.Any]:
    return await page.evaluate(
        """() => {
          const status = document.getElementById("process-loop-status").getBoundingClientRect();
          const app = document.getElementById("process-loop-app").getBoundingClientRect();
          const heading = document.getElementById("process-loop-status-heading").getBoundingClientRect();
          const toggles = [...document.querySelectorAll("#process-loop-status details > summary")]
            .map(summary => summary.getBoundingClientRect());
          return {status: status.height, appTop: app.top, inner: innerHeight, headingTop: heading.top,
                  toggleTops: toggles.map(box => box.top), toggleBottoms: toggles.map(box => box.bottom),
                  headingBottom: heading.bottom};
        }"""
    )


@pytest.mark.cpu_limit(1.0, reason="発話の記録を実ブラウザーで2幅に描き、介入の欄を開いて起動する")
@pytest.mark.asyncio(loop_scope="session")
async def test_narrow_status_is_short_and_intervene_launches_on_the_supervisor_host(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    repos, first, second = _repos(tmp_path)
    launches = _Launches(repos)
    launches.install(monkeypatch)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await expect(page.locator("#process-loop-status-summary")).to_contain_text("稼働中のレーン")
        newest = page.locator("#process-loop-transcript > .event").filter(has_text=texts[-1])
        await expect(newest).to_be_in_viewport()
        narrow = await _layout(page)
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-status-390x844.png")
        assert narrow["status"] <= _NARROW_STATUS_MAX_PX, narrow
        # pyfltr: allow-comment 最初の表示で発話の本文が画面の上側から見え、開閉の操作は見出しの行に収まる。
        assert narrow["appTop"] < narrow["inner"] / 4, narrow
        assert all(top < narrow["headingBottom"] for top in narrow["toggleTops"]), narrow

        intervene = page.locator("#process-loop-intervene")
        breakdown = page.locator("#process-loop-status-details")
        await breakdown.locator("summary").click()
        await intervene.locator("summary").click()
        await expect(breakdown).not_to_have_attribute("open", "")
        repository = page.locator("#process-loop-intervene-repo")
        await expect(repository.locator("option")).to_have_text(["アルファ", "example.test/team/zeta"])
        await expect(repository).to_have_value(str(second))
        await expect(page.locator("#process-loop-intervene-reason")).to_be_hidden()
        await expect(page.locator("#process-loop-intervene-host")).to_contain_text("serveのホスト")
        assert (await _layout(page))["status"] == narrow["status"], "介入を開くと状況欄の高さが変わった"
        await page.locator("#process-loop-intervene-text").fill("レーン2を止めて")
        await repository.select_option(str(first))
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-intervene-390x844.png")
        await page.locator("#process-loop-intervene-submit").click()
        result = page.locator("#process-loop-intervene-result")
        await expect(result).to_contain_text("起動を受け付けました（PID 4321）")
        await expect(page.locator("#process-loop-intervene-text")).to_have_value("")
        assert [started["command"][-6:] for started in launches.started] == [
            ["run-skill", "--target-repo", str(first), "--args", "レーン2を止めて", "agent-toolkit:intervene"]
        ]

        # pyfltr: allow-comment 1280px幅でも、開いた介入の欄は状況欄の高さを変えずに発話の上へ重なる。
        await page.set_viewport_size({"width": 1280, "height": 800})
        await expect(intervene).to_have_attribute("open", "")
        wide = await _layout(page)
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-status-1280x800.png")
        assert wide["status"] <= 0.25 * wide["inner"], wide
        assert all(top < wide["headingBottom"] for top in wide["toggleTops"]), wide


@pytest.mark.parametrize(
    ("running", "registered", "reason"),
    [
        (False, True, "スーパーバイザーが動いていないため起動できません"),
        (True, False, "process-loopが有効で作業ツリーのパスを持つ登録がありません"),
    ],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_intervene_is_disabled_with_the_reason(
    browser: playwright.async_api.Browser,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    running: bool,
    registered: bool,
    reason: str,
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=running)
    _steady_status(monkeypatch)
    repos, _first, _second = _repos(tmp_path)
    launches = _Launches(repos if registered else {})
    launches.install(monkeypatch)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-intervene > summary").click()
        await expect(page.locator("#process-loop-intervene-reason")).to_contain_text(reason)
        await expect(page.locator("#process-loop-intervene-submit")).to_be_disabled()
        await expect(page.locator("#process-loop-intervene-repo")).to_be_disabled()
    assert launches.started == []
