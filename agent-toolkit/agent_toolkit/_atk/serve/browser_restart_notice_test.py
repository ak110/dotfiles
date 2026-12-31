import asyncio
import contextlib
import datetime
import pathlib
import socket
from collections.abc import AsyncGenerator

import playwright.async_api
import pytest

from agent_toolkit._atk.serve.browser_encrypted_transport_test import (
    _TRANSPORT_WORKER,
    _app,
    _running,
    _wait_controlled_by,
    _write_marker,
)
from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_browser_harness_support import _write_entries
from agent_toolkit._testing.serve_browser_support import browser_timing_records
from agent_toolkit._testing.serve_browser_wi_support import _open_detail_more_if_needed
from agent_toolkit._testing.serve_support import _held_port

pytestmark = [pytest.mark.browser, pytest.mark.lasting_failures, pytest.mark.asyncio(loop_scope="session")]

_expect = playwright.async_api.expect
_WATCH_NOTICE = """() => {
  const status = document.getElementById('update-status');
  window.__noticed = !status.hidden;
  new MutationObserver(() => { window.__noticed ||= !status.hidden; }).observe(status, {attributes: true});
}"""
_CONFIRMED = "暗号化経路の目印"


def _change_marker(root: pathlib.Path) -> None:
    path = wi_entry_files.entry_path(root, "marker.md")
    path.write_text(path.read_text(encoding="utf-8").replace(_CONFIRMED, "再起動の後の件名"), encoding="utf-8")


@contextlib.asynccontextmanager
async def _open_page(browser: playwright.async_api.Browser, port: int) -> AsyncGenerator[playwright.async_api.Page]:
    context = await browser.new_context()
    try:
        page = await context.new_page()
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/")
        await _wait_controlled_by(page, _TRANSPORT_WORKER)
        await _expect(page.locator("#entry-list")).to_contain_text(_CONFIRMED)
        yield page
    finally:
        await context.close()


async def _advance(page: playwright.async_api.Page, seconds: int) -> None:
    for _ in range(seconds):
        await page.clock.run_for(1000)
        await asyncio.sleep(0.02)


async def _advance_until(page: playwright.async_api.Page, locator: playwright.async_api.Locator, *, visible: bool) -> None:
    for _ in range(90):
        if await locator.is_visible() == visible:
            return
        await _advance(page, 1)
    raise AssertionError(f"90秒進めても{'出ない' if visible else '消えない'}: {locator}")


async def _wait_recorded(log: pathlib.Path, operation: str) -> None:
    while operation not in {record["operation"] for record in browser_timing_records(log)}:
        await asyncio.sleep(0.05)


@contextlib.asynccontextmanager
async def _started(root: pathlib.Path, held: socket.socket, port: int) -> AsyncGenerator[None]:
    app, _ = _app(root, encrypted=True)
    async with _running(app, held, port):
        yield


@pytest.mark.cpu_limit(4.0, reason="開いたままの画面で、サーバーを止めて起動し直す。")
@pytest.mark.parametrize("stopped_seconds", [17, 40])
async def test_open_screen_reports_only_a_lasting_stop(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, stopped_seconds: int
) -> None:
    _write_entries(tmp_path)
    _write_marker(tmp_path)
    with _held_port() as (held, port):
        async with contextlib.AsyncExitStack() as closing:
            async with _started(tmp_path, held, port):
                page = await closing.enter_async_context(_open_page(browser, port))
                await page.evaluate(_WATCH_NOTICE)
                # 実時間でも時計が進むと、サーバーの起動が遅れた時に、次のやり直しまで帯の出る秒数を越える。
                # pyfltr: allow-comment(判断の理由)
                await page.clock.pause_at(datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=10))
            _change_marker(tmp_path)
            row = page.locator('.entry-select[data-key="awi.md"]')
            await row.click()
            await _advance(page, stopped_seconds)
            status = page.locator("#update-status")
            if stopped_seconds == 17:
                await _expect(page.locator(".entry-row[aria-busy=true]").filter(has=row)).to_be_visible()
            else:
                await _advance_until(page, status, visible=True)
                await _expect(status).to_contain_text("更新情報を取得できません。")
            async with _started(tmp_path, held, port):
                await _advance(page, 6)
                if stopped_seconds == 40:
                    await _advance_until(page, page.get_by_text("再起動の後の件名"), visible=True)
                await _expect(page.get_by_text("再起動の後の件名")).to_be_visible(timeout=60_000)
                await _expect(page.locator("#detail-dialog")).to_be_visible(timeout=60_000)
                await _advance_until(page, status, visible=False)
                assert await page.evaluate("window.__noticed") == (stopped_seconds == 40)
                await page.close()


@pytest.mark.cpu_limit(4.0, reason="Service Workerの登録を消した画面で、一覧の読み直しと保存を続ける。")
@pytest.mark.parametrize("operation", ["read", "write"])
async def test_screen_without_its_service_worker_returns_by_itself(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, operation: str
) -> None:
    _write_entries(tmp_path)
    _write_marker(tmp_path)
    with _held_port() as (held, port):
        app, recorder = _app(tmp_path, encrypted=True)
        async with _running(app, held, port), _open_page(browser, port) as page:
            await page.evaluate(_WATCH_NOTICE)
            await page.evaluate("window.__samePage = true")
            origin = f"http://127.0.0.1:{port}"
            row = page.locator('.entry-select[data-key="marker.md"]')
            if operation == "write":
                await row.click()
                await _open_detail_more_if_needed(page, "#user-comment-button")
                await page.locator("#user-comment-button").click()
                await page.locator("#user-comment-input").fill("書きかけの内容")
            devtools = await page.context.new_cdp_session(page)
            await page.evaluate("""() => {
              const sw = navigator.serviceWorker;
              const register = sw.register.bind(sw);
              const {promise, resolve} = Promise.withResolvers();
              window.allowRegistration = resolve;
              sw.register = (...args) => promise.then(() => register(...args));
            }""")
            await devtools.send("Storage.clearDataForOrigin", {"origin": origin, "storageTypes": "service_workers"})
            await page.wait_for_function("() => !navigator.serviceWorker.controller")
            if operation == "write":
                await page.locator("#save-user-comment-button").click()
            else:
                _change_marker(tmp_path)
                app.config["SERVE_STATE"].publish()
            await page.evaluate("window.allowRegistration()")
            if operation == "write":
                entry = wi_entry_files.entry_path(tmp_path, "marker.md")
                await _expect(page.locator("#user-comment-panel")).to_be_hidden()
                assert entry.read_text(encoding="utf-8").count("書きかけの内容") == 1
            else:
                await _advance_until(page, page.get_by_text("再起動の後の件名"), visible=True)
            await _wait_controlled_by(page, _TRANSPORT_WORKER)
            assert await page.evaluate("window.__samePage") is True
            assert await page.evaluate("window.__noticed") is False
            await _expect(page.get_by_text("HTTP 403")).to_have_count(0)
            await _advance(page, 6)
            await _wait_recorded(tmp_path / "state" / "serve" / "timings.jsonl", "transport-restore")
            assert "書きかけの内容".encode() not in recorder.data


@pytest.mark.cpu_limit(4.0, reason="Service Workerを登録し直せない画面で保存する。")
@pytest.mark.parametrize("noticed", [True, False])
async def test_save_ends_when_the_service_worker_does_not_return(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, noticed: bool
) -> None:
    _write_entries(tmp_path)
    _write_marker(tmp_path)
    with _held_port() as (held, port):
        app, recorder = _app(tmp_path, encrypted=True)
        async with _running(app, held, port), _open_page(browser, port) as page:
            await page.locator('.entry-select[data-key="marker.md"]').click()
            await _open_detail_more_if_needed(page, "#user-comment-button")
            await page.locator("#user-comment-button").click()
            await page.locator("#user-comment-input").fill("書きかけの内容")
            await page.evaluate("() => { ServiceWorkerContainer.prototype.register = () => new Promise(() => {}); }")
            await page.evaluate(
                """noticed => {
              const sw = navigator.serviceWorker;
              const {controller} = sw;
              window.released = new Promise(resolve => {
                sw.addEventListener('controllerchange', () => {
                  if (!noticed) Object.defineProperty(sw, 'controller', {get: () => controller});
                  resolve();
                }, {once: true});
              });
            }""",
                noticed,
            )
            devtools = await page.context.new_cdp_session(page)
            await devtools.send(
                "Storage.clearDataForOrigin", {"origin": f"http://127.0.0.1:{port}", "storageTypes": "service_workers"}
            )
            await page.evaluate("window.released")
            await page.locator("#save-user-comment-button").click()
            await _advance_until(page, page.get_by_text("暗号化した通信へ戻せません").first, visible=True)
            await _expect(page.locator("#user-comment-input")).to_have_value("書きかけの内容")
            app.config["SERVE_STATE"].publish()
            status = page.locator("#update-status")
            await _advance_until(page, status, visible=True)
            await _expect(status).to_contain_text("画面を読み直してください")
            await _expect(status).not_to_contain_text("動いているか確かめてください")
            if noticed:
                assert "書きかけの内容".encode() not in recorder.data
