import json
import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk import config_usage
from agent_toolkit._atk.serve.browser_process_loop_intervene_test import _steady_status
from agent_toolkit._atk.serve.browser_process_loop_test import _app, _write_orchestrators
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import _browser_fixture, _serve  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]

_KEY = "codex_payg_weekly_budget_usd"
_LOOK = "node => ({role: node.getAttribute('role'), tone: node.dataset.tone ?? null, color: getComputedStyle(node).color})"
_URL = "https://tasks.example.com"


@routed_responses
@pytest.mark.cpu_limit(3.0, reason="2画面の5つの操作で、成功・拒否・応答なしの色・読み上げ・操作位置を実ブラウザーで比べる。")
@pytest.mark.parametrize("answer", ["done", "refused", "unanswered"])
@pytest.mark.asyncio(loop_scope="session")
async def test_every_operation_shows_its_result_alike(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    config_usage.update_temporary(_KEY, "5", None)
    expect = playwright.async_api.expect
    glatasks = {"url": _URL, "list_name": "AI依頼", "connected": True, "url_matches": True, "auth_url": _URL}

    async def respond(route: playwright.async_api.Route) -> None:
        if route.request.method != "POST":
            await route.fallback()
        elif answer == "unanswered":
            await route.abort()
        elif answer == "refused":
            await route.fulfill(status=400, json={"error": "合成の拒否。"})
        else:
            await route.fulfill(json={"message": "2件を渡した"})

    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.route("**/api/**", respond)
        await page.route("**/api/glatasks/status", lambda route: route.fulfill(json=glatasks))
        notice = page.locator("#operation-notice")
        seen: dict[str, dict] = {}

        async def press(name: str, button: playwright.async_api.Locator, result: playwright.async_api.Locator) -> None:
            await button.press("Enter")
            text = {"done": "GLATasks連携: 2件を渡した。", "refused": "合成の拒否", "unanswered": "確かめられません"}[answer]
            shown = (notice if answer == "done" else result).filter(has_text=text)
            for _ in range(60):
                if await shown.count() and not await button.get_attribute("aria-busy"):
                    break
                await page.clock.run_for(2_000)
            await expect(shown).to_be_visible()
            await expect(shown).to_be_in_viewport(ratio=1)
            await expect(button).to_be_focused()
            seen[name] = await measure(shown, _LOOK)

        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-intervene-button").click()
        result = page.locator("#process-loop-glatasks-result:visible")
        await expect(page.locator("#process-loop-glatasks")).to_have_js_property("inert", False)
        await press("glatasks", page.locator("#process-loop-glatasks-button"), result)
        drain = page.locator("#process-loop-drain-button")
        await drain.click()
        if answer == "done":
            await page.locator("#process-loop-drain-submit").press("Enter")
            await expect(notice).to_contain_text("終了待ちにしました")
            await expect(drain).to_be_focused()
            seen["drain"] = await measure(notice, _LOOK)
        else:
            alert = page.locator("#process-loop-drain-alert:visible")
            await press("drain", page.locator("#process-loop-drain-submit"), alert)

        await page.goto(f"http://127.0.0.1:{port}/settings?group=integrations")
        card = page.locator("#settings-glatasks-oauth")
        await card.locator("summary").click()
        disconnect = card.get_by_role("button", name="連携を解除")
        await expect(disconnect).to_be_visible()
        if answer == "done":
            glatasks["connected"] = False
            await disconnect.press("Enter")
            await expect(notice).to_contain_text("GLATasks OAuth連携: 連携を解除しました。")
            seen["connection"] = await measure(notice, _LOOK)
        else:
            await press("connection", disconnect, page.locator("#settings-glatasks-message:visible"))

        await page.goto(f"http://127.0.0.1:{port}/settings?group=temporary")
        item = page.locator('[data-temporary-host=""]')
        await item.locator("summary").click()
        if answer != "done":
            row = item.locator(f'[data-temporary-key="{_KEY}"]')
            await press("temporary", row.get_by_role("button", name="を解除"), row.locator(".settings-row-result:visible"))
        await page.goto(f"http://127.0.0.1:{port}/settings?group=serve")
        setting = page.locator('[data-setting="serve_port"]')
        await setting.locator("summary").click()
        await setting.locator("input").first.fill("54003")
        await setting.get_by_role("button", name="保存", exact=True).press("Enter")
        shown = (notice if answer == "done" else setting.locator(".settings-row-result:visible")).filter(
            has_text={"done": "serve_portを保存しました", "refused": "合成の拒否", "unanswered": "確かめられません"}[answer]
        )
        for _ in range(60):
            if await shown.count():
                break
            await page.clock.run_for(2_000)
        seen["save"] = await measure(shown, _LOOK)
        expected = {"role": "status", "tone": None} if answer == "done" else {"role": "alert", "tone": "error"}
        assert len(seen) == (4 if answer == "done" else 5)
        for name, value in seen.items():
            assert {key: value[key] for key in expected} == expected, name
        assert len({json.dumps(value, sort_keys=True) for value in seen.values()}) == 1, seen
