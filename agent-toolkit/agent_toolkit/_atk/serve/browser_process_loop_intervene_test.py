"""process-loop画面の介入の起動と、狭い画面で状況欄を低く保つことを実ブラウザーで確かめる。  pyfltr: allow-comment

実際の`atk run-skill`は起動せず、serveの中のプロセスの起動を置き換える。
"""

import json
import os
import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import process_loop_intervene, process_loop_status
from agent_toolkit._atk.serve.browser_process_loop_test import (
    _app,
    _assert_status_is_compact,
    _status_layout,
    _write_orchestrators,
)
from agent_toolkit._atk.serve.process_loop_intervene_test import _Launches, _repos
from agent_toolkit._testing.message_box_support import FakeBox
from agent_toolkit._testing.serve_browser_records_support import _record_lanes
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _serve,
    guard_process_launch,
)

pytestmark = [pytest.mark.browser]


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
        narrow = await _status_layout(page)
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-status-390x844.png")
        # pyfltr: allow-comment 変更前の390px幅では、この状況で欄の高さが約216pxあり、
        # pyfltr: allow-comment 発話の欄の上端が画面の3分の1近くまで下がっていた。
        # pyfltr: allow-comment 見出しの行を置かず、開閉の操作を要点の1行目の右端へ収め、要点を詰めて折り返し、
        # pyfltr: allow-comment 発話の本文を欄の直下から始める。
        _assert_status_is_compact(narrow)

        intervene = page.locator("#process-loop-intervene")
        breakdown = page.locator("#process-loop-status-details")
        await breakdown.locator("summary").click()
        await intervene.locator("summary").click()
        await expect(breakdown).not_to_have_attribute("open", "")
        repository = page.locator("#process-loop-intervene-repo")
        await expect(repository.locator("option")).to_have_text(["アルファ", "zeta"])
        await expect(repository).to_have_value(str(second))
        await expect(page.locator("#process-loop-intervene-reason")).to_be_hidden()
        assert (await _status_layout(page))["status"]["height"] == narrow["status"]["height"], (
            "介入を開くと状況欄の高さが変わった"
        )
        await page.locator("#process-loop-intervene-text").fill("レーン2を止めて")
        await repository.select_option(str(first))
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-intervene-390x844.png")
        await page.locator("#process-loop-intervene-submit").click()
        result = page.locator("#process-loop-intervene-result")
        await expect(result).to_have_text("起動を受け付けました。")
        await expect(page.locator("#process-loop-intervene-text")).to_have_value("")
        assert [started["command"][-6:] for started in launches.started] == [
            ["run-skill", "--target-repo", str(first), "--args", "レーン2を止めて", "agent-toolkit:intervene"]
        ]

        # pyfltr: allow-comment 1280px幅でも、開いた介入の欄は状況欄の高さを変えずに発話の上へ重なる。
        await page.set_viewport_size({"width": 1280, "height": 800})
        await expect(intervene).to_have_attribute("open", "")
        wide = await _status_layout(page)
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-status-1280x800.png")
        _assert_status_is_compact(wide)
        assert wide["status"]["height"] <= 0.25 * 800, wide
        # pyfltr: allow-comment 狭い画面では要点の文字を広い画面より小さくして欄を低くする。
        assert narrow["summarySize"] < wide["summarySize"], (narrow, wide)


@pytest.mark.asyncio(loop_scope="session")
async def test_launch_from_the_screen_goes_to_the_launch_guard_without_a_real_process(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """画面の「起動」は、browser試験と手動確認のfixtureでは代わりが受け付け、実プロセスを起動しない。  pyfltr: allow-comment"""
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    repos, first, _second = _repos(tmp_path)
    monkeypatch.setattr(process_loop_intervene, "run_with_timeout", _Launches(repos).run)
    # pyfltr: allow-comment 共有のfixtureが起動の層を差し替えていることを確かめ、記録の場所を知るため掛け直す。
    shared = process_loop_intervene.windows_job.start_independent_process
    assert shared.__qualname__.startswith("guard_process_launch."), shared
    log = guard_process_launch(tmp_path / "launch-guard", monkeypatch)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-intervene summary").click()
        await page.locator("#process-loop-intervene-repo").select_option(str(first))
        await page.locator("#process-loop-intervene-text").fill("レーン1を止めて")
        await page.locator("#process-loop-intervene-submit").click()
        await expect(page.locator("#process-loop-intervene-result")).to_contain_text("起動を受け付けました")
        await expect(page.locator("#process-loop-intervene-text")).to_have_value("")
    launched = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [entry["args"][-6:] for entry in launched] == [
        ["run-skill", "--target-repo", str(first), "--args", "レーン1を止めて", "agent-toolkit:intervene"]
    ]


@pytest.mark.parametrize(
    ("running", "registered", "reason"),
    [
        (False, True, "スーパーバイザーが動いていないため起動できません"),
        (True, False, "process-loopが有効で作業ツリーのパスを持つ登録がありません"),
        (True, None, "対象リポジトリを取得できません"),
    ],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_intervene_is_disabled_with_the_reason(
    browser: playwright.async_api.Browser,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    running: bool,
    registered: bool | None,
    reason: str,
) -> None:
    """起動できない間は起動の欄を隠して理由を示し、起動に依らない「伝言を送る」だけを使える。  pyfltr: allow-comment"""
    _write_orchestrators(tmp_path, monkeypatch, running=running)
    _steady_status(monkeypatch)
    repos, _first, _second = _repos(tmp_path)
    launches = _Launches(repos if registered else {})
    launches.install(monkeypatch)
    if registered is None:
        monkeypatch.setattr(process_loop_intervene, "targets", _unreachable)
    box = FakeBox()
    box.install(monkeypatch)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-intervene > summary").click()
        await expect(page.locator("#process-loop-intervene-reason")).to_contain_text(reason)
        # pyfltr: allow-comment 起動できない間は、空の選択肢や押せない「起動」と、出していない操作の説明を並べない。
        await expect(page.locator("#process-loop-intervene-reason")).not_to_contain_text("「伝言を送る」")
        await expect(page.locator("#process-loop-intervene-repo")).to_be_hidden()
        await expect(page.locator("#process-loop-intervene-submit")).to_be_hidden()
        await expect(page.locator("#process-loop-intervene-modes")).to_be_hidden()
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / f"process-loop-unavailable-{registered}-{running}-390x844.png")
        await page.locator("#process-loop-intervene-text").fill("レーン2を止めて")
        await page.locator("#process-loop-tell-submit").click()
        result = page.locator("#process-loop-intervene-result")
        await expect(result).to_contain_text("伝言msg-1-browser-1を送りました。状態: 未配達")
        await expect(result.get_by_role("button", name="配達を確認")).to_be_focused()
    assert [record["text"] for record in box.posted] == ["レーン2を止めて"]
    assert launches.started == []


def _unreachable() -> list[dict[str, str]]:
    raise OSError("ssh: connect to host stheno: Connection timed out")
