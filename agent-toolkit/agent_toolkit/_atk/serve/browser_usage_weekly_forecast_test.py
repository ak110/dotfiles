import datetime
import hashlib
import os
import pathlib
import time

import playwright.async_api
import pytest

from agent_toolkit._atk import antigravity_usage, usage_refresh
from agent_toolkit._atk.serve import usage_routes
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import usage_observation, usage_settings
from agent_toolkit._testing import isolation
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _at_viewport, _browser_fixture  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]

_FIXED = datetime.datetime(2026, 11, 27, tzinfo=datetime.UTC)
_NOW = _FIXED.timestamp()
_WEEK = 7 * 86400
_FABLE = '{"model": {"display_name": "Fable"}, "surface": null}'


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


@routed_responses
@pytest.mark.parametrize(
    ("used", "forecast", "warning"),
    [
        (80, {"kind": "sufficient", "percent": 88}, "上限に達する見込み"),
        (10, {"kind": "exhausted", "at": _NOW + 21 * 3600}, None),
        (80, None, "上限に達する見込み"),
    ],
    ids=["legacy-recent-sufficient", "legacy-recent-exhausted", "average"],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_claude_weekly_row_uses_the_weekly_average(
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


@pytest.mark.asyncio(loop_scope="session")
async def test_needle_ticks_and_forecast_start_at_a_restart_within_the_week(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    isolation.allow_usage_refresh(monkeypatch)
    now = time.time() // 60 * 60
    day = 86400
    start, reset = now - 2 * day, now + 2 * day
    usage_settings.record_metadata("claude", {"account": "claude-shared", "contract": "max", "account_key": "mail"})
    usage_settings.record_metadata("codex", {"account": "codex-own", "contract": "pro"})

    def codex(stamp: float, used: float) -> usage_observation.QuotaWindow:
        return usage_observation.QuotaWindow(
            "codex", "codex-own", "codex:primary", used, reset, stamp, contract="pro", duration_seconds=_WEEK
        )

    usage_observation.observe(
        [
            codex(start - 600, 99),
            codex(start, 0),
            codex(now, 60),
        ]
    )
    # この端末はリセットの前後に観測が途切れ、もう1台は0%を見ている。 pyfltr: allow-comment(判断の理由)
    for stamp, shared, model in ((start - 3600, 99, 0), (now - 7200, 50, 0), (now, 60, 70)):
        usage_observation.observe(
            [
                usage_observation.QuotaWindow("claude", "claude-shared", name, used, reset, stamp, scope, "max")
                for name, scope, used in (("weekly_all", "all", shared), ("weekly_scoped", _FABLE, model))
            ]
        )
    monkeypatch.setattr(
        usage_refresh,
        "refresh_for_display",
        lambda **_: {**usage_settings.read_settings(), "refresh_context": usage_settings.context_id()},
    )
    agy = {
        "group": "Gemini Models",
        "name": "Weekly Remaining",
        "duration_seconds": _WEEK,
        "remaining_fraction": 0.4,
        "resets_at": reset,
    }
    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", lambda: [{**agy, "started_at": start}])

    def remote(account: str, **extra: float) -> dict[str, object]:
        window = {"engine": "claude", "used_percent": 55, "duration_seconds": _WEEK, "resets_at": reset}
        names = (("weekly_all", "all"), ("weekly_scoped", _FABLE)) if extra else (("weekly_all", "all"),)
        return {
            "windows": [
                {**window, "window_id": name, "scope": scope, "observed_at": now - 600, **extra} for name, scope in names
            ],
            "accounts": {"claude": {"key": hashlib.sha256(f"claude:{account}".encode()).hexdigest()}},
            "metadata": {},
        }

    displays = {"observer": remote("mail", started_at=start), "old-version": remote("other")}
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: tuple(displays))
    monkeypatch.setattr(config_access, "remote_hosts", lambda: tuple(displays))
    monkeypatch.setattr(
        config_access, "remote_snapshot", lambda host, **_: ({"settings": {}, "usage_display": displays[host]}, None)
    )
    page = screen_harness.page
    expect = playwright.async_api.expect
    destination = os.environ.get("ATK_USAGE_SCREENSHOTS")
    await screen_harness.prepare_values()
    for width in (1280, 390):
        async with _at_viewport(page, width, 1000):
            await page.goto(screen_harness.base_url + "/usage")
            sections = page.locator("#usage-content .metric-section")
            shared = sections.filter(has_text="Claude（browser-test・observer）").locator(".metric-row")
            await expect(shared).to_have_count(2)
            restarted = [
                shared.nth(0),
                shared.nth(1),
                sections.filter(has=page.get_by_role("heading", name="Codex", exact=True)),
                page.get_by_role("region", name="Antigravity", exact=True),
            ]
            for section in restarted:
                await expect(section.locator(".metric-marker")).to_have_text("期間の経過 50%")
                await expect(section.locator(".metric-tick")).to_have_count(3)
                await expect(section.locator("p.metric-warning")).to_contain_text("上限に達する見込み")
            scheduled = sections.filter(has_text="Claude（old-version）")
            await expect(scheduled.locator(".metric-marker")).to_have_text("期間の経過 71%")
            await expect(scheduled.locator(".metric-tick")).to_have_count(6)
            await expect(scheduled.locator("p.metric-warning")).to_have_count(0)
            if destination:
                await page.screenshot(path=pathlib.Path(destination) / f"usage-restart-{width}.png", full_page=True)
