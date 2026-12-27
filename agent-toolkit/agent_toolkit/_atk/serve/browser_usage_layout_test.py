import datetime
import os
import pathlib
import time

import playwright.async_api
import pytest

from agent_toolkit._atk import antigravity_usage, usage_refresh
from agent_toolkit._common import usage_settings
from agent_toolkit._testing import isolation
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure_all
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401  # pylint: disable=unused-import
    _at_viewport,
    _browser_fixture,
)

pytestmark = [pytest.mark.browser, pytest.mark.asyncio(loop_scope="session")]


@pytest.fixture(autouse=True)
def _real_usage_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    isolation.allow_usage_refresh(monkeypatch)


_GROUP_BOXES = """groups => groups.map(group =>
    [...group.querySelectorAll(':scope > h4, :scope > article.metric-row')].map(node => {
        const box = node.getBoundingClientRect();
        const start = (node.querySelector(':scope > .metric-row-head') ?? node).getBoundingClientRect().left;
        return {tag: node.tagName, left: start, top: box.top, bottom: box.bottom};
    })
)"""


def _record_scoped_claude_limits(monkeypatch: pytest.MonkeyPatch, *, now: int | None = None) -> None:
    now = int(time.time()) if now is None else now
    fable = {"model": {"display_name": "Fable"}, "surface": None}
    limits = [
        {
            "kind": kind,
            "group": group,
            "percent": used,
            "resets_at": resets,
            "scope": scope,
            "severity": "normal",
            "is_active": False,
        }
        for kind, group, used, resets, scope in (
            ("session", "session", 58, now + 3 * 3600, None),
            ("weekly_all", "weekly", 69, now + 3 * 86400, None),
            ("weekly_scoped", "weekly", 32, now + 3 * 86400, fable),
        )
    ]
    usage_settings.record_metadata("claude", {"account": "local-claude", "contract": "team"})
    usage_refresh.record_claude_report({"rate_limits": {"limits": limits}}, contract="team")
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: usage_refresh.RefreshResult([]))


async def test_quota_rows_sit_under_their_target(screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    _record_scoped_claude_limits(monkeypatch)
    page = screen_harness.page
    await screen_harness.prepare_values()
    for width in [1280, 390]:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/usage")
            expect = playwright.async_api.expect
            groups = page.locator("#usage-content .metric-quota-group")
            await expect(groups).to_have_count(2)
            await expect(groups.locator("> h4")).to_have_text(["全体", "Fable"])
            await expect(groups.first).to_be_visible()
            whole, scoped = await measure_all(groups, _GROUP_BOXES)
            for boxes in (whole, scoped):
                heading, *rows = boxes
                assert rows, boxes
                assert all(row["left"] > heading["left"] + 4 for row in rows), boxes
                assert len({round(row["left"]) for row in rows}) == 1, boxes
            inner = whole[2]["top"] - whole[1]["bottom"]
            between = scoped[0]["top"] - whole[-1]["bottom"]
            assert between > inner, (inner, between)
            if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                await page.locator("#usage-content").screenshot(
                    path=pathlib.Path(directory) / f"usage-quota-groups-{width}.png"
                )


async def test_same_usage_redraw_keeps_metric_section_node(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = (int(time.time()) // 60) * 60
    _record_scoped_claude_limits(monkeypatch, now=base)
    page = screen_harness.page
    await page.set_viewport_size({"width": 1280, "height": 900})
    await screen_harness.prepare_values()
    await page.clock.set_fixed_time(datetime.datetime.fromtimestamp(base + 1, tz=datetime.UTC))
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    groups = page.locator("#usage-content .metric-quota-group")
    await expect(groups).to_have_count(2)
    await expect(groups.first).to_be_visible()
    section_selector = "#usage-content .metric-section:not(#usage-antigravity)"
    await page.evaluate(f"window.__usageSectionBefore = document.querySelector({section_selector!r})")
    await page.clock.set_fixed_time(datetime.datetime.fromtimestamp(base + 2, tz=datetime.UTC))
    async with page.expect_response(lambda response: response.url.endswith("/api/usage") and response.status == 200):
        await page.evaluate("document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'usage'}}))")
    await page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    kept = await page.evaluate(
        f"window.__usageSectionBefore !== null"
        f" && window.__usageSectionBefore.isConnected"
        f" && document.querySelector({section_selector!r}) === window.__usageSectionBefore"
    )
    assert kept is True


async def test_antigravity_five_hour_keeps_an_unknown_reset_row(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    buckets = [
        {
            "group": group,
            "name": "Quota",
            "duration_seconds": duration,
            "remaining_fraction": fraction,
            "resets_at": resets_at,
        }
        for group, duration, fraction, resets_at in (
            ("Gemini Models", 7 * 86400, 0.4, now + 3 * 86400),
            ("Gemini Models", 5 * 3600, 0.6, None),
            ("Claude Models", 5 * 3600, 0.5, now - 60),
        )
    ]
    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", lambda: buckets)
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_kwargs: {"refresh_failures": []})
    page = screen_harness.page
    await screen_harness.prepare_values()
    for width in [1280, 390]:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/usage")
            expect = playwright.async_api.expect
            card = page.get_by_role("region", name="Antigravity", exact=True)
            gemini = card.get_by_role("group", name="Gemini Models")
            weekly = gemini.locator("article.metric-row").filter(has=page.get_by_role("heading", name="週", exact=True))
            short = gemini.locator("article.metric-row").filter(has=page.get_by_role("heading", name="5時間", exact=True))
            await expect(weekly.get_by_text("次回リセット", exact=True)).to_be_visible()
            await expect(short.get_by_text("次回リセット", exact=True)).to_be_visible()
            await expect(short.locator(".metric-details dd")).to_have_text("不明")
            expired = card.get_by_role("group", name="Claude Models").locator("article.metric-row")
            await expect(expired.locator(".metric-details dd")).to_have_text("不明")
            positions = await measure_all(
                gemini.locator("article.metric-row .metric-details dt"),
                "nodes => nodes.map(node => node.getBoundingClientRect().left)",
            )
            assert len(positions) == 2 and positions[0] > 0 and positions[0] == positions[1], positions
            if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                await card.screenshot(path=pathlib.Path(directory) / f"usage-antigravity-reset-{width}.png")
