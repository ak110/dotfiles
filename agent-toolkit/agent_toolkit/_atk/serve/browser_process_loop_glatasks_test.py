from __future__ import annotations

import os
import pathlib
import subprocess
import threading
import typing

import playwright.async_api
import pytest
import quart

from agent_toolkit._atk import glatasks
from agent_toolkit._atk.serve import process_loop_drain
from agent_toolkit._atk.serve.browser_process_loop_intervene_test import _steady_status
from agent_toolkit._atk.serve.browser_process_loop_test import _app, _write_orchestrators
from agent_toolkit._testing.serve_browser_layout_support import measured_box
from agent_toolkit._testing.serve_browser_support import _browser_fixture, _serve  # noqa: F401

pytestmark = [pytest.mark.browser]


class _Cli:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls = 0
        self.error = ""
        self.release = threading.Event()
        monkeypatch.setattr(process_loop_drain, "run_with_timeout", self._run)

    def _run(self, command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command[-1] == "glatasks"
        self.calls += 1
        self.release.wait(20)
        return subprocess.CompletedProcess(
            command, 2 if self.error else 0, "成功: 未着手のタスク2件をオーケストレーターへ渡した", self.error
        )


@pytest.mark.asyncio(loop_scope="session")
async def test_one_press_starts_once_and_shows_the_result(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    settings = ["https://tasks.example.com", ""]
    monkeypatch.setattr(glatasks, "configured_settings", lambda: tuple(settings))
    cli = _Cli(monkeypatch)
    expect = playwright.async_api.expect

    async def shot(name: str) -> None:
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / f"process-loop-glatasks-{name}.png")

    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        button = page.locator("#process-loop-glatasks-button")
        result = page.locator("#process-loop-glatasks-result")
        drain = page.locator("#process-loop-drain-button")
        for name in ("", "AI依頼"):
            ready = threading.Event()
            settings[1] = name
            monkeypatch.setattr(glatasks, "configured_settings", lambda ready=ready: ready.wait(20) and tuple(settings))
            try:
                async with page.expect_response("**/api/glatasks/status"):
                    await page.get_by_role("tab", name="操作", exact=True).click()
                    await expect(drain).to_be_visible()
                    before = await measured_box(drain)
                    await shot("loading" if name else "unconfigured")
                    ready.set()
            finally:
                ready.set()
            if name:
                await expect(button).to_be_visible()
            else:
                await expect(button).to_be_hidden()
            assert before and await measured_box(drain) == before
            if not name:
                await page.locator("#process-loop-overview-button").click()
        await expect(button).to_have_text("GLATasks連携")
        await button.focus()
        await button.press("Enter")
        await expect(button).to_have_attribute("aria-busy", "true")
        await button.press("Enter")
        cli.release.set()
        notice = page.locator("#operation-notice")
        await expect(notice).to_contain_text("GLATasks連携: 未着手のタスク2件をオーケストレーターへ渡した。")
        await expect(notice).to_have_attribute("role", "status")
        await expect(result).to_be_hidden()
        await expect(button).to_be_focused()
        assert cli.calls == 1

        cli.error = (
            "失敗: GLATasksと未連携です\n"
            "次の操作: aki@example-host (Linux)のatk serveの設定画面にある「GLATasks OAuth連携」で連携してから、やり直す"
        )
        for width, height, scheme in ((1280, 800, "light"), (1280, 600, "light"), (390, 664, "light"), (320, 640, "dark")):
            await page.set_viewport_size({"width": width, "height": height})
            await page.emulate_media(color_scheme=typing.cast(typing.Any, scheme))
            await shot(f"ready-{width}x{height}")
            await button.click()
            await expect(result).to_have_attribute("role", "alert")
            await expect(result).to_contain_text("始められませんでした: GLATasksと未連携です。aki@example-host")
            await expect(result).to_contain_text("設定画面にある")
            await expect(result).to_be_in_viewport(ratio=1)
            await expect(button).to_be_focused()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await shot(f"failed-{width}x{height}")


@pytest.mark.asyncio(loop_scope="session")
async def test_button_appears_after_a_failed_status_without_reopening_the_tab(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    monkeypatch.setattr(glatasks, "configured_settings", lambda: ("https://tasks.example.com", "AI依頼"))
    app = _app(tmp_path)
    assert isinstance(app, quart.Quart)
    failing = True

    @app.before_request
    async def fail() -> tuple[str, int] | None:
        return ("", 503) if failing and quart.request.path == "/api/glatasks/status" else None

    async with _serve(app, browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        async with page.expect_response("**/api/glatasks/status") as refused:
            await page.get_by_role("tab", name="操作", exact=True).click()
        assert (await refused.value).status == 503
        button = page.locator("#process-loop-glatasks-button")
        await playwright.async_api.expect(button).to_be_hidden()
        failing = False
        await playwright.async_api.expect(button).to_be_visible(timeout=20_000)
