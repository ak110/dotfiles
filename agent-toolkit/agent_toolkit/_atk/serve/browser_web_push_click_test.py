import contextlib
import pathlib
import re
from collections.abc import AsyncGenerator, Callable
from urllib.parse import parse_qs, urlsplit

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import web_push
from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_browser_harness_support import _write_entries  # noqa: F401
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _isolate_screen_server,
    _observe_screen_requests,
    _serve,
    _shown_notifications,
    _wait_wi_initial_load,
)

pytestmark = [pytest.mark.browser]

expect = playwright.async_api.expect

_CLICK = """async url => {
  const opened = [];
  const focused = [];
  self.clients.openWindow = async href => { opened.push(href); return null; };
  WindowClient.prototype.focus = async function () { focused.push(this.url); return this; };
  if (url !== null) {
    for (const notice of await self.registration.getNotifications()) notice.close();
    await self.registration.showNotification('新規未回答UWI', {data: {url}});
  }
  const [notification] = await self.registration.getNotifications();
  const event = new NotificationEvent('notificationclick', {notification});
  let handled;
  event.waitUntil = promise => { handled = promise; };
  self.dispatchEvent(event);
  await handled;
  return {opened, focused};
}"""


@contextlib.asynccontextmanager
async def _worker_app(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[tuple[playwright.async_api.BrowserContext, playwright.async_api.Page, str, Callable[[], None]]]:
    _isolate_screen_server(tmp_path, monkeypatch)
    plans = tmp_path / "plans"
    plans.mkdir()
    _write_entries(tmp_path)
    app = _browser_app(tmp_path, plans)
    async with _serve(app, browser) as (context, page, port):
        base = f"http://127.0.0.1:{port}"
        await context.grant_permissions(["notifications"], origin=base)
        yield context, page, base, app.config["SERVE_STATE"].publish


async def _open_with_worker(page: playwright.async_api.Page, url: str) -> playwright.async_api.Worker:
    await page.goto(url)
    await page.evaluate("navigator.serviceWorker.ready.then(() => true)")
    return page.context.service_workers[0]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(0.8, reason="実ブラウザーでサービスワーカーを登録し、開いている画面へ通知の対象を渡す。")
async def test_click_opens_target_in_existing_window_keeping_input(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _worker_app(notification_browser, tmp_path, monkeypatch) as (context, page, base, _publish):
        worker = await _open_with_worker(page, base + "/")
        await page.locator("#search-input").fill("入力中の検索語")
        await page.get_by_role("link", name="エージェント").first.click()
        await expect(page.locator("#screen-agents")).to_be_visible()

        result = await worker.evaluate(_CLICK, "./?filename=question.md")

        # Client.urlは履歴APIでの変更を反映しないため、前面に出した数で確かめる。 pyfltr: allow-comment(外部制約)
        assert result["opened"] == []
        assert len(result["focused"]) == 1
        assert len(context.pages) == 1
        await expect(page.locator("#detail-dialog")).to_be_visible()
        await expect(page.locator("#detail-filename")).to_have_text("question.md")
        conditions = {"view": ["search"], "q": ["入力中の検索語"]}
        assert parse_qs(urlsplit(page.url).query) == {**conditions, "filename": ["question.md"]}
        await expect(page.locator("#search-input")).to_have_value("入力中の検索語")

        result = await worker.evaluate(_CLICK, "./?filename=awi.md")
        assert (result["opened"], len(result["focused"])) == ([], 1)
        await expect(page.locator("#detail-filename")).to_have_text("awi.md")
        assert parse_qs(urlsplit(page.url).query) == {**conditions, "filename": ["awi.md"]}

        result = await worker.evaluate(_CLICK, "./process-loop")
        assert (result["opened"], len(result["focused"])) == ([], 1)
        await expect(page.locator("#screen-process-loop")).to_be_visible()
        await expect(page.locator("#detail-dialog")).to_be_hidden()
        assert page.url == base + "/process-loop"


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(
    0.8, reason="実ブラウザーでサービスワーカーを登録し、入力中のダイアログを保ったまま新しいウィンドウで開く。"
)
async def test_click_keeps_open_dialog_and_opens_new_window(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _worker_app(notification_browser, tmp_path, monkeypatch) as (context, page, base, _publish):
        worker = await _open_with_worker(page, base + "/")
        await page.locator("#create-button").click()
        await page.locator("#create-content").fill("書きかけの本文")

        result = await worker.evaluate(_CLICK, "./?filename=question.md")

        target = base + "/?filename=question.md"
        assert result == {"opened": [target], "focused": []}
        await expect(page.locator("#create-dialog")).to_be_visible()
        await expect(page.locator("#create-content")).to_have_value("書きかけの本文")
        assert page.url == base + "/"

        await page.goto(base + "/?filename=question.md")
        await page.locator("#answer-input").fill("書きかけの回答")

        result = await worker.evaluate(_CLICK, "./?filename=awi.md")

        assert result == {"opened": [base + "/?filename=awi.md"], "focused": []}
        await expect(page.locator("#detail-filename")).to_have_text("question.md")
        await expect(page.locator("#answer-input")).to_have_value("書きかけの回答")
        assert page.url == base + "/?filename=question.md"


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(0.8, reason="実ブラウザーでサービスワーカーを登録し、ウィンドウが無い時とスコープ外のURLを確かめる。")
async def test_click_without_window_opens_new_window_within_scope(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _worker_app(notification_browser, tmp_path, monkeypatch) as (context, page, base, _publish):
        worker = await _open_with_worker(page, base + "/")
        await page.close()

        result = await worker.evaluate(_CLICK, "./?filename=question.md")
        assert result == {"opened": [base + "/?filename=question.md"], "focused": []}

        result = await worker.evaluate(_CLICK, "https://example.com/?filename=question.md")
        assert result == {"opened": [base + "/"], "focused": []}
        assert context.pages == []

        opened = await context.new_page()
        await opened.goto(base + "/?filename=question.md")
        await expect(opened.locator("#detail-dialog")).to_be_visible()
        await expect(opened.locator("#detail-filename")).to_have_text("question.md")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(0.8, reason="実ブラウザーで画面の通知を出し、出した画面が消えた後に押して対象が開くことを確かめる。")
@pytest.mark.parametrize("gone", ["reload", "close"])
async def test_page_notification_opens_target_after_its_page_is_gone(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, gone: str
) -> None:
    async with _worker_app(notification_browser, tmp_path, monkeypatch) as (_context, page, base, publish):
        await _observe_screen_requests(page)
        worker = await _open_with_worker(page, base + "/")
        await _wait_wi_initial_load(page)
        items = {"20261220-170000-001.md", "20261220-170000-002.md"}
        async with _shown_notifications(page, len(items)):
            for item in items:
                wi_entry_files.write_uwi(tmp_path, item, state="inbox")
            publish()
        targets = {f"{base}/?filename={item}" for item in items}

        if gone == "close":
            await page.close()
            results = [await worker.evaluate(_CLICK, None) for _ in items]
            assert [result["focused"] for result in results] == [[], []]
            assert {url for result in results for url in result["opened"]} == targets
            return
        await page.reload()
        await expect(page.locator("#entry-list .entry-row").first).to_be_visible()
        detail = page.locator("#detail-filename")
        remaining = set(items)
        while remaining:
            result = await worker.evaluate(_CLICK, None)
            assert (result["opened"], len(result["focused"])) == ([], 1)
            # `page.url`は履歴APIの変更に遅れて追いつくため、詳細の切り替わりを先に待つ。
            # pyfltr: allow-comment(外部制約)
            await expect(detail).to_have_text(re.compile("|".join(map(re.escape, remaining))))
            shown = await detail.inner_text()
            await expect(page).to_have_url(f"{base}/?filename={shown}")
            remaining.remove(shown)


@pytest.mark.plain_transport("起動後に、暗号化なしで使うWeb Pushのワーカーのファイルを差し替える")
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(0.8, reason="実ブラウザーでサービスワーカーを登録し、画面を開いたまま更新する。")
async def test_updated_worker_replaces_old_one_while_page_stays_open(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _worker_app(notification_browser, tmp_path, monkeypatch) as (_context, page, base, _publish):
        await _open_with_worker(page, base + "/")
        # Chromiumは、切り替えのために止める途中の古いワーカーに要求が届くと、古いワーカーを起動し直して切り替えを先送りする。
        # atkの画面は開いた直後に先読みの要求を続けて出すため、要求を出さないページで確かめる。
        # pyfltr: allow-comment(外部制約)
        await page.goto(base + "/wi-push-worker.js")
        assert await page.evaluate("Boolean(navigator.serviceWorker.controller)")
        updated = tmp_path / "updated_worker.js"
        updated.write_bytes(web_push.WORKER_SCRIPT.read_bytes() + b"\nself.updatedForTest = true;\n")
        monkeypatch.setattr(web_push, "WORKER_SCRIPT", updated)
        replaced = await page.evaluate(
            """async () => {
              const changed = new Promise(resolve => {
                navigator.serviceWorker.addEventListener('controllerchange', () => resolve(true), {once: true});
                setTimeout(() => resolve(false), 5000);
              });
              await (await navigator.serviceWorker.getRegistration()).update();
              return changed;
            }"""
        )
        assert replaced


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(2.0, reason="実ブラウザーでサービスワーカーを登録し、要求を重ねて切り替えを取りやめさせてから更新する。")
@pytest.mark.parametrize(
    "transport",
    ["encrypted", pytest.param("plain", marks=pytest.mark.plain_transport("暗号化なしで使うWeb Pushのワーカーを確かめる"))],
)
async def test_updated_worker_replaces_old_one_despite_overlapping_requests(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    script = tmp_path / "served_worker.js"
    script.write_bytes(web_push.WORKER_SCRIPT.read_bytes())
    monkeypatch.setattr(web_push, "WORKER_SCRIPT", script)
    async with _worker_app(notification_browser, tmp_path, monkeypatch) as (_context, page, base, publish):
        await _observe_screen_requests(page)
        await _open_with_worker(page, base + "/")
        await page.reload()
        served = await page.evaluate("navigator.serviceWorker.controller.scriptURL")
        assert served.endswith("/__transport/sw.js" if transport == "encrypted" else "/wi-push-worker.js")
        await _wait_wi_initial_load(page)
        script.write_bytes(script.read_bytes() + b"\nself.updatedForTest = true;\n")
        replaced = await page.evaluate(
            """async () => {
              const registration = await navigator.serviceWorker.getRegistration();
              const changed = new Promise(resolve => {
                navigator.serviceWorker.addEventListener('controllerchange', () => resolve(true), {once: true});
                setTimeout(() => resolve(false), 15000);
              });
              registration.addEventListener('updatefound', () => {
                const worker = registration.installing;
                worker.addEventListener('statechange', () => {
                  if (worker.state !== 'installed') return;
                  for (let i = 0; i < 20; i++) setTimeout(() => fetch('./favicon.svg?' + i), i);
                });
              });
              await registration.update();
              return changed;
            }"""
        )
        assert replaced
        wi_entry_files.write_uwi(tmp_path, "20261220-170000-009.md", state="inbox")
        publish()
        await expect(page.locator("#entry-list")).to_contain_text("20261220-170000-009")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("order", ["delayed", "silent", "automatic"])
async def test_worker_replacement_orders_release_before_retry(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    script = tmp_path / "served_worker.js"
    script.write_bytes(web_push.WORKER_SCRIPT.read_bytes())
    monkeypatch.setattr(web_push, "WORKER_SCRIPT", script)
    async with _worker_app(notification_browser, tmp_path, monkeypatch) as (_context, page, base, publish):
        await page.clock.install()
        await _observe_screen_requests(page)
        await _open_with_worker(page, base + "/")
        await page.reload()
        await _wait_wi_initial_load(page)
        await page.clock.pause_at(await page.evaluate("Date.now() + 2000"))
        script.write_bytes(
            script.read_bytes()
            + b"""
            const activate = self.skipWaiting.bind(self);
            self.skipWaiting = () => Promise.resolve();
            self.addEventListener('install', () => { self.skipWaiting = activate; });
        """
        )
        await page.evaluate(
            """async order => {
              const sw = navigator.serviceWorker;
              const registration = await sw.getRegistration();
              window.oldController = sw.controller;
              window.steps = [];
              window.openedBeforeRelease = Infinity;
              const post = ServiceWorker.prototype.postMessage;
              ServiceWorker.prototype.postMessage = function(data, ...args) {
                if (data.type === 'pytilpack-transport-release-reads') {
                  steps.push('release');
                  window.openedBeforeRelease = window.__screenRequests.opened['/api/updates'];
                  if (order === 'silent') return post.call(this, data);
                  setTimeout(() => {
                    const {port1, port2} = new MessageChannel();
                    port1.onmessage = event => {
                      port1.close();
                      if (order === 'automatic') {
                        steps.push('activate');
                        post.call(registration.waiting, {type: 'atk-skip-waiting'});
                      } else {
                        steps.push('received');
                        args[0][0].postMessage(event.data);
                      }
                    };
                    post.call(this, data, [port2]);
                  }, 0);
                  return;
                }
                if (data.type === 'atk-skip-waiting') {
                  steps.push('retry');
                  if (order === 'silent') return;
                }
                post.call(this, data, ...args);
              };
              window.changed = new Promise(resolve => sw.addEventListener('controllerchange', resolve, {once: true}));
              // 画面を開いた後の自動の確認が、書き換えの前の内容を読んでいると、update()はその確認に相乗りして終わる。
              // pyfltr: allow-comment(外部制約)
              while (!registration.installing && !registration.waiting) await registration.update();
              const worker = registration.installing || registration.waiting;
              while (worker.state !== 'installed') {
                await new Promise(resolve => worker.addEventListener('statechange', resolve, {once: true}));
              }
            }""",
            order,
        )
        await page.clock.fast_forward(3000)
        if order == "silent":
            await page.clock.fast_forward(500)
            await page.clock.fast_forward(4500)
        else:
            await page.clock.run_for(1)
            await page.evaluate("window.changed.then(() => true)")
        await page.clock.resume()
        await page.wait_for_function(
            "window.__screenRequests.opened['/api/updates'] > window.openedBeforeRelease", timeout=15000
        )
        assert (
            await page.evaluate("steps")
            == {
                "delayed": ["release", "received", "retry"],
                "silent": ["release", "retry"],
                "automatic": ["release", "activate"],
            }[order]
        )
        assert await page.evaluate("navigator.serviceWorker.controller === oldController") == (order == "silent")
        wi_entry_files.write_uwi(tmp_path, "20261220-170000-009.md", state="inbox")
        publish()
        await expect(page.locator("#entry-list")).to_contain_text("20261220-170000-009")
