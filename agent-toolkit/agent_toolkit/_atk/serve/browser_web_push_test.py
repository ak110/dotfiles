import asyncio
import base64
import contextlib
import json
import pathlib
import threading
from collections.abc import AsyncGenerator

import playwright.async_api
import pytest
import quart
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from http_ece import decrypt

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.serve import web_push
from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_browser_harness_support import _write_entries  # noqa: F401
from agent_toolkit._testing.serve_browser_layout_support import measure, measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_app,
    _isolate_screen_server,
    _observe_screen_requests,
    _serve,
    _shown_notifications,
    _wait_wi_initial_load,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(1.0, reason="実ブラウザーで通知の表示と後片付けまで確認し、失敗時の証拠も記録する。")
async def test_worker_displays_notification_without_work_item_page(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_screen_server(tmp_path, monkeypatch)
    config_settings.save_config({"serve_web_push": "false", "serve_web_push_details": "true"})
    plans = tmp_path / "plans"
    plans.mkdir()
    _write_entries(tmp_path)
    packets: asyncio.Queue[requests.PreparedRequest] = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def receive(_session, request, **_kwargs):
        loop.call_soon_threadsafe(packets.put_nowait, request)
        response = requests.Response()
        response.status_code = 201
        return response

    monkeypatch.setattr(requests.Session, "send", receive)
    app = _browser_app(tmp_path, plans)
    async with _serve(app, notification_browser) as (context, page, port):
        base = f"http://127.0.0.1:{port}"
        await context.grant_permissions(["notifications"], origin=base)
        endpoint = "https://fcm.googleapis.com/fcm/send/fixture"
        receiver_key = ec.generate_private_key(ec.SECP256R1())
        public = receiver_key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        auth_secret = bytes(16)
        keys = {
            "p256dh": base64.urlsafe_b64encode(public).decode().rstrip("="),
            "auth": base64.urlsafe_b64encode(auth_secret).decode().rstrip("="),
        }
        fake = json.dumps({"endpoint": endpoint, "keys": keys})
        await page.add_init_script(
            f"""(() => {{
              let subscription;
              window.browserNotices = [];
              window.Notification = new Proxy(Notification, {{
                construct: (target, args) => {{
                  window.browserNotices.push(args[0]);
                  return Reflect.construct(target, args);
                }}
              }});
              PushManager.prototype.getSubscription = async () => subscription;
              PushManager.prototype.subscribe = async () => subscription = {{
                endpoint: {json.dumps(endpoint)}, toJSON: () => ({fake})
              }};
            }})();"""
        )
        await _observe_screen_requests(page)
        await page.goto(base + "/")
        await playwright.async_api.expect(page.locator("#entry-list .entry-row").first).to_be_visible()
        await _wait_wi_initial_load(page)
        subscribe = page.get_by_role("button", name="閉じていても通知する")
        await playwright.async_api.expect(subscribe).to_be_visible()
        async with page.expect_response(
            lambda response: "/api/web-push" in response.url and response.request.method == "POST"
        ) as pending:
            await subscribe.focus()
            await subscribe.press("Enter")
        assert await (await pending.value).json() == {"subscribed": True}
        await playwright.async_api.expect(page.get_by_role("button", name="Web Pushを解除")).to_be_focused()

        item = "20261125-231000-001.md"
        async with page.expect_response(
            lambda response: (
                "/api/web-push" in response.url
                and response.request.method == "POST"
                and response.request.post_data_json == {"endpoint": endpoint, "check": True}
            )
        ) as subscription_check:
            wi_entry_files.write_uwi(tmp_path, item, state="inbox")
            app.config["SERVE_STATE"].publish()
        assert await (await subscription_check.value).json() == {"subscribed": True}

        holder = await context.new_page()
        await holder.goto(base + "/agents")
        assert await page.evaluate("window.browserNotices") == []
        await page.close()
        cdp = await context.new_cdp_session(holder)
        registered: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        def on_update(event):
            for registration in event["registrations"]:
                if registration["scopeURL"] == base + "/" and not registered.done():
                    registered.set_result(registration["registrationId"])

        cdp.on("ServiceWorker.workerRegistrationUpdated", on_update)
        await cdp.send("ServiceWorker.enable")
        registration_id = await registered
        packet = await packets.get()
        assert packet.url == endpoint
        assert packet.headers["Content-Encoding"] == "aes128gcm"
        assert isinstance(packet.body, bytes)
        assert item.encode() not in packet.body
        data = decrypt(packet.body, private_key=receiver_key, auth_secret=auth_secret, version="aes128gcm").decode()
        url = "./?filename=" + item
        assert json.loads(data) == {"title": "新規未回答UWI", "body": "", "url": url}
        [worker] = context.service_workers
        async with _shown_notifications(worker):
            await cdp.send(
                "ServiceWorker.deliverPushMessage",
                {"origin": base, "registrationId": registration_id, "data": data},
            )
        assert await holder.evaluate(
            """async url => {
              const registration = await navigator.serviceWorker.getRegistration();
              const notices = await registration.getNotifications();
              return notices.some(notice => notice.title === '新規未回答UWI' &&
                notice.data.url === url);
            }""",
            url,
        )


# 外部のPushサービスとの購読だけを、Push APIの仕様の動きで代用する。
# 購読が残っていれば、鍵が同じなら同じ購読を返し、鍵が違えば失敗する。 pyfltr: allow-comment(外部制約)
_FAKE_PUSH_MANAGER = """(() => {
  const read = () => JSON.parse(localStorage.getItem('fake-subscription'));
  const wrap = saved => saved && {
    endpoint: saved.endpoint,
    toJSON: () => ({endpoint: saved.endpoint, keys: saved.keys}),
    unsubscribe: async () => { localStorage.removeItem('fake-subscription'); return true; }
  };
  PushManager.prototype.getSubscription = async () => wrap(read());
  PushManager.prototype.subscribe = async options => {
    const saved = read();
    if (saved && saved.applicationServerKey !== options.applicationServerKey) {
      throw new DOMException('鍵が違う購読が残っている', 'InvalidStateError');
    }
    if (!saved) {
      localStorage.setItem('fake-subscription', JSON.stringify({
        endpoint: 'https://fcm.googleapis.com/fcm/send/created', applicationServerKey: options.applicationServerKey,
        keys: {p256dh: options.applicationServerKey, auth: 'AAAAAAAAAAAAAAAAAAAAAA'}
      }));
    }
    return wrap(read());
  };
})();"""
_OLD_ENDPOINT = "https://fcm.googleapis.com/fcm/send/old"
_NEW_ENDPOINT = "https://fcm.googleapis.com/fcm/send/created"


async def _open_with_old_subscription(
    context: playwright.async_api.BrowserContext, page: playwright.async_api.Page, base: str, key: str
) -> None:
    await context.grant_permissions(["notifications"], origin=base)
    await page.add_init_script(_FAKE_PUSH_MANAGER)
    saved = json.dumps({"endpoint": _OLD_ENDPOINT, "applicationServerKey": key, "keys": {}})
    await page.goto(base + "/wi-push-worker.js")
    await page.evaluate("saved => localStorage.setItem('fake-subscription', saved)", saved)
    await page.goto(base + "/")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("same_key", [True, False])
async def test_subscribing_again_replaces_the_subscription_left_in_the_browser(
    notification_browser: playwright.async_api.Browser,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    same_key: bool,
) -> None:
    _isolate_screen_server(tmp_path, monkeypatch)
    plans = tmp_path / "plans"
    plans.mkdir()
    _write_entries(tmp_path)
    push = web_push.WebPush(web_push.default_directory())
    async with _serve(_browser_app(tmp_path, plans), notification_browser) as (context, page, port):
        base = f"http://127.0.0.1:{port}"
        await _open_with_old_subscription(context, page, base, push.public_key() if same_key else "old-key")
        subscribe = page.get_by_role("button", name="閉じていても通知する")
        await subscribe.click()
        await playwright.async_api.expect(subscribe).to_be_hidden()
        assert list(push._subscriptions()) == [_NEW_ENDPOINT]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("status", "text"),
    [
        (
            403,
            "この端末へ通知が届きません。「閉じていても通知する」で購読し直してください。",
        ),
        (410, "購読が失効し、この端末へ通知が届きません。「閉じていても通知する」で購読し直してください。"),
        (413, "この端末へ通知が届きません。購読し直しても直らないため、AWIで修正を依頼してください（HTTP 413）。"),
    ],
)
async def test_refused_device_shows_the_failure_and_next_action(
    notification_browser: playwright.async_api.Browser,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    text: str,
) -> None:
    _isolate_screen_server(tmp_path, monkeypatch)
    plans = tmp_path / "plans"
    plans.mkdir()
    _write_entries(tmp_path)
    push = web_push.WebPush(web_push.default_directory())
    push.update_subscription(_OLD_ENDPOINT, {"endpoint": _OLD_ENDPOINT, "keys": {}})
    monkeypatch.setattr(web_push, "_send", lambda *_args: status)
    push.notify("題名", "./")
    async with _serve(_browser_app(tmp_path, plans), notification_browser) as (context, page, port):
        await _open_with_old_subscription(context, page, f"http://127.0.0.1:{port}", push.public_key())
        notice = page.locator("#operation-notice")
        await playwright.async_api.expect(notice).to_contain_text(text)
        subscribe = page.get_by_role("button", name="閉じていても通知する")
        unsubscribe = page.get_by_role("button", name="Web Pushを解除")
        if status == 413:
            await playwright.async_api.expect(unsubscribe).to_be_visible()
            await playwright.async_api.expect(subscribe).to_be_hidden()
            return
        await page.set_viewport_size({"width": 390, "height": 844})
        await playwright.async_api.expect(page.get_by_role("button", name="新規追加")).to_be_in_viewport(ratio=1)
        await subscribe.click()
        await playwright.async_api.expect(notice).to_contain_text("この端末のWeb Pushを購読し直しました。")
        await playwright.async_api.expect(subscribe).to_be_hidden()
        await playwright.async_api.expect(notice).not_to_contain_text("届きません")
        assert [item for item in push._subscriptions().values() if "refused" in item] == []
        await playwright.async_api.expect(unsubscribe).to_be_visible()


@contextlib.asynccontextmanager
async def _open_page_with_undecided_first_item(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> AsyncGenerator[tuple[playwright.async_api.Page, web_push.WebPush, threading.Event, str]]:
    _isolate_screen_server(tmp_path, monkeypatch)
    plans = tmp_path / "plans"
    plans.mkdir()
    _write_entries(tmp_path)
    push = web_push.WebPush(web_push.default_directory())
    push.update_subscription(_OLD_ENDPOINT, {"endpoint": _OLD_ENDPOINT, "keys": {}})
    scanned = threading.Event()
    decide = threading.Event()
    scan = web_push.WebPush.scan

    def observed_scan(*args):
        try:
            return scan(*args)
        finally:
            scanned.set()

    def send(*_args):
        decide.wait(60)
        return status

    monkeypatch.setattr(web_push, "_SCAN_INTERVAL_SECONDS", 0.1)
    monkeypatch.setattr(web_push.WebPush, "scan", observed_scan)
    monkeypatch.setattr(web_push, "_send", send)
    app = _browser_app(tmp_path, plans)
    async with _serve(app, browser) as (context, page, port):
        try:
            await page.add_init_script(
                """window.pageNotices = [];
                ServiceWorkerRegistration.prototype.showNotification = async (title, options) => {
                  window.pageNotices.push(options.body);
                  window.pageTag = options.tag;
                };"""
            )
            await _observe_screen_requests(page)
            await _open_with_old_subscription(context, page, f"http://127.0.0.1:{port}", push.public_key())
            await _wait_wi_initial_load(page)
            assert await asyncio.to_thread(scanned.wait, 30)
            item = "20261125-231000-001.md"
            async with page.expect_response(_is_check):
                wi_entry_files.write_uwi(tmp_path, item, state="inbox")
                app.config["SERVE_STATE"].publish()
            yield page, push, decide, item
        finally:
            decide.set()


def _is_check(response: playwright.async_api.Response) -> bool:
    return "/api/web-push" in response.url and '"check":true' in (response.request.post_data or "")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(("status", "text"), [(403, "HTTP 403）"), (410, "購読が失効し"), (413, "HTTP 413）"), (201, "")])
async def test_open_page_learns_the_result_of_the_first_item(
    notification_browser: playwright.async_api.Browser,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    text: str,
) -> None:
    async with _open_page_with_undecided_first_item(notification_browser, tmp_path, monkeypatch, status) as opened:
        page, _push, decide, item = opened
        notice = page.locator("#operation-notice")
        await playwright.async_api.expect(notice).to_be_hidden()
        assert await page.evaluate("window.pageNotices") == []
        async with page.expect_response(_is_check) as rechecked:
            decide.set()
        await (await rechecked.value).finished()
        if status == 201:
            await page.evaluate("async () => (await import('/static/wi_push.js')).recheckPush()")
            await playwright.async_api.expect(notice).to_be_hidden()
            assert await page.evaluate("window.pageNotices") == []
            return
        await playwright.async_api.expect(notice).to_contain_text(text)
        await page.wait_for_function("window.pageNotices.length > 0")
        assert await page.evaluate("window.pageNotices") == [item]
        await page.get_by_role("button", name="操作通知を閉じる").click()
        await page.evaluate("async () => (await import('/static/wi_push.js')).recheckPush()")
        await playwright.async_api.expect(notice).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_unsubscribing_shows_the_item_left_to_web_push(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _open_page_with_undecided_first_item(notification_browser, tmp_path, monkeypatch, 410) as opened:
        page, _push, decide, item = opened
        assert await page.evaluate("window.pageNotices") == []
        await page.get_by_role("button", name="Web Pushを解除").click()
        await playwright.async_api.expect(page.get_by_role("button", name="閉じていても通知する")).to_be_visible()
        decide.set()
        await page.wait_for_function("window.pageNotices.length > 0")
        assert await page.evaluate("window.pageNotices") == [item]
        assert await page.evaluate("window.pageTag")


@pytest.mark.asyncio(loop_scope="session")
async def test_refusal_is_shown_together_with_another_failure(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _open_page_with_undecided_first_item(notification_browser, tmp_path, monkeypatch, 403) as opened:
        page, _push, decide, item = opened
        await page.evaluate("async () => (await import('/static/wi_feedback.js')).setGlobalError('別の操作の失敗')")
        decide.set()
        await page.wait_for_function("window.pageNotices.length > 0")
        assert await page.evaluate("window.pageNotices") == [item]
        notice = page.locator("#operation-notice")
        await playwright.async_api.expect(notice).to_contain_text("HTTP 403）")
        await playwright.async_api.expect(notice).to_contain_text("別の操作の失敗")
        await page.evaluate("async () => (await import('/static/wi_feedback.js')).setGlobalError('後から出た失敗')")
        text = await notice.inner_text()
        assert text.index("届きません") < text.index("後から出た失敗") < text.index("別の操作の失敗")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_check_started_before_subscribing_again_does_not_bring_back_the_refusal(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _open_page_with_undecided_first_item(notification_browser, tmp_path, monkeypatch, 403) as opened:
        page, _push, decide, _item = opened
        decide.set()
        notice = page.locator("#operation-notice")
        await playwright.async_api.expect(notice).to_contain_text("HTTP 403）")
        answered = asyncio.Event()
        release = asyncio.Event()

        async def hold(route: playwright.async_api.Route) -> None:
            if answered.is_set() or '"check":true' not in (route.request.post_data or ""):
                await route.fallback()
                return
            response = await route.fetch()
            answered.set()
            await release.wait()
            await route.fulfill(response=response)

        await page.route("**/api/web-push", hold)
        await page.evaluate("() => { window.checking = import('/static/wi_push.js').then(push => push.recheckPush()); }")
        await answered.wait()
        subscribe = page.get_by_role("button", name="閉じていても通知する")
        await subscribe.click()
        await playwright.async_api.expect(notice).to_contain_text("この端末のWeb Pushを購読し直しました。")
        await playwright.async_api.expect(page.get_by_role("button", name="Web Pushを解除")).to_be_visible()
        # サーバーの知らせによる次の確認が直してしまうため、途中で一度でもボタンが戻ったかを見る。
        # pyfltr: allow-comment(判断の理由)
        await page.locator("#push-subscribe-button").evaluate(
            """button => {
              window.reappeared = false;
              new MutationObserver(() => { window.reappeared ||= !button.hidden; }).observe(button, {attributes: true});
            }"""
        )
        release.set()
        await page.evaluate("window.checking")
        assert not await page.evaluate("window.reappeared")
        await playwright.async_api.expect(subscribe).to_be_hidden()
        await playwright.async_api.expect(notice).not_to_contain_text("HTTP 403")


@pytest.mark.asyncio(loop_scope="session")
async def test_page_that_missed_the_result_learns_it_after_reconnecting(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _open_page_with_undecided_first_item(notification_browser, tmp_path, monkeypatch, 403) as opened:
        page, push, decide, _item = opened
        await page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}))")
        decide.set()
        await asyncio.to_thread(push.notify, "題名", "./")
        assert push.outcomes() == {_OLD_ENDPOINT: 403}
        notice = page.locator("#operation-notice")
        await playwright.async_api.expect(notice).to_be_hidden()
        await page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
        await playwright.async_api.expect(notice).to_contain_text("HTTP 403）")


@pytest.mark.asyncio(loop_scope="session")
async def test_subscribing_again_in_one_tab_clears_the_refusal_in_the_other(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_screen_server(tmp_path, monkeypatch)
    plans = tmp_path / "plans"
    plans.mkdir()
    _write_entries(tmp_path)
    push = web_push.WebPush(web_push.default_directory())
    push.update_subscription(_OLD_ENDPOINT, {"endpoint": _OLD_ENDPOINT, "keys": {}})
    monkeypatch.setattr(web_push, "_send", lambda *_arguments: 403)
    monkeypatch.setattr(web_push, "_SCAN_INTERVAL_SECONDS", 0.2)
    push.notify("題名", "./")
    async with _serve(_browser_app(tmp_path, plans), notification_browser) as (context, page, port):
        await _open_with_old_subscription(context, page, f"http://127.0.0.1:{port}", push.public_key())
        other = await context.new_page()
        await other.add_init_script(_FAKE_PUSH_MANAGER)
        await other.goto(page.url)
        for tab in (page, other):
            await playwright.async_api.expect(tab.locator("#operation-notice")).to_contain_text("届きません")
        await page.evaluate(
            """() => {
              const subscribe = PushManager.prototype.subscribe;
              PushManager.prototype.subscribe = async function (options) {
                await new Promise(resolve => { window.finishSubscribing = resolve; });
                return subscribe.call(this, options);
              };
            }"""
        )
        await page.get_by_role("button", name="閉じていても通知する").click()
        await page.wait_for_function("Boolean(window.finishSubscribing)")
        await other.evaluate("async () => (await import('/static/wi_push.js')).recheckPush()")
        await playwright.async_api.expect(other.locator("#operation-notice")).to_be_hidden()
        await page.evaluate("window.finishSubscribing()")
        await playwright.async_api.expect(page.locator("#operation-notice")).not_to_contain_text("届きません")
        await playwright.async_api.expect(other.get_by_role("button", name="Web Pushを解除")).to_be_visible(timeout=15_000)
        await playwright.async_api.expect(other.get_by_role("button", name="閉じていても通知する")).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(2.0, reason="通知の許可の3つの状態を、スマホの3つの幅で実ブラウザーに描く。")
@pytest.mark.parametrize("answer", ["granted", "denied"])
async def test_phone_toolbar_shows_one_notification_step_at_a_time(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    _isolate_screen_server(tmp_path, monkeypatch)
    plans = tmp_path / "plans"
    plans.mkdir()
    _write_entries(tmp_path)
    async with _serve(_browser_app(tmp_path, plans), notification_browser) as (_context, page, port):
        # headlessのChromiumは、許可を尋ねた状態にならず、常に拒否を返す。 pyfltr: allow-comment(外部制約)
        await page.add_init_script(
            f"""(() => {{
              let permission = 'default';
              Object.defineProperty(Notification, 'permission', {{get: () => permission}});
              Notification.requestPermission = async () => permission = {json.dumps(answer)};
              PushManager.prototype.getSubscription = async () => null;
            }})();"""
        )
        await _observe_screen_requests(page)
        await page.goto(f"http://127.0.0.1:{port}/")
        await _wait_wi_initial_load(page)
        await page.evaluate("import('/static/wi_push.js').then(push => push.recheckPush())")
        enable = page.get_by_role("button", name="通知を有効化")
        subscribe = page.get_by_role("button", name="閉じていても通知する")
        await playwright.async_api.expect(subscribe).to_be_hidden()
        await _expect_phone_toolbar(page, enable)
        await enable.focus()
        await enable.press("Enter")
        await playwright.async_api.expect(enable).to_be_hidden()
        following = subscribe if answer == "granted" else page.get_by_role("button", name="今すぐ同期")
        await playwright.async_api.expect(following).to_be_focused()
        assert await subscribe.is_visible() == (answer == "granted")
        await _expect_phone_toolbar(page, following)


async def _expect_phone_toolbar(page: playwright.async_api.Page, step: playwright.async_api.Locator) -> None:
    async def measure_right(selector: str) -> int:
        return await measure(page.locator(selector), "element => Math.round(element.getBoundingClientRect().right)")

    for width in (320, 390, 430, 1024):
        async with _at_viewport(page, width, 640):
            for button in (step, page.get_by_role("button", name="今すぐ同期"), page.get_by_role("button", name="新規追加")):
                await playwright.async_api.expect(button).to_be_in_viewport(ratio=1)
                await button.click(trial=True)
                box = await measured_box(button)
                assert box is not None and (width == 1024 or min(box["width"], box["height"]) >= 40), (width, box)
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            ends = [await measure_right(selector) for selector in (".ui-command-bar", "#create-button")]
            assert ends[0] == ends[1], f"幅{width}で操作の右端が動いた: {ends}"


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(2.0, reason="準備の失敗を続け、回復した後の購読のボタンまで実ブラウザーで確かめる。")
async def test_setup_is_retried_after_repeated_temporary_failures(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_screen_server(tmp_path, monkeypatch)
    plans = tmp_path / "plans"
    plans.mkdir()
    _write_entries(tmp_path)
    app = _browser_app(tmp_path, plans)
    failing = True

    @app.before_request
    async def fail() -> tuple[str, int] | None:
        return ("", 503) if failing and quart.request.path == "/api/web-push" else None

    async with _serve(app, notification_browser) as (context, page, port):
        base = f"http://127.0.0.1:{port}"
        await context.grant_permissions(["notifications"], origin=base)
        await page.add_init_script(_FAKE_PUSH_MANAGER)
        await page.add_init_script(
            """window.workerListeners = 0;
            const add = ServiceWorkerRegistration.prototype.addEventListener;
            ServiceWorkerRegistration.prototype.addEventListener = function(name, ...rest) {
              if (name === 'updatefound') window.workerListeners += 1;
              return add.call(this, name, ...rest);
            };"""
        )
        await _observe_screen_requests(page)
        await page.goto(base + "/")
        await _wait_wi_initial_load(page)
        # 失敗が続くと次の読み取りまでの待ちが延びるため、画面へ戻った時と同じく数え直させる。 pyfltr: allow-comment(判断の理由)
        recheck = """async () => {
          document.dispatchEvent(new Event('visibilitychange'));
          await (await import('/static/wi_push.js')).recheckPush();
        }"""
        for _ in range(2):
            await page.evaluate(recheck)
        notice = page.locator("#operation-notice")
        await playwright.async_api.expect(notice).to_contain_text("Web Pushを準備できませんでした。")
        failing = False
        await page.evaluate(recheck)
        await playwright.async_api.expect(page.get_by_role("button", name="閉じていても通知する")).to_be_visible()
        await playwright.async_api.expect(notice).to_be_hidden()
        assert await page.evaluate("window.workerListeners") == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_recheck_starts_over_when_the_joined_setup_fails_and_keeps_the_focus(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_screen_server(tmp_path, monkeypatch)
    plans = tmp_path / "plans"
    plans.mkdir()
    _write_entries(tmp_path)
    app = _browser_app(tmp_path, plans)
    joined = asyncio.Event()
    failing = True

    @app.before_request
    async def fail() -> tuple[str, int] | None:
        if not failing or quart.request.path != "/api/web-push":
            return None
        await joined.wait()
        return "", 503

    async with _serve(app, notification_browser) as (context, page, port):
        base = f"http://127.0.0.1:{port}"
        await page.add_init_script(_FAKE_PUSH_MANAGER)
        # 許可の答えを、画面の操作の後に決められるようにする。 pyfltr: allow-comment(判断の理由)
        await page.add_init_script("""
          let permission = 'default';
          Object.defineProperty(Notification, 'permission', {get: () => permission});
          Notification.requestPermission = async () => { permission = 'granted'; window.asked = true; return permission; };
        """)
        await _observe_screen_requests(page)
        await page.goto(base + "/")
        await _wait_wi_initial_load(page)
        await page.locator("#notification-button").click()
        await page.wait_for_function("window.asked")
        await page.locator("#search-input").focus()
        async with page.expect_response(lambda response: response.url.endswith("/api/web-push") and response.status == 503):
            joined.set()
        failing = False
        await playwright.async_api.expect(page.get_by_role("button", name="閉じていても通知する")).to_be_visible()
        await playwright.async_api.expect(page.locator("#search-input")).to_be_focused()
        await context.clear_permissions()
