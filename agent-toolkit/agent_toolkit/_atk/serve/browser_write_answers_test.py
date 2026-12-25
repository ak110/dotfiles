from __future__ import annotations

import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk import glatasks
from agent_toolkit._atk.serve.browser_process_loop_intervene_test import _steady_status
from agent_toolkit._atk.serve.browser_process_loop_test import _app, _write_orchestrators
from agent_toolkit._atk.serve.browser_settings_test import _open_setting, isolate_observation_refresh  # noqa: F401
from agent_toolkit._testing.message_box_support import FakeBox
from agent_toolkit._testing.serve_browser_harness_support import _screen_harness_fixture, _ScreenHarness  # noqa: F401
from agent_toolkit._testing.serve_browser_support import _browser_fixture, _serve  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect
_LOGIN = "ログインが必要です。別のタブでこの画面を開いてログインすると続けられます。"


async def _press_through_failures(
    page: playwright.async_api.Page,
    url: str,
    button: playwright.async_api.Locator,
    result: playwright.async_api.Locator,
    action: str,
    confirm: str = "",
) -> None:
    async def expired(route: playwright.async_api.Route) -> None:
        await route.fulfill(status=401, json={"error": _LOGIN})

    async def lost(route: playwright.async_api.Route) -> None:
        await route.abort()

    for answer, message in ((expired, _LOGIN), (lost, f"{action}たか確かめられません。")):
        await page.route(url, answer, times=1)
        await button.click()
        if confirm:
            await page.locator("#confirm-dialog").get_by_role("button", name=confirm).click()
        await _expect(result).to_contain_text(message)
        await _expect(result).to_contain_text("もう一度" if answer is lost else "ログインすると続けられます")
        await _expect(result).not_to_contain_text("fetch")
        await _expect(result).to_be_in_viewport(ratio=1)
        await _expect(button).not_to_have_attribute("aria-busy", "true")
        await _expect(button).to_be_enabled()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_process_loop_buttons_explain_a_refusal_and_a_lost_answer(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    FakeBox().install(monkeypatch)
    monkeypatch.setattr(glatasks, "configured_settings", lambda: ("https://tasks.example.com", "AI依頼"))

    async def directives(route: playwright.async_api.Route) -> None:
        kept = [{"id": f"msg-9-x-{number}", "text": "残す指示", "at": 1} for number in range(1, 13)]
        await route.fulfill(json={"state": "ok", "kept": kept, "lane_reason_state": "none"})

    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.route("**/api/process-loop/directives*", directives)
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-intervene-button").click()
        await _press_through_failures(
            page,
            "**/api/process-loop/glatasks",
            page.locator("#process-loop-glatasks-button"),
            page.locator("#process-loop-glatasks-result"),
            "取り込みを始められ",
        )
        text = page.locator("#process-loop-intervene-text")
        submit = page.locator("#process-loop-tell-submit")
        result = page.locator("#process-loop-intervene-result")
        await text.fill("残る依頼文")
        await _press_through_failures(page, "**/api/process-loop/tell", submit, result, "伝言を送れ")
        await _expect(text).to_have_value("残る依頼文")
        await submit.click()
        await _expect(result).to_contain_text("伝言msg-1-browser-1を送りました")

        async def lost(route: playwright.async_api.Route) -> None:
            await route.abort()

        await page.route("**/api/process-loop/tell/msg-1-browser-1", lost)
        check = result.get_by_role("button", name="配達を確認")
        await check.click()
        await _expect(result).to_contain_text("から応答がありませんでした。もう一度押してください。", timeout=15_000)
        await _expect(result).not_to_contain_text("fetch")
        await _expect(check).not_to_have_attribute("aria-busy", "true")

        await page.locator("#process-loop-directives-button").click()
        await _press_through_failures(
            page,
            "**/api/process-loop/tell/*/release",
            page.get_by_role("button", name="解除: msg-9-x-12"),
            page.locator("#process-loop-directives-result"),
            "指示 msg-9-x-12 の解除を送れ",
            confirm="解除する",
        )


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_settings_buttons_explain_a_refusal_and_a_lost_answer(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()

    async def connected(route: playwright.async_api.Route) -> None:
        url = "https://tasks.example.com"
        await route.fulfill(json={"url": url, "list_name": "AI依頼", "connected": True, "url_matches": True, "auth_url": url})

    await page.route("**/api/glatasks/status", connected)
    await page.goto(screen_harness.base_url + "/settings?group=automation")
    card = page.locator("#settings-glatasks-oauth")
    await _open_setting(card)
    message = card.locator("#settings-glatasks-message")
    await page.set_viewport_size({"width": 320, "height": 640})
    for name, url, action in (
        ("連携を解除", "**/api/glatasks/oauth/disconnect", "連携を解除でき"),
        ("再連携する", "**/api/glatasks/oauth/start", "連携を始められ"),
    ):
        await _press_through_failures(page, url, card.get_by_role("button", name=name), message, action)

    await page.goto(screen_harness.base_url + "/settings?group=serve")
    row = page.locator('[data-setting="serve_port"]')
    await _open_setting(row)
    field = row.locator("input").first
    await field.fill("54003")

    async def expired(route: playwright.async_api.Route) -> None:
        if route.request.method == "POST":
            await route.fulfill(status=401, json={"error": _LOGIN})
        else:
            await route.fallback()

    await page.route("**/api/settings*", expired)
    await row.get_by_role("button", name="保存", exact=True).click()
    await _expect(row.locator(".settings-row-result")).to_have_text(_LOGIN)
    await _expect(field).to_have_value("54003")
