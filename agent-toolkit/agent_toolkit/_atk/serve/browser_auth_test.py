import asyncio
import contextlib
import functools
import pathlib
import re
import time
import typing
from collections.abc import AsyncGenerator

import playwright.async_api
import pytest

from agent_toolkit._atk import auth_store, config
from agent_toolkit._atk.serve import auth
from agent_toolkit._atk.serve import runtime as serve_runtime
from agent_toolkit._testing.serve_browser_harness_support import _write_entries
from agent_toolkit._testing.serve_browser_layout_support import measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_app,
    _browser_fixture,
    _hold_route,
    _serve,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]


async def _add_authenticator(context: playwright.async_api.BrowserContext, page: playwright.async_api.Page) -> None:
    cdp = await context.new_cdp_session(page)
    await cdp.send("WebAuthn.enable")
    await cdp.send(
        "WebAuthn.addVirtualAuthenticator",
        {
            "options": {
                "protocol": "ctap2",
                "transport": "internal",
                "hasResidentKey": True,
                "hasUserVerification": True,
                "isUserVerified": True,
                "automaticPresenceSimulation": True,
            }
        },
    )


@contextlib.asynccontextmanager
async def _screen(
    tmp_path: pathlib.Path, browser: playwright.async_api.Browser
) -> AsyncGenerator[tuple[playwright.async_api.BrowserContext, playwright.async_api.Page, int]]:
    _write_entries(tmp_path)
    plans = tmp_path / "plans"
    plans.mkdir()
    async with _serve(_browser_app(tmp_path, plans), browser) as (context, page, port):
        await _add_authenticator(context, page)
        yield context, page, port


async def _open_settings(page: playwright.async_api.Page, port: int) -> playwright.async_api.Locator:
    await page.goto(f"http://localhost:{port}/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    card = page.locator("[data-passkeys]")
    if await card.get_attribute("open") is None:
        await card.locator(":scope > summary").click()
    return card


async def _register(card: playwright.async_api.Locator, name: str) -> None:
    await card.get_by_label("新しいパスキーの名前").fill(name)
    await card.get_by_role("button", name="パスキーを登録").click()
    notice = card.page.locator("#operation-notice")
    await playwright.async_api.expect(notice).to_contain_text(f"パスキー「{name}」を登録しました。")


async def _require_login(page: playwright.async_api.Page) -> None:
    await page.goto("about:blank")
    config.save_mutable_settings({"serve_auth": "true"})


async def _other_site(route: playwright.async_api.Route, *, port: int, policy: str) -> None:
    form = f'<form method="post" action="http://localhost:{port}/api/auth/logout"></form>'
    await route.fulfill(
        body=f"{form}<script>document.forms[0].submit()</script>",
        headers={"Content-Type": "text/html", "Referrer-Policy": policy},
    )


async def _reads_the_recovery_command(page: playwright.async_api.Page) -> None:
    command = page.locator("#login-recovery code")
    for height in (320, 240):
        async with _at_viewport(page, 667, height):
            await page.wait_for_function(
                "() => { const area = document.querySelector('.login-page'); return area.scrollHeight >= area.clientHeight"
                " && area.clientHeight === innerHeight; }"
            )
            await page.mouse.move(300, 100)
            if height == 240:
                await page.mouse.wheel(0, -1000)
                await playwright.async_api.expect(command).not_to_be_in_viewport(ratio=1)
            await page.mouse.wheel(0, 1000)
            await playwright.async_api.expect(command).to_be_in_viewport(ratio=1)
    async with _at_viewport(page, 1280, 800):
        await playwright.async_api.expect(command).to_be_in_viewport(ratio=1)
        panel = await measured_box(page.locator(".login-panel"))
        assert panel is not None
        assert abs(panel["y"] * 2 + panel["height"] - 800) < 2 and abs(panel["x"] * 2 + panel["width"] - 1280) < 2


async def _sign_in(page: playwright.async_api.Page) -> None:
    await page.get_by_role("button", name="パスキーでログイン").click()
    await playwright.async_api.expect(page.locator("#entry-list")).to_contain_text("編集対象の本文")


@pytest.mark.cpu_limit(3.0, reason="登録から有効化、ログイン、削除、ログアウトまでを実サーバーとブラウザーで通す。")
@pytest.mark.asyncio(loop_scope="session")
async def test_passkey_is_registered_and_then_required(browser: playwright.async_api.Browser, tmp_path: pathlib.Path) -> None:
    expect = playwright.async_api.expect
    async with _screen(tmp_path, browser) as (context, page, port):
        watching = await context.new_page()
        await watching.goto(f"http://localhost:{port}/")
        await expect(watching.locator("#connection-status")).to_have_attribute("data-connected", "true")

        card = await _open_settings(page, port)
        await expect(card).to_contain_text("登録はありません")
        await expect(card.locator(":scope > summary")).not_to_contain_text("0件")
        setting = page.locator('[data-setting="serve_auth"]')
        await setting.locator(":scope > summary").click()
        value = setting.get_by_label("browser-test", exact=True)
        await value.select_option("true")
        await setting.get_by_role("button", name="保存", exact=True).click()
        await expect(setting.get_by_role("alert")).to_contain_text("パスキーが1つも登録されていない")

        await _register(card, "自宅のノートPC")
        await expect(card.get_by_role("listitem")).to_contain_text("自宅のノートPC")
        await expect(card.locator(":scope > summary")).to_contain_text("1件")
        await expect(setting.get_by_role("alert").filter(has_text="登録されていない")).to_have_count(0)
        await setting.get_by_role("button", name="保存", exact=True).click()
        dialog = page.get_by_role("dialog", name="serve_authを有効にする確認")
        await expect(dialog).to_contain_text("自宅のノートPC")
        assert not auth_store.enabled()
        await dialog.get_by_role("button", name="有効にする").click()

        await expect(page.get_by_role("button", name="パスキーでログイン")).to_be_visible()
        assert auth_store.enabled()
        await watching.reload()
        await expect(watching.get_by_role("button", name="パスキーでログイン")).to_be_visible()

        await page.goto(f"http://localhost:{port}/")
        await _sign_in(page)
        [cookie] = [item for item in await context.cookies() if item.get("name", "").startswith("atk_serve_")]
        assert cookie.get("httpOnly") is True and cookie.get("sameSite") == "Lax"
        await watching.reload()
        await expect(watching.locator("#connection-status")).to_have_attribute("data-connected", "true")

        card = await _open_settings(page, port)
        await expect(card.get_by_role("listitem")).to_contain_text("ログイン中")
        with auth_store.editing() as record:
            for session in record["sessions"]:
                session["authenticated_at"] -= 3600
        await card.get_by_role("button", name="自宅のノートPCを削除").click()
        await page.get_by_role("dialog").get_by_role("button", name="パスキーを削除").click()
        failure = card.get_by_role("listitem").get_by_role("alert")
        await expect(failure).to_contain_text("最後のパスキーを削除できない。先に")
        await expect(card.get_by_role("button", name="自宅のノートPCを削除")).to_be_focused()
        latest = auth_store.load()
        assert latest is not None
        assert [time.time() - item["authenticated_at"] < 60 for item in latest["sessions"]] == [True]

        assert await page.evaluate("caches.keys()") == ["atk-kept:/"]
        await card.get_by_role("button", name="ログアウト").click()
        await expect(page.get_by_role("button", name="パスキーでログイン")).to_be_visible()
        await expect(watching.get_by_role("button", name="パスキーでログイン")).to_be_visible(timeout=30_000)
        assert await page.evaluate("caches.keys()") == []


@pytest.mark.cpu_limit(2.0, reason="登録から、ログインし直しの後の応答までを実サーバーとブラウザーで通す。")
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(("method", "path", "body"), [("GET", "/api/repos", None), ("POST", "/api/timings", '{"records": []}')])
async def test_signing_in_again_keeps_the_screen_while_a_request_is_on_its_way(
    browser: playwright.async_api.Browser,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: str | None,
) -> None:
    arrived, signed_in_again = asyncio.Event(), asyncio.Event()
    handle = auth.Gate.__call__

    async def delayed(gate: auth.Gate, scope: dict[str, typing.Any], receive: typing.Any, send: typing.Any) -> None:
        if (b"x-on-its-way", b"1") in scope.get("headers", ()):
            arrived.set()
            await signed_in_again.wait()
        await handle(gate, scope, receive, send)
        if scope.get("path") == auth.LOGIN_PATH and arrived.is_set():
            signed_in_again.set()

    monkeypatch.setattr(auth.Gate, "__call__", delayed)
    async with _screen(tmp_path, browser) as (_context, page, port):
        await _register(await _open_settings(page, port), "端末")
        await _require_login(page)
        await page.goto(f"http://localhost:{port}/")
        await _sign_in(page)
        card = await _open_settings(page, port)
        with auth_store.editing() as record:
            for session in record["sessions"]:
                session["authenticated_at"] -= 3600
        await page.evaluate(
            "([path, init]) => { window.sent = fetch(path, init).then(response => response.ok); }",
            [path, {"method": method, "body": body, "headers": {"Content-Type": "application/json", "X-On-Its-Way": "1"}}],
        )
        await arrived.wait()
        await card.get_by_role("button", name="端末を削除").click()
        await page.get_by_role("dialog").get_by_role("button", name="パスキーを削除").click()
        await signed_in_again.wait()
        assert await page.evaluate("window.sent") is True
        await playwright.async_api.expect(card.get_by_role("listitem").get_by_role("alert")).to_contain_text("最後のパスキー")


@pytest.mark.cpu_limit(1.5, reason="有効化の前後で画面を開いたまま、更新通知が断られるまでを実サーバーとブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_open_screen_moves_to_login_when_enabled_elsewhere(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 変更の通知が購読より先に届いた時は、次の生存の合図で気付く。 pyfltr: allow-comment(判断の理由)
    monkeypatch.setattr(serve_runtime, "SSE_HEARTBEAT_SEC", 0.2)
    async with _screen(tmp_path, browser) as (_context, page, port):
        card = await _open_settings(page, port)
        await _register(card, "端末")
        await page.goto(f"http://localhost:{port}/")
        await playwright.async_api.expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
        config.save_mutable_settings({"serve_auth": "true"})
        await playwright.async_api.expect(page.get_by_role("button", name="パスキーでログイン")).to_be_visible(timeout=20000)


@pytest.mark.cpu_limit(1.5, reason="設定・ログイン・セッションの3画面を実サーバーとブラウザーで開く。")
@pytest.mark.asyncio(loop_scope="session")
async def test_address_url_points_to_localhost(browser: playwright.async_api.Browser, tmp_path: pathlib.Path) -> None:
    expect = playwright.async_api.expect
    async with _screen(tmp_path, browser) as (_context, page, port):
        card = await _open_settings(page, port)
        await _register(card, "端末")
        await _require_login(page)
        await page.goto(f"http://127.0.0.1:{port}/sessions")
        await expect(page.get_by_role("button", name="パスキーでログイン")).to_be_hidden()
        link = page.get_by_role("link", name=f"http://localhost:{port}/sessions")
        await expect(link).to_be_focused()
        await link.press("Enter")
        await page.get_by_role("button", name="パスキーでログイン").click()
        await expect(page).to_have_url(re.compile(r"^http://localhost:\d+/sessions"))
        await expect(page.locator(".login-page")).to_have_count(0)


@pytest.mark.cpu_limit(2.0, reason="暗号化した通信に重ねたログインを実サーバーとブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_login_works_over_encrypted_transport(browser: playwright.async_api.Browser, tmp_path: pathlib.Path) -> None:
    async with _screen(tmp_path, browser) as (_context, page, port):
        card = await _open_settings(page, port)
        await _register(card, "端末")
        await _require_login(page)
        await page.goto(f"http://localhost:{port}/")
        await _sign_in(page)
        status = typing.cast(int, await page.evaluate("fetch('/api/repos').then(response => response.status)"))
        assert status == 200
        policy = await page.evaluate("fetch('/').then(response => response.headers.get('content-security-policy'))")
        assert policy == "frame-ancestors 'none'"
        for policy in ("strict-origin-when-cross-origin", "no-referrer"):
            await page.route("http://other.test/", functools.partial(_other_site, port=port, policy=policy))
            async with page.expect_response(f"http://localhost:{port}/api/auth/logout") as refused:
                await page.goto("http://other.test/")
            assert (await refused.value).status == 403
            await page.unroute("http://other.test/")
        await page.goto(f"http://localhost:{port}/")
        await playwright.async_api.expect(page.locator("#entry-list")).to_contain_text("編集対象の本文")


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="2つの幅で削除と登録の失敗を実サーバーとブラウザーで描く。")
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("size", [(1280, 800), (320, 640)])
async def test_failures_are_readable_where_the_action_was(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, size: tuple[int, int]
) -> None:
    expect = playwright.async_api.expect
    with auth_store.editing() as record:
        record["passkeys"].extend(
            {
                "id": f"x{index}",
                "credential": "",
                "rp_id": "atk-serve.example.com",
                "name": f"端末{index}" + "長い名前" * 14,
                "created_at": time.time(),
                "last_used_at": None,
                "sign_count": 0,
                "transports": [],
            }
            for index in range(6)
        )
    async with _screen(tmp_path, browser) as (_context, page, port):
        await page.set_viewport_size({"width": size[0], "height": size[1]})
        await page.goto(f"http://127.0.0.1:{port}/settings")
        await expect(page.locator('[data-setting="serve_auth"]')).to_have_count(1)
        if size[0] < 600:
            await page.locator("#settings-group-picker").select_option(label="atk serve")
        else:
            await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
        card = page.locator("[data-passkeys]")
        await card.locator(":scope > summary").click()
        first = card.get_by_role("listitem").first
        control = first.get_by_role("button", name="を削除")
        name = await measured_box(first.locator("strong"))
        box = await measured_box(control)
        assert name is not None and box is not None
        assert box["x"] >= name["x"] + name["width"], "削除が名前の下の行へ落ちている"
        await page.route("**/api/auth/passkeys/*/delete", lambda route: route.abort())
        await control.click()
        await page.get_by_role("dialog").get_by_role("button", name="パスキーを削除").click()
        failure = first.get_by_role("alert")
        await expect(failure).to_contain_text("接続できませんでした")
        await expect(failure).to_be_in_viewport(ratio=1)
        await page.unroute("**/api/auth/passkeys/*/delete")
        await first.get_by_role("button", name="を削除").click()
        await page.get_by_role("dialog").get_by_role("button", name="パスキーを削除").click()
        await expect(page.get_by_text("を削除しました。")).to_be_in_viewport(ratio=1)
        await expect(card.get_by_role("listitem")).to_have_count(5)

        await page.goto(f"http://localhost:{port}/settings")
        if size[0] < 600:
            await page.locator("#settings-group-picker").select_option(label="atk serve")
        else:
            await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
        await card.locator(":scope > summary").click()
        await page.route("**/api/auth/passkeys/options", lambda route: route.abort())
        await card.get_by_label("新しいパスキーの名前").fill("端末")
        await card.get_by_role("button", name="パスキーを登録").click()
        failure = card.locator("form").get_by_role("alert")
        await expect(failure).to_be_in_viewport(ratio=1)
        text = await measured_box(failure)
        form = await measured_box(card.locator("form"))
        assert text is not None and form is not None
        if size[0] < 600:
            assert text["width"] > form["width"] * 0.8 and abs(text["x"] - form["x"]) < 2


@pytest.mark.plain_transport("Service Workerを使えないhttpのアドレスで開く。暗号化すると、画面の代わりに案内が出る")
@pytest.mark.asyncio(loop_scope="session")
async def test_other_address_shows_the_registered_host(browser: playwright.async_api.Browser, tmp_path: pathlib.Path) -> None:
    async with _screen(tmp_path, browser) as (_context, page, port):
        card = await _open_settings(page, port)
        await _register(card, "端末")
        await _require_login(page)

        async def respond(route: playwright.async_api.Route) -> None:
            path = route.request.url.split("192.0.2.1", 1)[1]
            await route.fulfill(response=await route.fetch(url=f"http://127.0.0.1:{port}{path}"))

        await page.route("http://192.0.2.1/**", respond)
        await page.goto("http://192.0.2.1/")
        await playwright.async_api.expect(page.locator("#login-guide")).to_contain_text("登録した時のホスト名（localhost）")
        await playwright.async_api.expect(page.locator("#login-recovery")).to_be_visible()
        await _reads_the_recovery_command(page)


@routed_responses
@pytest.mark.cpu_limit(1.5, reason="登録とログインの失敗を実サーバーとブラウザーで通す。")
@pytest.mark.asyncio(loop_scope="session")
async def test_failed_login_guidance_is_readable_on_a_low_screen(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path
) -> None:
    async with _screen(tmp_path, browser) as (_context, page, port):
        card = await _open_settings(page, port)
        await _register(card, "端末")
        await _require_login(page)
        await page.route("**/api/auth/login/**", lambda route: route.abort())
        await page.goto(f"http://localhost:{port}/")
        await page.get_by_role("button", name="パスキーでログイン").click()
        await playwright.async_api.expect(page.locator("#login-recovery")).to_be_visible()
        await _reads_the_recovery_command(page)


@routed_responses
@pytest.mark.cpu_limit(1.5, reason="登録からログインまでを実サーバーとブラウザーで通す。")
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
async def test_login_button_accepts_presses_only_after_scripts_load(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, motion: typing.Literal["no-preference", "reduce"]
) -> None:
    async with _screen(tmp_path, browser) as (_context, page, port):
        card = await _open_settings(page, port)
        await _register(card, "端末")
        await _require_login(page)
        await page.emulate_media(reduced_motion=motion)
        started, release = asyncio.Event(), asyncio.Event()
        await page.route("**/static/passkey.js", functools.partial(_hold_route, started=started, release=release))
        await page.goto(f"http://localhost:{port}/", wait_until="commit")
        await started.wait()
        button = page.locator("#login-button")
        await playwright.async_api.expect(button).to_have_css("opacity", "0.55")
        waiting = await measured_box(button)
        assert await button.evaluate("node => (node.focus(), document.activeElement !== node)")
        release.set()
        await playwright.async_api.expect(button).to_be_focused()
        await playwright.async_api.expect(button).to_have_css("opacity", "1")
        assert await measured_box(button) == waiting
        await _sign_in(page)


@routed_responses
@pytest.mark.cpu_limit(1.5, reason="読み込みの失敗か遅れと、その後の操作を実サーバーとブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("script", ["login.js", "passkey.js"])
async def test_login_explains_scripts_that_failed_to_load(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, script: str
) -> None:
    expect = playwright.async_api.expect
    async with _screen(tmp_path, browser) as (_context, page, port):
        card = await _open_settings(page, port)
        await _register(card, "端末")
        await _require_login(page)
        await page.route(f"**/static/{script}", lambda route: route.abort())
        await page.goto(f"http://localhost:{port}/sessions?q=1")
        await expect(page.get_by_role("alert").filter(has_text="部品を読み込めませんでした")).to_be_visible()
        await expect(page.locator("#login-button")).to_be_hidden()
        await page.unroute(f"**/static/{script}")
        await page.get_by_role("link", name="画面を読み直してください").click()
        await expect(page.locator("#login-button")).to_be_focused()
        await expect(page).to_have_url(f"http://localhost:{port}/sessions?q=1")
