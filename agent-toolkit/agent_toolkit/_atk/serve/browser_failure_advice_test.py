import os
import pathlib
import re
import time
from typing import Any

import playwright.async_api
import pytest

from agent_toolkit._atk import usage_refresh
from agent_toolkit._common import usage_settings
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _AnsweredClock,
    _browser_fixture,
    _observe_screen_requests,
    press_usage_refresh,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]

_STALE = "表示は最新でないことがあります。"
_EMPTY = "まだ表示できていない内容があります。"
_READS = {
    "": "/api/entries",
    "sessions": "/api/sessions/list",
    "wi-processing-lists": "/api/review-records/files",
    "settings": "/api/settings",
    "process-loop": "/api/process-loop/status",
    "agents": "/api/agents/list",
    "usage": "/api/usage",
}
_API = re.compile(r"/api/")
_LISTED_AFTER_SUBSCRIBE = {
    "": '.entry-select[data-key="awi.md"]',
    "sessions": "#sessions .session-item",
    "wi-processing-lists": "#files a",
}
_expect = playwright.async_api.expect


async def _run_until(clock: _AnsweredClock, status: playwright.async_api.Locator, *, hidden: bool) -> None:
    for _ in range(120):
        if await status.is_hidden() == hidden:
            return
        await clock.run_for(1000)
    raise AssertionError(f"取得失敗の帯が{'消えない' if hidden else '出ない'}")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("path", list(_READS))
async def test_failure_advice_matches_what_the_screen_shows(screen_harness: _ScreenHarness, path: str) -> None:
    page = screen_harness.page
    status = page.locator("#update-status")

    async def fail(route: playwright.async_api.Route) -> None:
        await route.abort()

    await page.clock.install()
    clock = _AnsweredClock(page)
    await page.route(_API, fail)
    await _observe_screen_requests(page, *_READS.values())
    await page.goto(f"{screen_harness.base_url}/{path}")
    await _run_until(clock, status, hidden=False)
    await _expect(status).to_contain_text(f"{_EMPTY}自動でやり直しています。続く時は、")
    await _expect(status).not_to_contain_text(_STALE)
    if directory := os.environ.get("ADVICE_EVIDENCE"):
        await page.screenshot(path=pathlib.Path(directory) / f"first-{path or 'wi'}.png")

    await page.unroute(_API, fail)
    await _run_until(clock, status, hidden=True)
    await page.wait_for_function("path => window.__screenRequests.completed[path] > 0", arg=_READS[path])
    if listed := _LISTED_AFTER_SUBSCRIBE.get(path):
        await _expect(page.locator(listed).first).to_be_visible()

    await page.route(_API, fail)
    await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    await _run_until(clock, status, hidden=False)
    await _expect(status).to_contain_text(f"{_STALE}自動でやり直しています。続く時は、")
    await _expect(status).not_to_contain_text(_EMPTY)
    if directory:
        await page.screenshot(path=pathlib.Path(directory) / f"later-{path or 'wi'}.png")
    if path == "":
        await page.locator('.entry-select[data-key="awi.md"]').click()
        await page.clock.run_for(20_000)
        await _expect(status).to_contain_text("一部の情報を更新できません。")
        await _expect(status).to_contain_text(_STALE)


@pytest.mark.asyncio(loop_scope="session")
async def test_usage_failure_before_any_observation_is_not_called_outdated(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refresh_for_display(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "refresh_context": usage_settings.context_id(),
            "last_refresh_at": time.time(),
            "refresh_failures": ["Codex: 接続できない"],
        }

    monkeypatch.setattr(usage_refresh, "refresh_for_display", refresh_for_display)
    await screen_harness.page.goto(screen_harness.base_url + "/usage")
    await press_usage_refresh(screen_harness.page)
    status = screen_harness.page.locator("#update-status")
    await _expect(status).to_contain_text(f"Codexの利用枠を取得できません。 {_EMPTY}")
