from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import subprocess
import time
import typing

import playwright.async_api
import pytest
import quart

from agent_toolkit._atk.loop import runner
from agent_toolkit._atk.loop_state import drain
from agent_toolkit._atk.serve import process_loop_drain, process_loop_remote, retained, runtime
from agent_toolkit._atk.serve.browser_process_loop_intervene_test import _steady_status
from agent_toolkit._atk.serve.browser_process_loop_test import _app, _summary_value, _write_orchestrators
from agent_toolkit._atk.serve.process_loop_remote import RunningPlace
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import _browser_fixture, _serve  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import (
    SEND_ATTEMPTS,
    lose_answers,
    routed_responses,
    server_started_long_ago,
    wait_out_resends,
)

pytestmark = [pytest.mark.browser]

_REPOS = ["github.com/example/a", "github.com/example/b"]

_OVERFLOW = """dialog => [...dialog.querySelectorAll("*")]
  .filter(item => item.scrollWidth > item.clientWidth + 1 && getComputedStyle(item).display !== "inline")
  .map(item => item.id || item.className)"""


class _Cli:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.error = ""
        monkeypatch.setattr(process_loop_drain, "run_with_timeout", self._run)

    def _run(self, command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(command[-1])
        if self.error:
            return subprocess.CompletedProcess(command, 1, "", self.error)
        directory = runner.root()
        if command[-1] == "--drain":
            drain.request(directory, time.time(), ())
        else:
            drain.resume(directory, running=True)
        return subprocess.CompletedProcess(command, 0, "成功: 終えた", "")


async def _shot(page: playwright.async_api.Page, name: str) -> None:
    if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
        await page.screenshot(path=pathlib.Path(directory) / f"process-loop-drain-{name}.png")


@routed_responses
@pytest.mark.cpu_limit(3.0, reason="実ブラウザーで2つの幅と配色の確認・失敗・終了待ち・再開を描く")
@pytest.mark.asyncio(loop_scope="session")
async def test_drain_is_confirmed_shown_and_resumed(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    server_started_long_ago(monkeypatch)
    _steady_status(monkeypatch)
    monkeypatch.setattr(drain, "published_here", lambda: _REPOS)
    cli = _Cli(monkeypatch)
    expect = playwright.async_api.expect
    app = _app(tmp_path)
    async with _serve(app, browser) as (_context, page, port):
        await page.clock.install()
        await page.set_viewport_size({"width": 320, "height": 640})
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        opener = page.locator("#process-loop-intervene-button")
        section = page.locator("#process-loop-drain")
        button = page.locator("#process-loop-drain-button")
        dialog = page.locator("#process-loop-drain-dialog")
        submit = page.locator("#process-loop-drain-submit")
        await expect(page.locator("#process-loop-status-summary")).to_contain_text("稼働中")
        await opener.click()
        await expect(button).to_have_text("受け付けを止めて、終わったら停止")
        place = await page.locator("#process-loop-drain-place").text_content()
        assert place and "@" in place, "押す前に、対象の場所をボタンのそばに示す"
        await button.scroll_into_view_if_needed()
        await _shot(page, "section-320")

        for width, height, scheme in ((320, 640, "light"), (320, 480, "dark"), (1280, 800, "dark")):
            await page.set_viewport_size({"width": width, "height": height})
            await page.emulate_media(color_scheme=typing.cast(typing.Any, scheme))
            await button.focus()
            await button.press("Enter")
            await expect(dialog).to_be_visible()
            await expect(page.locator("#process-loop-drain-heading")).to_be_in_viewport(ratio=1)
            await expect(page.locator("#process-loop-drain-close")).to_be_in_viewport(ratio=1)
            await expect(page.locator("#process-loop-drain-target")).to_have_text(place)
            await expect(page.locator("#process-loop-drain-target")).to_be_in_viewport(ratio=1)
            await expect(page.locator("#process-loop-drain-publisher")).to_contain_text("2件のリポジトリの公開担当")
            for item in [*_REPOS, "publisher"]:
                await expect(page.locator("#process-loop-drain-publisher")).to_contain_text(item)
            if height == 480:
                await expect(page.locator("#process-loop-drain-close")).to_be_focused()
                await submit.scroll_into_view_if_needed()
            else:
                await expect(page.locator("#process-loop-drain-cancel")).to_be_focused()
            await expect(submit).to_be_in_viewport(ratio=1)
            overflow = await measure(dialog, _OVERFLOW)
            assert not overflow
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await _shot(page, f"dialog-{width}-{scheme}")
            await page.keyboard.press("Escape")
            await expect(dialog).to_be_hidden()
            await expect(button).to_be_focused()
        assert cli.calls == [], "確認を閉じただけでは送らない"

        cli.error = "失敗: 別の保存がprocess-loopのサービスを操作している"
        release = asyncio.Event()

        async def hold(route: playwright.async_api.Route) -> None:
            await release.wait()
            await route.continue_()

        await page.route("**/api/process-loop/drain", hold, times=1)
        await button.click()
        try:
            await submit.click()
            await expect(button).to_have_attribute("aria-busy", "true")
            await expect(submit).to_have_attribute("aria-busy", "true")
            assert await measure(submit, "el => getComputedStyle(el, '::before').content !== 'none'")
            await _shot(page, "sending-1280")
            await expect(page.locator("#process-loop-drain-cancel")).to_be_disabled()
            await expect(page.locator("#process-loop-drain-close")).to_be_disabled()
            await page.keyboard.press("Escape")
            await expect(dialog).to_be_visible()
        finally:
            release.set()
        await expect(page.locator("#process-loop-drain-alert")).to_have_text(re.compile("できませんでした: 別の保存が"))
        await expect(page.locator("#process-loop-drain-cancel")).to_be_enabled()
        await expect(submit).not_to_have_attribute("aria-busy", "true")
        await expect(submit).to_be_in_viewport(ratio=1)
        await _shot(page, "failed-1280")
        cli.error = ""
        attempts = 0

        async def lose(route: playwright.async_api.Route) -> None:
            nonlocal attempts
            attempts += 1
            await route.abort("connectionreset")

        await page.route("**/api/process-loop/drain", lose)
        await submit.click()
        alert, result = page.locator("#process-loop-drain-alert"), page.locator("#process-loop-drain-result")
        await expect(alert).to_contain_text("自動で送り直しています")
        await expect(alert).to_have_attribute("data-tone", "warning")
        await expect(result).to_be_hidden()
        await wait_out_resends(page, alert, "確かめられません")
        await expect(alert).to_have_attribute("data-tone", "error")
        assert attempts == SEND_ATTEMPTS
        await page.locator("#process-loop-drain-cancel").click()
        await expect(result).to_contain_text("確かめられません")
        await expect(result).not_to_contain_text("自動で送り直しています")
        await page.unroute("**/api/process-loop/drain", lose)
        sent = await lose_answers(page, "**/api/process-loop/drain", SEND_ATTEMPTS)
        await button.click()
        await submit.click()
        async with asyncio.timeout(20):
            while await dialog.is_visible():
                await page.clock.run_for(5_000)
        assert len(sent) == SEND_ATTEMPTS
        await expect(section).to_be_visible()
        await expect(page.locator("#operation-notice")).to_contain_text("終了待ちにしました")
        status = page.locator("#process-loop-status")
        await expect(_summary_value(status, "終了待ち")).to_have_text("残りの担当 確認中")
        reasons = page.get_by_role("list", name="待っている理由").get_by_role("listitem")
        await expect(reasons).to_have_text(["残る仕事の確認中"])
        await expect(button).to_have_text("受け付けを再開")

        state_path = runner.root() / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        record = drain.read(runner.root())
        assert record is not None
        observed = {
            "at": record.at,
            "checked_at": 1.0,
            "workers": 2,
            "working": ["動いている担当: レーン1、監査役"],
            "judgments": [],
            "own": [],
        }
        state_path.write_text(json.dumps({**state, "drain": observed}), encoding="utf-8")
        retained.for_app(typing.cast(typing.Any, app)).request("loop-status")
        await expect(_summary_value(status, "終了待ち")).to_have_text("残りの担当 2件・理由 1件", timeout=15_000)
        await expect(reasons).to_have_text(["動いている担当: レーン1、監査役"])
        await _shot(page, "waiting-1280")
        await page.set_viewport_size({"width": 320, "height": 640})
        await expect(_summary_value(status, "終了待ち")).to_be_visible()
        await _shot(page, "waiting-320")

        await button.click()
        await expect(page.locator("#operation-notice")).to_contain_text("受け付けを再開しました")
        await expect(button).to_have_text("受け付けを止めて、終わったら停止")
        await expect(status.locator("dt", has_text="終了待ち")).to_have_count(0)
        await expect(reasons).to_have_count(0)
        assert cli.calls == ["--drain", "--drain", "--resume"]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_shutdown_does_not_claim_the_request_failed(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    _Cli(monkeypatch)
    guidance = json.loads(runtime.SHUTDOWN_RESPONSE_BODY)["error"]
    responses = [
        (503, runtime.SHUTDOWN_RESPONSE_BODY),
        (409, json.dumps({"error": "別の保存中"}).encode()),
    ]

    async def fail_once(page: playwright.async_api.Page, status: int, body: bytes) -> None:
        async def fulfill(route: playwright.async_api.Route) -> None:
            await route.fulfill(status=status, content_type="application/json", body=body)

        await page.route("**/api/process-loop/drain", fulfill, times=1)

    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.set_viewport_size({"width": 320, "height": 640})
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-intervene-button").click()
        button = page.locator("#process-loop-drain-button")
        submit = page.locator("#process-loop-drain-submit")
        alert = page.locator("#process-loop-drain-alert")
        result = page.locator("#process-loop-drain-result")
        await expect(button).to_be_visible()
        place = await page.locator("#process-loop-drain-place").text_content()

        await button.click()
        for (status, body), message in zip(
            responses, (guidance, f"{place}を終了待ちにできませんでした: 別の保存中"), strict=True
        ):
            await fail_once(page, status, body)
            await submit.click()
            await expect(alert).to_have_text(message)
            await _shot(page, f"dialog-error-{status}")
        await submit.click()
        await expect(button).to_have_text("受け付けを再開")
        for (status, body), message in zip(
            responses, (guidance, f"{place}の受け付けを再開できませんでした: 別の保存中"), strict=True
        ):
            await fail_once(page, status, body)
            await button.click()
            await expect(result).to_have_text(message)
            await expect(result).to_be_in_viewport(ratio=1)
            await _shot(page, f"resume-error-{status}")


@pytest.mark.asyncio(loop_scope="session")
async def test_confirmed_place_that_stopped_is_not_replaced_by_another(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    cli = _Cli(monkeypatch)
    places = [RunningPlace("", "aki@serve"), RunningPlace("far", "eco@far")]

    async def running_places(*_args: object) -> tuple[RunningPlace, ...]:
        return tuple(places)

    async def read(_context: object, _host: str, op: str, _args: object) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            return {
                "status": {"at": 1_796_562_000, "windows": [{}], "actions": {"スーパーバイザーの停止": False}, "drain": None}
            }
        return {"events": [], "before": None, "reports": [], "policies": [], "lane_reason_state": "none"}

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-place").select_option("far")
        await page.locator("#process-loop-intervene-button").click()
        await expect(page.locator("#process-loop-drain-place")).to_have_text("far")
        await page.locator("#process-loop-drain-button").click()
        await expect(page.locator("#process-loop-drain-target")).to_have_text("far")
        del places[1]
        await page.locator("#process-loop-drain-submit").click()
        await expect(page.locator("#process-loop-drain-alert")).to_contain_text("farを終了待ちにできませんでした")
        assert cli.calls == [] and drain.read(runner.root()) is None


@pytest.mark.asyncio(loop_scope="session")
async def test_closing_after_the_loop_stopped_hands_focus_to_the_screen(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    expect = playwright.async_api.expect
    app = _app(tmp_path)
    async with _serve(app, browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-intervene-button").click()
        button = page.locator("#process-loop-drain-button")
        await expect(button).to_be_visible()
        await button.press("Enter")
        await expect(page.locator("#process-loop-drain-dialog")).to_be_visible()
        (runner.root() / "runner.json").unlink()
        retained.for_app(typing.cast(typing.Any, app)).request("loop-status")
        await expect(page.locator("#process-loop-drain")).to_be_hidden()
        await page.keyboard.press("Escape")
        await expect(page.locator("#process-loop-drain-dialog")).to_be_hidden()
        await expect(page.locator("#process-loop-app")).to_be_focused()


@pytest.mark.cpu_limit(2.0, reason="場所の数と理由の数を変え、2つの幅で状況の欄を描く")
@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_reasons_leave_the_status_as_low_as_a_single_reason(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    waiting: list[str] = []
    places = [RunningPlace("", "aki@serve")]

    async def running_places(*_args: object) -> tuple[RunningPlace, ...]:
        return tuple(places)

    async def read(*_args: object) -> dict[str, typing.Any]:
        return {"events": [], "before": None, "reports": [], "policies": [], "lane_reason_state": "none"}

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    monkeypatch.setattr(drain, "view", lambda *_args: {"at": 1.0, "workers": 4, "waiting": list(waiting)} if waiting else None)
    many = ["動いている担当: lane-51-exec、lane-52-exec、lane-53-exec、監査役"]
    many += [f"処理中のWI: 20261226-1924{number:02}-{number:03}.md" for number in range(25)]
    expect = playwright.async_api.expect
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(quart.Quart, app))
    async with _serve(app, browser) as (_context, page, port):
        status = page.locator("#process-loop-status")
        reasons = page.get_by_role("list", name="待っている理由").get_by_role("listitem")
        for count in (1, 2):
            places[1:] = [RunningPlace("far", "eco@far")][: count - 1]
            heights: dict[tuple[int, int], float] = {}
            for shown in ([], many[:1], many):
                waiting[:] = shown
                for kind in ("loop-host", "loop-status"):
                    store.request(kind, invalidate=True)
                    await store.get(kind).ready.wait()
                await page.set_viewport_size({"width": 390, "height": 844})
                await page.goto(f"http://127.0.0.1:{port}/process-loop?tab=intervene")
                await expect(page.locator("#process-loop-status-summary")).to_contain_text("稼働中")
                await expect(page.locator("#process-loop-place")).to_be_visible(visible=count > 1)
                await expect(reasons).to_have_text(shown)
                await expect(reasons.get_by_role("link")).to_have_count(sum("WI:" in text for text in shown))
                if shown:
                    await reasons.last.scroll_into_view_if_needed()
                    await expect(reasons.last).to_be_in_viewport(ratio=1)
                    await _shot(page, f"reasons-{count}-{len(shown)}-intervene")
                await page.get_by_role("tab", name="概要").click()
                for width, height in ((390, 844), (320, 640), (1280, 800)):
                    await page.set_viewport_size({"width": width, "height": height})
                    heights[width, len(shown)] = await measure(status, "el => el.getBoundingClientRect().height")
                    await _shot(page, f"reasons-{count}-{len(shown)}-{width}")
            for width in (390, 320, 1280):
                assert heights[width, len(many)] == heights[width, 1], heights
                assert heights[width, 1] - heights[width, 0] < 70, heights

        await page.set_viewport_size({"width": 390, "height": 844})
        await page.get_by_role("tab", name="操作", exact=True).click()
        link = reasons.get_by_role("link", name=many[20].removeprefix("処理中のWI: "))
        await link.focus()
        waiting[:] = many[:5] + many[6:]
        store.request("loop-status")
        await expect(reasons).to_have_text(waiting, timeout=15_000)
        await expect(link).to_be_focused()
