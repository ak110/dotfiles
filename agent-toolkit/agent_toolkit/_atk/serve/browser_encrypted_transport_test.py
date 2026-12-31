import asyncio
import base64
import contextlib
import json
import pathlib
import socket
from collections.abc import AsyncGenerator
from typing import Any

import playwright.async_api
import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_browser_harness_support import _write_entries
from agent_toolkit._testing.serve_browser_support import (
    _browser_app,
    _isolate_screen_server,
    _observe_screen_requests,
    _shown_notifications,
    _wait_async_condition,
    _wait_for_server,
    _wait_screen_requests_consumed,
    _wait_wi_initial_load,
)
from agent_toolkit._testing.serve_browser_wi_support import _open_detail_more_if_needed
from agent_toolkit._testing.serve_support import _bind_target, _held_port

pytestmark = [pytest.mark.browser]

_MARKER = "暗号化経路の目印"
_TRANSPORT_WORKER = "/__transport/sw.js"
_PUSH_WORKER = "/wi-push-worker.js"
_ENDPOINT = "https://fcm.googleapis.com/fcm/send/fixture"
_RECEIVER_PUBLIC = (
    ec.generate_private_key(ec.SECP256R1())
    .public_key()
    .public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
)
_SUBSCRIPTION = json.dumps(
    {
        "endpoint": _ENDPOINT,
        "keys": {
            "p256dh": base64.urlsafe_b64encode(_RECEIVER_PUBLIC).decode().rstrip("="),
            "auth": base64.urlsafe_b64encode(bytes(16)).decode().rstrip("="),
        },
    }
)
_FAKE_PUSH = f"""(() => {{
  let subscription;
  PushManager.prototype.getSubscription = async () => subscription;
  PushManager.prototype.subscribe = async () => subscription = {{
    endpoint: {json.dumps(_ENDPOINT)}, toJSON: () => ({_SUBSCRIPTION})
  }};
}})();"""


_OBSERVE_SHARED_WORKER = """(() => {
  Object.defineProperty(Navigator.prototype, 'locks', {get: () => undefined});
  window.__workerSubscribed = {};
  window.__workerUnsupported = false;
  const NativeSharedWorker = window.SharedWorker;
  window.SharedWorker = class extends NativeSharedWorker {
    constructor(...args) {
      super(...args);
      this.port.addEventListener('message', ({data}) => {
        if (data?.[0] === 'unsupported') window.__workerUnsupported = true;
        const kind = data?.[0] === 'available' ? data[1] : /^(\\w+)\\.subscribed$/.exec(data?.[0])?.[1];
        if (kind) window.__workerSubscribed[kind] = (window.__workerSubscribed[kind] || 0) + 1;
      });
    }
  };
})();"""


_RECORD_RELAYED_STREAMS = f"""(() => {{
  const NativeEventSource = window.EventSource;
  window.EventSource = class extends NativeEventSource {{
    constructor(...args) {{
      const script = navigator.serviceWorker.controller?.scriptURL;
      const relayed = script && new URL(script).pathname === {json.dumps(_TRANSPORT_WORKER)};
      const encrypted = JSON.parse(document.getElementById('serve-bootstrap').textContent).encrypted_transport;
      if (relayed && !encrypted) sessionStorage.setItem('relayedStream', args[0]);
      super(...args);
    }}
  }};
  const unregister = ServiceWorkerRegistration.prototype.unregister;
  ServiceWorkerRegistration.prototype.unregister = async function() {{
    await new Promise(resolve => setTimeout(resolve, 300));
    return unregister.call(this);
  }};
}})();"""


# 古いService Workerを止める途中に要求が届くと、Chromiumは新しい方を待たせたままにする。
# pyfltr: allow-comment(外部制約)
_REQUEST_WHILE_SWITCHING = f"""(() => {{
  const register = ServiceWorkerContainer.prototype.register;
  ServiceWorkerContainer.prototype.register = async function(...args) {{
    const registration = await register.apply(this, args);
    const worker = registration.installing;
    if (worker && new URL(worker.scriptURL).pathname === {json.dumps(_TRANSPORT_WORKER)}) {{
      worker.addEventListener('statechange', async () => {{
        if (worker.state !== 'installed') return;
        sessionStorage.setItem('requestedWhileSwitching', 'true');
        for (let i = 0; i < 4; i++) {{
          void fetch('/favicon.ico').catch(() => {{}});
          await new Promise(resolve => setTimeout(resolve, 3));
        }}
      }});
    }}
    return registration;
  }};
}})();"""


class _OuterRecorder:
    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.requests: list[tuple[str, str]] = []
        self.data = bytearray()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.inner(scope, receive, send)
            return
        self.requests.append((scope["method"], scope["path"] + "?" + scope["query_string"].decode("latin-1")))
        for name, value in scope["headers"]:
            self.data += bytes(name) + b": " + bytes(value) + b"\n"

        async def recording_receive() -> dict[str, Any]:
            message = await receive()
            self.data += message.get("body", b"")
            return message

        async def recording_send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                for name, value in message.get("headers", []):
                    self.data += bytes(name) + b": " + bytes(value) + b"\n"
            elif message["type"] == "http.response.body":
                self.data += message.get("body", b"")
            await send(message)

        await self.inner(scope, recording_receive, recording_send)


def _app(tmp_path: pathlib.Path, *, encrypted: bool) -> tuple[Any, _OuterRecorder]:
    plans = tmp_path / "plans"
    plans.mkdir(exist_ok=True)
    app = _browser_app(tmp_path, plans, encrypted_transport=encrypted)
    recorder = _OuterRecorder(app.asgi_app)
    app.asgi_app = recorder
    return app, recorder


@contextlib.asynccontextmanager
async def _running(app: Any, held: socket.socket, port: int) -> AsyncGenerator[None]:
    shutdown = asyncio.Event()

    async def trigger() -> None:
        await shutdown.wait()

    task = asyncio.create_task(app.run_task(_bind_target(held), shutdown_trigger=trigger))
    try:
        await _wait_for_server(port)
        yield
    finally:
        app.config["SERVE_STATE"].request_shutdown()
        shutdown.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _worker_scripts(page: playwright.async_api.Page) -> list[str]:
    return await page.evaluate(
        "async () => (await navigator.serviceWorker.getRegistrations())"
        ".map(r => new URL((r.active || r.waiting || r.installing).scriptURL).pathname)"
    )


async def _wait_controlled_by(page: playwright.async_api.Page, script: str) -> None:
    await page.wait_for_function(
        "script => navigator.serviceWorker.controller &&"
        " new URL(navigator.serviceWorker.controller.scriptURL).pathname === script",
        arg=script,
        timeout=15000,
    )


def _write_marker(root: pathlib.Path, name: str = "marker.md") -> None:
    wi_entry_files.entry_path(root, name).write_text(
        f"---\nstate: inbox\ntype: awi\ntarget_repo: example/repo\nsource: browser\n---\n\n# {_MARKER}\n",
        encoding="utf-8",
    )


async def _wait_marker(page: playwright.async_api.Page) -> None:
    await page.wait_for_function("() => window.__screenRequests?.completed['/api/entries'] > 0")
    await _wait_wi_initial_load(page)
    await playwright.async_api.expect(page.locator("#entry-list")).to_contain_text(_MARKER)


def _assert_marker_hidden(recorder: _OuterRecorder) -> None:
    assert _MARKER.encode() not in bytes(recorder.data)
    plain = [request for request in recorder.requests if request[1].startswith("/api/")]
    assert plain == [], f"暗号化されずに届いた要求: {plain}"


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(2.0, reason="暗号化した通信で3画面の更新通知を2経路で受け取り、外側の送受信を調べる。")
async def test_encrypted_screens_and_updates_hide_contents(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path
) -> None:
    _write_entries(tmp_path)
    _write_marker(tmp_path)
    app, recorder = _app(tmp_path, encrypted=True)
    with _held_port() as (held, port):
        base = f"http://127.0.0.1:{port}"
        expect = playwright.async_api.expect
        async with _running(app, held, port):
            context = await browser.new_context(timezone_id="Asia/Tokyo")
            try:
                page = await context.new_page()
                await _observe_screen_requests(page)
                await page.goto(base + "/")
                await _wait_controlled_by(page, _TRANSPORT_WORKER)
                await _wait_marker(page)

                await page.locator('.entry-select[data-key="marker.md"]').click()
                async with page.expect_response("**/api/entries/hold") as held:
                    await _open_detail_more_if_needed(page, "#hold-button")
                    await page.locator("#detail-dialog #hold-button").click()
                assert (await held.value).ok
                entry = wi_entry_files.entry_path(tmp_path, "marker.md")
                assert "state: hold" in entry.read_text(encoding="utf-8")
                await page.keyboard.press("Escape")

                wi_entry_files.write_uwi(tmp_path, "20261211-000000-001.md", state="inbox")
                app.config["SERVE_STATE"].publish()
                await expect(page.locator('.entry-select[data-key="20261211-000000-001.md"]')).to_be_visible()
                for screen, kind in (("/plans", "plans"), ("/sessions", "sessions")):
                    await page.goto(base + screen)
                    await _wait_screen_requests_consumed(page, (kind,))

                await page.close()
                shared = await context.new_page()
                await _observe_screen_requests(shared)
                await shared.add_init_script(_OBSERVE_SHARED_WORKER)
                for screen, kind in (("/plans", "plans"), ("/sessions", "sessions"), ("/", "wi")):
                    await shared.goto(base + screen)
                    await _wait_controlled_by(shared, _TRANSPORT_WORKER)
                    await shared.wait_for_function("kind => window.__workerSubscribed[kind] > 0", arg=kind)
                    assert await shared.evaluate("window.__workerUnsupported") is False
                await _wait_marker(shared)
                wi_entry_files.write_uwi(tmp_path, "20261211-000000-002.md", state="inbox")
                app.config["SERVE_STATE"].publish()
                await expect(shared.locator('.entry-select[data-key="20261211-000000-002.md"]')).to_be_visible()
            finally:
                await context.close()
        _assert_marker_hidden(recorder)
        assert ("POST", "/__transport?") in recorder.requests


async def _subscribe_and_receive(
    context: playwright.async_api.BrowserContext, page: playwright.async_api.Page, base: str, worker: str, title: str
) -> str:
    subscribe = page.get_by_role("button", name="閉じていても通知する")
    await playwright.async_api.expect(subscribe).to_be_visible()
    async with page.expect_response(
        lambda response: "/api/web-push" in response.url and response.request.method == "POST"
    ) as pending:
        await subscribe.click()
    assert await (await pending.value).json() == {"subscribed": True}
    assert await _worker_scripts(page) == [worker]
    cdp = await context.new_cdp_session(page)
    registered: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    def on_update(event: dict[str, Any]) -> None:
        for registration in event["registrations"]:
            if registration["scopeURL"] == base + "/" and not registration["isDeleted"] and not registered.done():
                registered.set_result(registration["registrationId"])

    cdp.on("ServiceWorker.workerRegistrationUpdated", on_update)
    await cdp.send("ServiceWorker.enable")
    registration_id = await registered
    url = "./?filename=" + title
    [active] = [item for item in context.service_workers if item.url == base + worker]
    async with _shown_notifications(active):
        await cdp.send(
            "ServiceWorker.deliverPushMessage",
            {
                "origin": base,
                "registrationId": registration_id,
                "data": json.dumps({"title": title, "body": "", "url": url}),
            },
        )
    assert await page.evaluate(
        """async title => {
          const registration = await navigator.serviceWorker.getRegistration();
          return (await registration.getNotifications()).some(notice => notice.title === title);
        }""",
        title,
    )
    await cdp.detach()
    return registration_id


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(2.0, reason="実ブラウザーで暗号化の有効・無効を往復し、Service Workerの置き換えと通知を確かめる。")
@pytest.mark.parametrize("start_encrypted", [False, True])
async def test_switching_keeps_screen_and_web_push(
    notification_browser: playwright.async_api.Browser,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    start_encrypted: bool,
) -> None:
    _isolate_screen_server(tmp_path, monkeypatch)
    _write_entries(tmp_path)
    _write_marker(tmp_path)

    def receive(_session: Any, _request: Any, **_kwargs: Any) -> requests.Response:
        response = requests.Response()
        response.status_code = 201
        return response

    monkeypatch.setattr(requests.Session, "send", receive)
    with _held_port() as (held, port):
        base = f"http://127.0.0.1:{port}"
        context = await notification_browser.new_context(timezone_id="Asia/Tokyo")
        try:
            await context.grant_permissions(["notifications"], origin=base)
            await context.add_init_script(_FAKE_PUSH)
            registration_ids = []
            for step, encrypted in enumerate((start_encrypted, not start_encrypted)):
                app, recorder = _app(tmp_path, encrypted=encrypted)
                async with _running(app, held, port):
                    page = await context.new_page()
                    await _observe_screen_requests(page)
                    await page.add_init_script(_RECORD_RELAYED_STREAMS)
                    if step and encrypted:
                        await page.add_init_script(_REQUEST_WHILE_SWITCHING)
                    await page.goto(base + "/")
                    worker = _TRANSPORT_WORKER if encrypted else _PUSH_WORKER
                    if encrypted:
                        # 控えから開いた画面は、断られるまで暗号化の有効化に気付けない。断られた後の要求を確かめる。
                        # pyfltr: allow-comment(判断の理由)
                        await _wait_controlled_by(page, worker)
                        recorder.requests.clear()
                    await _wait_marker(page)
                    await _wait_async_condition(
                        page,
                        """async ([script, controlled]) => {
                          const registrations = await navigator.serviceWorker.getRegistrations();
                          return registrations.length === 1 &&
                            new URL(registrations[0].active?.scriptURL ?? location.href).pathname === script &&
                            Boolean(navigator.serviceWorker.controller) === controlled;
                        }""",
                        arg=[worker, encrypted],
                    )
                    if not encrypted:
                        assert await page.evaluate("sessionStorage.getItem('relayedStream')") is None
                    if step and encrypted:
                        assert await page.evaluate("sessionStorage.getItem('requestedWhileSwitching')") == "true"
                    registration_ids.append(await _subscribe_and_receive(context, page, base, worker, f"通知{step}"))
                    await page.close()
                if encrypted:
                    _assert_marker_hidden(recorder)
                elif step:
                    assert ("POST", "/__transport?") in recorder.requests
            if not start_encrypted:
                assert registration_ids[0] == registration_ids[1], "購読を持つ登録が、暗号化を有効にした時に作り直された"
        finally:
            await context.close()


@pytest.mark.asyncio(loop_scope="session")
async def test_shutdown_returns_an_encrypted_service_unavailable(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path
) -> None:
    _write_entries(tmp_path)
    app, recorder = _app(tmp_path, encrypted=True)
    entered = asyncio.Event()

    @app.get("/pending-read")
    async def pending() -> str:
        entered.set()
        await asyncio.Event().wait()
        return ""

    with _held_port() as (held, port):
        async with _running(app, held, port):
            context = await browser.new_context()
            try:
                page = await context.new_page()
                await _observe_screen_requests(page)
                await page.goto(f"http://127.0.0.1:{port}/")
                await _wait_controlled_by(page, _TRANSPORT_WORKER)
                await _wait_wi_initial_load(page)
                worker = context.service_workers[0]
                await worker.evaluate("""() => {
                  self.transportWarnings = [];
                  const warn = console.warn;
                  console.warn = (...args) => { self.transportWarnings.push(args.map(String)); warn(...args); };
                }""")
                response = asyncio.create_task(
                    page.evaluate("fetch('/pending-read').then(async r => [r.status, await r.json()])")
                )
                await entered.wait()
                app.config["SERVE_STATE"].request_shutdown()
                status, body = await response
                assert status == 503 and body["code"] == "shutdown" and "停止処理中" in body["error"]
                assert "transport: HTTP 503" not in str(await worker.evaluate("self.transportWarnings"))
                assert "停止処理中".encode() not in recorder.data
            finally:
                await context.close()


_CHANGE_SUBSCRIPTION = f"""async () => {{
  const keys = [];
  PushManager.prototype.subscribe = async options => {{
    keys.push(Boolean(options.applicationServerKey));
    return {{endpoint: {json.dumps(_ENDPOINT)}, toJSON: () => ({_SUBSCRIPTION})}};
  }};
  const event = new ExtendableEvent('pushsubscriptionchange');
  let handled;
  event.waitUntil = promise => {{ handled = promise; }};
  self.dispatchEvent(event);
  await handled;
  return keys;
}}"""


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(1.0, reason="実ブラウザーでService Workerへ購読の更新を渡し、サーバーへの登録を確かめる。")
@pytest.mark.parametrize("encrypted", [False, True])
async def test_changed_subscription_is_registered_without_screen(
    notification_browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, encrypted: bool
) -> None:
    _isolate_screen_server(tmp_path, monkeypatch)
    _write_entries(tmp_path)
    app, recorder = _app(tmp_path, encrypted=encrypted)
    worker_script = _TRANSPORT_WORKER if encrypted else _PUSH_WORKER
    check = """async endpoint => {
      const response = await fetch('/api/web-push', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({endpoint, check: true})
      });
      return (await response.json()).subscribed;
    }"""
    with _held_port() as (held, port):
        base = f"http://127.0.0.1:{port}"
        async with _running(app, held, port):
            context = await notification_browser.new_context()
            try:
                await context.grant_permissions(["notifications"], origin=base)
                page = await context.new_page()
                await _observe_screen_requests(page)
                await page.goto(base + "/")
                if encrypted:
                    await _wait_controlled_by(page, worker_script)
                await _wait_wi_initial_load(page)
                await _wait_async_condition(
                    page,
                    """async script => (await navigator.serviceWorker.getRegistrations()).some(
                      registration => new URL(registration.active?.scriptURL ?? location.href).pathname === script)""",
                    arg=worker_script,
                )
                assert await page.evaluate(check, _ENDPOINT) is False
                [worker] = [item for item in context.service_workers if item.url == base + worker_script]

                assert await worker.evaluate(_CHANGE_SUBSCRIPTION) == [True]

                assert await page.evaluate(check, _ENDPOINT) is True
            finally:
                await context.close()
    if encrypted:
        plain = [request for request in recorder.requests if request[1].startswith("/api/")]
        assert plain == [], f"暗号化されずに届いた要求: {plain}"
    else:
        assert ("GET", "/api/web-push?") in recorder.requests
        assert ("POST", "/api/web-push?") in recorder.requests
