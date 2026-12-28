from __future__ import annotations

import asyncio
import pathlib
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen, glatasks
from agent_toolkit._atk.serve.browser_process_loop_glatasks_test import _Cli
from agent_toolkit._atk.serve.browser_process_loop_intervene_test import _steady_status
from agent_toolkit._atk.serve.browser_process_loop_test import _app, _write_orchestrators
from agent_toolkit._atk.serve.browser_settings_test import _open_setting, isolate_observation_refresh  # noqa: F401
from agent_toolkit._testing.serve_browser_harness_support import _screen_harness_fixture, _ScreenHarness  # noqa: F401
from agent_toolkit._testing.serve_browser_support import _browser_fixture, _serve  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import SEND_ATTEMPTS, lose_answers, routed_responses, wait_out_resends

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
        await page.route(url, answer)
        await button.click()
        if confirm:
            await page.locator("#confirm-dialog").get_by_role("button", name=confirm).click()
        await wait_out_resends(page, result, message)
        await page.unroute(url, answer)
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
    monkeypatch.setattr(glatasks, "configured_settings", lambda: ("https://tasks.example.com", "AI依頼"))

    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-intervene-button").click()
        await _press_through_failures(
            page,
            "**/api/process-loop/glatasks",
            page.locator("#process-loop-glatasks-button"),
            page.locator("#process-loop-glatasks-result"),
            "取り込みを始められ",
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
    await page.clock.install()
    await page.goto(screen_harness.base_url + "/settings?group=integrations")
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


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_process_loop_action_runs_once_when_its_answer_is_lost(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    monkeypatch.setattr(glatasks, "configured_settings", lambda: ("https://tasks.example.com", "AI依頼"))
    cli = _Cli(monkeypatch)
    cli.release.set()

    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-intervene-button").click()
        sent = await lose_answers(page, "**/api/process-loop/glatasks", 1)
        await page.locator("#process-loop-glatasks-button").click()
        await _expect(page.locator("#process-loop-glatasks-result")).to_contain_text("オーケストレーターへ渡した。")
    assert cli.calls == 1
    assert len(sent) == 2 and len(set(sent)) == 1


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_setting_is_saved_once_when_its_answer_is_lost(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()
    saves: list[object] = []
    save = config_screen.update_settings

    def counted(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        saves.append(args)
        return save(*args, **kwargs)

    monkeypatch.setattr(config_screen, "update_settings", counted)
    await page.goto(screen_harness.base_url + "/settings?group=serve")
    row = page.locator('[data-setting="serve_port"]')
    await _open_setting(row)
    await row.locator("input").first.fill("54003")
    sent = await lose_answers(page, "**/api/settings*", 1)
    await row.get_by_role("button", name="保存", exact=True).click()
    await _expect(row.locator(".settings-item-result")).to_contain_text("保存しました")
    assert len(saves) == 1
    assert len(sent) == 2 and len(set(sent)) == 1


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_saved_setting_is_reported_after_every_answer_is_lost(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.clock.install()
    await page.goto(screen_harness.base_url + "/settings?group=serve")
    row = page.locator('[data-setting="serve_port"]')
    await _open_setting(row)
    await row.locator("input").first.fill("54003")
    sent = await lose_answers(page, "**/api/settings*", SEND_ATTEMPTS)
    await row.get_by_role("button", name="保存", exact=True).click()
    result = row.locator(".settings-item-result")
    await _expect(result).to_contain_text("自動で送り直しています")
    async with asyncio.timeout(20):
        while len(sent) < SEND_ATTEMPTS:
            await page.clock.run_for(1_000)
    await _expect(result).to_contain_text("保存しました")
