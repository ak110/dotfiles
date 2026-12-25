import os
import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk.loop import throughput
from agent_toolkit._atk.serve import process_loop_status
from agent_toolkit._atk.serve.browser_process_loop_test import (
    _app,
    _assert_status_is_compact,
    _status_layout,
    _write_orchestrators,
)
from agent_toolkit._testing.serve_browser_records_support import _record_lanes
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _serve,
)
from agent_toolkit._testing.serve_browser_wi_support import _restore_draft

pytestmark = [pytest.mark.browser]


def _steady_status(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_lanes({"lane-1": frozenset({"20261207-010000-000.md", "20261207-010000-001.md"}), "lane-2": frozenset()})
    monkeypatch.setattr(process_loop_status, "clock", lambda: 1_796_562_000)
    monkeypatch.setattr(throughput, "read_history", lambda *_args, **_kwargs: throughput.History({}, {}))


@pytest.mark.cpu_limit(1.0, reason="発話の記録を実ブラウザーで2幅に描き、介入の欄を開く")
@pytest.mark.asyncio(loop_scope="session")
async def test_narrow_status_is_short_and_keeps_its_height_on_the_intervene_tab(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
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
        assert narrow["appTop"] <= 844 / 2
        _assert_status_is_compact(narrow)

        intervene = page.locator("#process-loop-intervene")
        await page.locator("#process-loop-intervene-button").click()
        assert (await _status_layout(page))["status"]["height"] == narrow["status"]["height"], (
            "介入のタブを開くと状況欄の高さが変わった"
        )
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-intervene-390x844.png")

        await page.set_viewport_size({"width": 1280, "height": 800})
        await expect(intervene).to_be_visible()
        wide = await _status_layout(page)
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-status-1280x800.png")
        _assert_status_is_compact(wide)
        assert wide["status"]["height"] <= 0.25 * 800, wide


@pytest.mark.asyncio(loop_scope="session")
async def test_draft_stays_while_another_tab_is_read(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        text = page.locator("#process-loop-intervene-text")
        await page.get_by_role("tab", name="介入・停止").click()
        await text.fill("レーン2を止めて")
        await page.get_by_role("tab", name="ログ").click()
        await expect(text).to_be_hidden()
        await page.get_by_role("tab", name="介入・停止").click()
        await expect(text).to_have_value("レーン2を止めて")
        await page.reload()
        await page.get_by_role("tab", name="介入・停止").click()
        await expect(text).to_have_value("")
        keep = page.locator("#process-loop-tell-keep")
        await keep.check()
        await _restore_draft(page.locator("#process-loop-intervene"))
        await expect(text).to_have_value("レーン2を止めて")
        await expect(text).to_be_focused()
        await expect(keep).not_to_be_checked()
