"""利用枠の対象ごとのまとまりと、時刻の分からない枠の次回リセットの行を実ブラウザーで確かめる。  pyfltr: allow-comment"""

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
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401  # pylint: disable=unused-import

pytestmark = [pytest.mark.browser, pytest.mark.asyncio(loop_scope="session")]


@pytest.fixture(autouse=True)
def _real_usage_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    isolation.allow_usage_refresh(monkeypatch)


# pyfltr: allow-comment 行の字下げは行の内側（見出しの下の線と余白）で示すため、行の左端は行の見出しの文字の始まりで測る。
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
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: [])


@pytest.mark.parametrize("width", [1280, 390])
async def test_quota_rows_sit_under_their_target(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    """全体の5時間・週とFableの週を、見出しの下の字下げとまとまりの間隔で見分けられる。  pyfltr: allow-comment"""
    _record_scoped_claude_limits(monkeypatch)
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    groups = page.locator("#usage-content .metric-quota-group")
    await expect(groups).to_have_count(2)
    await expect(groups.locator("> h4")).to_have_text(["全体", "Fable"])
    await expect(groups.first).to_be_visible()
    # pyfltr: allow-comment 再描画でDOMが差し替わっても切り離された要素を測らないよう、1回の評価で取得する。
    whole, scoped = await groups.evaluate_all(_GROUP_BOXES)
    for boxes in (whole, scoped):
        heading, *rows = boxes
        assert rows, boxes
        # pyfltr: allow-comment 期間の行は対象の見出しより右から始まり、同じ対象の行は左端がそろう。
        assert all(row["left"] > heading["left"] + 4 for row in rows), boxes
        assert len({round(row["left"]) for row in rows}) == 1, boxes
    # pyfltr: allow-comment まとまりの間は、まとまりの中の行の間より広く空ける。
    inner = whole[2]["top"] - whole[1]["bottom"]
    between = scoped[0]["top"] - whole[-1]["bottom"]
    assert between > inner, (inner, between)
    if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
        await page.locator("#usage-content").screenshot(path=pathlib.Path(directory) / f"usage-quota-groups-{width}.png")


async def test_same_usage_redraw_keeps_metric_section_node(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同じ利用枠データの再描画ではmetric-sectionをDOMから差し替えずに保つ。  pyfltr: allow-comment"""
    # pyfltr: allow-comment claude_reset_atの60秒丸めと実時計の0.1%・時間境界またぎを切り離すため、
    # pyfltr: allow-comment 分境界の基準時刻と固定時計を使い、境界から離れた1秒経過で再描画を検証する。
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


@pytest.mark.parametrize("width", [1280, 390])
async def test_antigravity_five_hour_keeps_an_unknown_reset_row(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    """agyの5時間枠は次回リセットの時刻が無い時も、週枠と同じ位置に不明の行を残す。  pyfltr: allow-comment"""
    now = int(time.time())
    buckets = [
        {"group": "Gemini Models", "name": name, "remaining_fraction": fraction, "resets_at": resets_at}
        for name, fraction, resets_at in (
            ("Weekly Remaining", 0.4, now + 3 * 86400),
            ("Five Hour Limit Remaining", 0.6, None),
        )
    ] + [{"group": "Claude Models", "name": "Five Hour Limit Remaining", "remaining_fraction": 0.5, "resets_at": now - 60}]
    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", lambda: buckets)
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_kwargs: {"refresh_failures": []})
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    card = page.get_by_role("region", name="Antigravity", exact=True)
    gemini = card.get_by_role("group", name="Gemini Models")
    weekly = gemini.locator("article.metric-row").filter(has=page.get_by_role("heading", name="週", exact=True))
    short = gemini.locator("article.metric-row").filter(has=page.get_by_role("heading", name="5時間", exact=True))
    await expect(weekly.get_by_text("次回リセット", exact=True)).to_be_visible()
    await expect(short.get_by_text("次回リセット", exact=True)).to_be_visible()
    await expect(short.locator(".metric-details dd")).to_have_text("不明")
    # pyfltr: allow-comment 期限を過ぎた時刻は次回として示さず、不明とする。
    expired = card.get_by_role("group", name="Claude Models").locator("article.metric-row")
    await expect(expired.locator(".metric-details dd")).to_have_text("不明")
    positions = await gemini.locator("article.metric-row .metric-details dt").evaluate_all(
        "nodes => nodes.map(node => node.getBoundingClientRect().left)"
    )
    assert len(positions) == 2 and positions[0] > 0 and positions[0] == positions[1], positions
    if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
        await card.screenshot(path=pathlib.Path(directory) / f"usage-antigravity-reset-{width}.png")
