import asyncio
import os
import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk.loop import message_box
from agent_toolkit._atk.serve.browser_process_loop_intervene_test import _steady_status
from agent_toolkit._atk.serve.browser_process_loop_test import _app, _write_orchestrators
from agent_toolkit._testing.message_box_support import FakeBox
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _serve,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]


def _prepare(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, box: FakeBox) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    box.install(monkeypatch)


async def _open(page: playwright.async_api.Page, port: int) -> None:
    await page.set_viewport_size({"width": 390, "height": 844})
    await page.goto(f"http://127.0.0.1:{port}/process-loop")
    await page.locator("#process-loop-intervene-button").click()
    await playwright.async_api.expect(page.locator("#process-loop-tell-submit")).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_tell_sends_the_request_as_is_and_shows_the_delivery(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    box = FakeBox()
    _prepare(tmp_path, monkeypatch, box)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await _open(page, port)
        await page.locator("#process-loop-intervene-text").fill("PR #365を確認してマージして")
        await page.locator("#process-loop-tell-keep").check()
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-tell-390x844.png")
        await page.locator("#process-loop-tell-submit").click()
        result = page.locator("#process-loop-intervene-result")
        await expect(result).to_contain_text("伝言msg-1-browser-1を送りました。状態: 未配達")
        await expect(result).to_contain_text("解除: atk wi process-loop tell --release msg-1-browser-1")
        await expect(page.locator("#process-loop-intervene-text")).to_have_value("")
        await expect(page.locator("#process-loop-tell-keep")).not_to_be_checked()
        [record] = box.posted
        assert record["text"] == "PR #365を確認してマージして" and record["keep"] is True and "note" not in record
        assert isinstance(record["said_at"], float)
        check = result.get_by_role("button", name="配達を確認")
        await expect(check).to_be_focused()
        box.mark = message_box.Mark(message_box.DELIVERED, "supervisor-1", host="euryale", at=1_796_562_000)
        await page.keyboard.press("Enter")
        await expect(result).to_contain_text("配達の印あり（euryaleのスーパーバイザー、")
        await expect(result).to_contain_text("処置は発話で確かめます")
        await expect(check).to_be_focused()
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-tell-delivered-390x844.png")
        box.mark = message_box.Mark(message_box.WITHDRAWN, "supervisor-1", host="euryale", at=1_796_562_000)
        await check.click()
        await expect(result).to_contain_text("取り下げ（euryaleのスーパーバイザー、")
        await expect(result).not_to_contain_text("解除:")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_a_late_delivery_check_does_not_overwrite_a_newer_result(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    box = FakeBox()
    _prepare(tmp_path, monkeypatch, box)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        held: list[playwright.async_api.Route] = []
        arrived = asyncio.Event()

        async def hold(route: playwright.async_api.Route) -> None:
            held.append(route)
            arrived.set()

        await page.route("**/api/process-loop/tell/msg-1-browser-1", hold)
        await _open(page, port)
        text = page.locator("#process-loop-intervene-text")
        result = page.locator("#process-loop-intervene-result")
        await text.fill("1通目")
        await page.locator("#process-loop-tell-submit").click()
        await expect(result).to_contain_text("伝言msg-1-browser-1を送りました")
        first_check = await result.get_by_role("button", name="配達を確認").element_handle()
        await first_check.click()
        await arrived.wait()
        await text.fill("2通目")
        await page.locator("#process-loop-tell-submit").click()
        expected = "伝言msg-2-browser-1を送りました。状態: 未配達"
        await expect(result).to_contain_text(expected)
        box.mark = message_box.Mark(message_box.DELIVERED, "supervisor-1", host="euryale", at=1_796_562_000)
        await held[0].continue_()
        await page.wait_for_function("button => !button.hasAttribute('aria-busy')", arg=first_check)
        await expect(result).to_contain_text(expected)
        await expect(result).not_to_contain_text("msg-1-browser-1")


@pytest.mark.asyncio(loop_scope="session")
async def test_the_reach_warning_stays_after_checking_the_delivery(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    box = FakeBox(pushed=False, has_remote=False)
    _prepare(tmp_path, monkeypatch, box)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await _open(page, port)
        await page.locator("#process-loop-intervene-text").fill("レーン2を止めて")
        await page.locator("#process-loop-tell-submit").click()
        result = page.locator("#process-loop-intervene-result")
        warning = "serveのホストのスーパーバイザーにしか届きません"
        await expect(result).to_contain_text(warning)
        await expect(result).to_have_attribute("data-tone", "warning")
        box.mark = message_box.Mark(message_box.DELIVERED, "supervisor-1", host="browser-test", at=1_796_562_000)
        await result.get_by_role("button", name="配達を確認").click()
        await expect(result).to_contain_text("配達の印あり")
        await expect(result).to_contain_text(warning)
        await expect(result).to_have_attribute("data-tone", "warning")


@routed_responses
@pytest.mark.parametrize("sent_keep", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_changing_the_keep_box_while_sending_does_not_change_the_sent_message(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, sent_keep: bool
) -> None:
    box = FakeBox()
    _prepare(tmp_path, monkeypatch, box)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        held: list[playwright.async_api.Route] = []
        arrived = asyncio.Event()

        async def hold(route: playwright.async_api.Route) -> None:
            if route.request.method != "POST":
                await route.continue_()
                return
            held.append(route)
            arrived.set()

        await page.route("**/api/process-loop/tell", hold)
        await _open(page, port)
        keep = page.locator("#process-loop-tell-keep")
        await page.locator("#process-loop-intervene-text").fill("レーン2を止めて")
        await keep.set_checked(sent_keep)
        await page.locator("#process-loop-tell-submit").click()
        await arrived.wait()
        await keep.set_checked(not sent_keep)
        await held[0].continue_()
        result = page.locator("#process-loop-intervene-result")
        await expect(result).to_contain_text("伝言msg-1-browser-1を送りました")
        [record] = box.posted
        assert record.get("keep", False) is sent_keep, record
        release = "解除: atk wi process-loop tell --release msg-1-browser-1"
        if sent_keep:
            await expect(result).to_contain_text(release)
        else:
            await expect(result).not_to_contain_text(release)
        await expect(keep).to_be_checked(checked=not sent_keep)
        box.mark = message_box.Mark(message_box.DELIVERED, "supervisor-1", host="euryale", at=1_796_562_000)
        await result.get_by_role("button", name="配達を確認").click()
        await expect(result).to_contain_text("配達の印あり")
        if sent_keep:
            await expect(result).to_contain_text(release)
        else:
            await expect(result).not_to_contain_text(release)


@pytest.mark.parametrize("running", [True, False])
@pytest.mark.asyncio(loop_scope="session")
async def test_a_stopped_supervisor_is_told_to_deliver_after_the_next_start(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, running: bool
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=running)
    _steady_status(monkeypatch)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await _open(page, port)
        await expect(page.locator("#process-loop-status-summary")).to_contain_text("稼働中" if running else "停止")
        await expect(page.locator("#process-loop-tell-stopped")).to_be_visible(visible=not running)
