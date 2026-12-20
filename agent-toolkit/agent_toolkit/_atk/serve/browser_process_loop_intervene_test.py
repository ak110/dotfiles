"""process-loop画面の介入の起動と、狭い画面で状況欄を低く保つことを実ブラウザーで確かめる。  pyfltr: allow-comment

実際の`atk run-skill`は起動せず、serveの中のプロセスの起動を置き換える。
"""

import asyncio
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
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _serve,
    guard_process_launch,
)

pytestmark = [pytest.mark.browser]


def _steady_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """要打ち手が1件だけの、要因を全て確認できた状況にそろえる。  pyfltr: allow-comment"""
    _record_lanes({"lane-1": frozenset({"20261207-010000-000.md", "20261207-010000-001.md"}), "lane-2": frozenset()})
    monkeypatch.setattr(process_loop_status, "clock", lambda: 1_796_562_000)
    monkeypatch.setattr(process_loop_status, "_history", lambda *_args, **_kwargs: ({}, {}, frozenset()))
    monkeypatch.setattr(process_loop_status, "_queue", lambda _ops: [])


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
        await expect(page.locator("#process-loop-status-summary")).to_contain_text("オーケストレーター")
        await page.locator("#process-loop-log-button").click()
        newest = page.locator("#process-loop-transcript > .event").filter(has_text=texts[-1])
        await expect(newest).to_be_in_viewport()
        narrow = await _status_layout(page)
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-status-390x844.png")
        # pyfltr: allow-comment 稼働と進捗を縦に並べても、ログの表示に画面の半分以上を残す。
        assert narrow["appTop"] <= 844 / 2
        _assert_status_is_compact(narrow)

        intervene = page.locator("#process-loop-intervene")
        await intervene.locator("summary").click()
        await expect(page.locator("#process-loop-status-details")).to_have_count(0)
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


class _HeldTargets:
    """起動先の取得（GET）を止めておき、指定した時に届ける。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self.held: list[playwright.async_api.Route] = []

    async def handle(self, route: playwright.async_api.Route) -> None:
        if route.request.method == "GET":
            self.held.append(route)
        else:
            await route.continue_()

    async def wait(self) -> None:
        for _ in range(200):
            if self.held:
                return
            await asyncio.sleep(0.05)
        raise AssertionError("起動先の取得が始まらない")

    async def release(self, page: playwright.async_api.Page) -> None:
        held, self.held = self.held, []
        async with page.expect_response(lambda response: "/api/process-loop/intervene" in response.url):
            for route in held:
                await route.continue_()


@pytest.mark.cpu_limit(1.0, reason="実ブラウザーで介入の欄を3回開閉し、止めた取得を届けて起動する")
@pytest.mark.asyncio(loop_scope="session")
async def test_prepared_targets_stay_while_the_intervene_reopens(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """画面の表示で準備した起動先は、開き直して読み直す間も隠さず、選択と入力を保つ。  pyfltr: allow-comment"""
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    repos, first, _second = _repos(tmp_path)
    launches = _Launches(repos)
    launches.install(monkeypatch)
    expect = playwright.async_api.expect
    held = _HeldTargets()
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        async with page.expect_response(lambda response: "/api/process-loop/intervene" in response.url):
            await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.route("**/api/process-loop/intervene*", held.handle)
        intervene = page.locator("#process-loop-intervene")
        repository = page.locator("#process-loop-intervene-repo")
        reason = page.locator("#process-loop-intervene-reason")
        await intervene.locator("summary").click()
        # pyfltr: allow-comment 開いた時の読み直しが届かない間も、準備済みの候補を出し、確認中の文を出さない。
        await held.wait()
        await expect(repository.locator("option")).to_have_text(["アルファ", "zeta"])
        await expect(reason).to_be_hidden()
        await page.locator("#process-loop-intervene-text").fill("レーン1を止めて")
        await repository.select_option(str(first))
        await intervene.locator("summary").click()
        await intervene.locator("summary").click()
        await expect(repository).to_be_visible()
        await expect(reason).to_be_hidden()
        await expect(repository).to_have_value(str(first))
        await held.release(page)
        await expect(repository).to_have_value(str(first))
        await expect(page.locator("#process-loop-intervene-text")).to_have_value("レーン1を止めて")
        await page.locator("#process-loop-intervene-submit").click()
        await expect(page.locator("#process-loop-intervene-result")).to_have_text("起動を受け付けました。")
    assert [started["command"][-6:] for started in launches.started] == [
        ["run-skill", "--target-repo", str(first), "--args", "レーン1を止めて", "agent-toolkit:intervene"]
    ]


@pytest.mark.asyncio(loop_scope="session")
async def test_message_is_sent_before_the_targets_are_prepared(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """起動先の準備が届く前に開いても伝言を送れ、届いた後は起動の欄が出る。  pyfltr: allow-comment"""
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    repos, _first, _second = _repos(tmp_path)
    launches = _Launches(repos)
    launches.install(monkeypatch)
    box = FakeBox()
    box.install(monkeypatch)
    expect = playwright.async_api.expect
    held = _HeldTargets()
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.route("**/api/process-loop/intervene*", held.handle)
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-intervene > summary").click()
        await expect(page.locator("#process-loop-intervene-repo")).to_be_hidden()
        await page.locator("#process-loop-intervene-text").fill("レーン2を止めて")
        await page.locator("#process-loop-tell-submit").click()
        await expect(page.locator("#process-loop-intervene-result")).to_contain_text("伝言msg-1-browser-1を送りました")
        await held.wait()
        await held.release(page)
        await expect(page.locator("#process-loop-intervene-repo").locator("option")).to_have_text(["アルファ", "zeta"])
        await expect(page.locator("#process-loop-intervene-reason")).to_be_hidden()
    assert [record["text"] for record in box.posted] == ["レーン2を止めて"]
    assert launches.started == []


@pytest.mark.cpu_limit(1.0, reason="実ブラウザーで状況欄を描き、介入の欄を2回開閉して伝言を送る")
@pytest.mark.asyncio(loop_scope="session")
async def test_failed_target_prefetch_shows_only_inside_the_intervene(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """表示時の起動先の取得に失敗しても、状況欄には失敗を出さず、介入の欄を開いた時に理由を示す。  pyfltr: allow-comment"""
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    monkeypatch.setattr(process_loop_intervene, "targets", _unreachable)
    box = FakeBox()
    box.install(monkeypatch)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        async with page.expect_response(lambda response: "/api/process-loop/intervene" in response.url):
            await page.goto(f"http://127.0.0.1:{port}/process-loop")
        status = page.locator("#process-loop-status")
        await expect(page.locator("#process-loop-status-summary")).to_contain_text("オーケストレーター")
        await expect(status).not_to_contain_text("対象リポジトリを取得できません")
        await expect(status).not_to_contain_text("stheno")
        await page.locator("#process-loop-intervene > summary").click()
        await expect(page.locator("#process-loop-intervene-reason")).to_contain_text(
            "対象リポジトリを取得できません: ssh: connect to host stheno"
        )
        await expect(page.locator("#process-loop-intervene-submit")).to_be_hidden()
        await page.locator("#process-loop-intervene-text").fill("レーン2を止めて")
        await page.locator("#process-loop-tell-submit").click()
        await expect(page.locator("#process-loop-intervene-result")).to_contain_text("伝言msg-1-browser-1を送りました")
        await page.locator("#process-loop-intervene > summary").click()
        await expect(status).not_to_contain_text("対象リポジトリを取得できません")
    assert [record["text"] for record in box.posted] == ["レーン2を止めて"]


def _unreachable() -> list[dict[str, str]]:
    raise OSError("ssh: connect to host stheno: Connection timed out")


@pytest.mark.asyncio(loop_scope="session")
async def test_intervene_stays_open_while_its_label_text_or_padding_is_pressed(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """欄の中のラベル・説明文・余白を押しても閉じず、外の操作部品を押すかTabで外へ出ると閉じる。  pyfltr: allow-comment"""
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    repos, _first, _second = _repos(tmp_path)
    _Launches(repos).install(monkeypatch)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        intervene = page.locator("#process-loop-intervene")
        text = page.locator("#process-loop-intervene-text")
        await intervene.locator("summary").click()
        await expect(page.locator("#process-loop-intervene-modes")).to_be_visible()
        await text.fill("レーン2を止めて")
        await page.locator("label[for='process-loop-intervene-text']").click()
        await expect(intervene).to_have_attribute("open", "")
        await expect(text).to_be_focused()
        await page.locator("#process-loop-intervene-modes").click()
        await expect(intervene).to_have_attribute("open", "")
        await page.locator("#process-loop-intervene-form").click(position={"x": 2, "y": 2})
        await expect(intervene).to_have_attribute("open", "")
        await expect(text).to_have_value("レーン2を止めて")
        await page.locator("#process-loop-log-button").click()
        await expect(intervene).not_to_have_attribute("open", "")
        await intervene.locator("summary").click()
        await page.locator("#process-loop-intervene-submit").focus()
        await page.keyboard.press("Tab")
        await expect(intervene).not_to_have_attribute("open", "")
