"""利用枠の画面が、Claudeの全体週次枠ではサーバーの直近の消費速度による見込み（forecast）を使うことを検証する。

週の平均と直近の速度で結論が分かれる観測で、画面が`atk config usage`と同じ見込みを出すかを確かめる。  pyfltr: allow-comment
"""

import datetime

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401

pytestmark = [pytest.mark.browser]

_FIXED = datetime.datetime(2026, 11, 27, tzinfo=datetime.UTC)
_NOW = _FIXED.timestamp()
_WEEK = 7 * 86400


def _payload(used: float, forecast: dict[str, object] | None) -> dict[str, object]:
    window: dict[str, object] = {
        "engine": "claude",
        "window_id": "weekly_all",
        "scope": "all",
        "used_percent": used,
        "observed_at": _NOW,
        "usage_observed_at": _NOW,
        "resets_at": _NOW + _WEEK / 2,
        "duration_seconds": _WEEK,
    }
    if forecast is not None:
        window["forecast"] = forecast
    return {"windows": [window], "metadata": {}, "permissions": [], "last_refresh_at": _NOW}


@pytest.mark.parametrize(
    ("used", "forecast", "warning"),
    [
        # pyfltr: allow-comment 週の半分で80%は平均では上限に届くが、直近の速度では届かない。
        (80, {"kind": "sufficient", "percent": 88}, None),
        # pyfltr: allow-comment 週の半分で10%は平均では届かないが、直近の速度では21時間後に届く。
        (10, {"kind": "exhausted", "at": _NOW + 21 * 3600}, "上限に達する見込み: 2026-11-28(土) 06:00"),
        # pyfltr: allow-comment 見込みを渡さない旧版の端末の枠は、今までどおり平均で計算する。
        (80, None, "上限に達する見込み"),
    ],
    ids=["recent-sufficient", "recent-exhausted", "legacy-host"],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_claude_weekly_row_uses_the_server_forecast(
    screen_harness: _ScreenHarness, used: float, forecast: dict[str, object] | None, warning: str | None
) -> None:
    page = screen_harness.page
    payload = _payload(used, forecast)

    async def fulfill(route: playwright.async_api.Route) -> None:
        await route.fulfill(json=payload)

    await page.clock.set_fixed_time(_FIXED)
    await page.route("**/api/usage", fulfill)
    await page.route("**/api/usage/refresh", fulfill)
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    screen = page.locator("#screen-usage")
    row = screen.locator("#usage-content .metric-row").filter(has=page.get_by_role("heading", name="週 · 全体", exact=True))
    await expect(row).to_have_count(1)
    if warning is None:
        await expect(row.locator("p.metric-warning")).to_have_count(0)
        await expect(row).not_to_contain_text("上限に達する見込み")
    else:
        await expect(row.locator("p.metric-warning")).to_contain_text(warning)
