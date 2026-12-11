"""従量課金の行が、サブスクリプションの行と同じ形式で状態ごとに示すことを実ブラウザーで確かめる。  pyfltr: allow-comment"""

import datetime
import os
import re
import time
from pathlib import Path

import playwright.async_api
import pytest

from agent_toolkit._atk import usage_refresh
from agent_toolkit._common import usage_observation, usage_settings
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401  # pylint: disable=unused-import

pytestmark = [pytest.mark.browser]


async def _route_payg(
    page: playwright.async_api.Page, local: dict, remotes: dict[str, dict], fetched_at: datetime.datetime | None = None
) -> None:
    fetched = (fetched_at or datetime.datetime.now(datetime.UTC)).isoformat()

    async def settings(route: playwright.async_api.Route) -> None:
        host = next((name for name in remotes if f"host={name}" in route.request.url), None)
        if host is None:
            await route.continue_()
            return
        await route.fulfill(
            json={"settings_state": "ready", "settings": {}, "payg_budget": remotes[host], "fetched_at": fetched}
        )

    await page.route("**/api/usage/payg-budget", lambda route: route.fulfill(json=local))
    await page.route("**/api/usage/payg-hosts", lambda route: route.fulfill(json={"hosts": list(remotes)}))
    await page.route(
        "**/api/usage/exchange-rate",
        lambda route: route.fulfill(
            json={"rate": {"jpy_per_usd": 150, "reference_date": "2026-12-02"}}, headers={"X-Atk-Rate-Ttl": "3600"}
        ),
    )
    await page.route("**/api/settings?*", settings)


async def _row_parts(row: playwright.async_api.Locator) -> dict:
    return await row.evaluate(
        """row => ({
            head: row.querySelector('.metric-row-head .metric-percent')?.textContent ?? null,
            ticks: row.querySelectorAll('.metric-track .metric-tick').length,
            marker: row.querySelector('.metric-track .metric-marker')?.textContent ?? null,
            progress: row.querySelector('.metric-track progress') !== null,
            reset: [...row.querySelectorAll('.metric-details dt')].map(item => item.textContent),
        })"""
    )


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.cpu_limit(1.0, reason="サブスクリプションと従量課金の5行を実ブラウザーで描き、行ごとの部品を比べる")
@pytest.mark.asyncio(loop_scope="session")
async def test_payg_rows_follow_the_subscription_format_for_each_state(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    # pyfltr: allow-comment 見込みの有無は週の経過に依るため、ページの時計を止め、週の始まりを今の3.5日前（経過50%）に置く。
    # pyfltr: allow-comment 合算67.5%は経過50%で週内に上限へ達し、単独10%は達しない。観測時刻もページの時計と同じにする。
    now = time.time()
    fixed = datetime.datetime.fromtimestamp(now, datetime.UTC)
    start = fixed - datetime.timedelta(days=3.5)
    usage_settings.record_metadata("codex", {"account": "fixture-account", "contract": "promax", "reset_available_count": 0})
    usage_observation.observe(
        [
            usage_observation.QuotaWindow(
                "codex",
                "fixture-account",
                "codex:primary",
                40,
                now + 3.5 * 86400,
                now,
                contract="promax",
                duration_seconds=7 * 86400,
            )
        ],
        setting_signature="fixture",
        active_seconds=0,
    )
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {"refresh_context": usage_settings.context_id()})
    end = (start + datetime.timedelta(days=7)).isoformat()
    week = start.isoformat()
    local = {
        "claude": {"budget_usd": 20, "unlimited": False, "used_usd": 7.5, "account": "team", "resets_at": end, "peers": []},
        "codex": {"budget_usd": None, "unlimited": True, "used_usd": 3.25, "account": "", "resets_at": end, "peers": []},
    }

    def remote(used: float, limit: float, account: str = "") -> dict:
        return {"week_start": week, "used_usd": used, "own_used_usd": used, "budget_usd": limit, "account": account}

    remotes = {
        "peer-a": {"claude": remote(6, 20, "team"), "codex": remote(12, 10)},
        "peer-b": {"claude": remote(1.2, 0), "codex": remote(3, 30)},
    }
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.clock.set_fixed_time(fixed)
    await page.set_viewport_size({"width": width, "height": 900})
    await _route_payg(page, local, remotes, fixed)
    await page.goto(screen_harness.base_url + "/usage")
    subscription = page.locator("#usage-content .metric-row").first
    await expect(subscription.locator(".metric-marker")).to_be_visible()
    claude = page.locator('[data-payg-engine="claude"]')
    codex = page.locator('[data-payg-engine="codex"]')
    shared = claude.locator('.payg-host-row[data-payg-account="team"]')
    disabled = claude.locator('.payg-host-row[data-payg-host="peer-b"]')
    unlimited = codex.locator('.payg-host-row[data-payg-host=""]')
    reached = codex.locator('.payg-host-row[data-payg-host="peer-a"]')
    within = codex.locator('.payg-host-row[data-payg-host="peer-b"]')
    await expect(shared.locator("h6")).to_have_text("team（browser-test・peer-a）")
    await expect(shared.locator(".metric-reading")).to_have_text(re.compile(r"^USD\s+13\.50\s*/\s*USD\s+20\.00$"))
    await expect(within.locator(".metric-reading")).to_have_text(re.compile(r"^USD\s+3\.00\s*/\s*USD\s+30\.00$"))

    # pyfltr: allow-comment 期間の分かる行はサブスクリプションと同じく、週の目盛り6本・経過・次回リセットを示す。
    expected = await _row_parts(subscription)
    assert expected["ticks"] == 6
    assert expected["reset"] == ["次回リセット"]
    for row in (shared, disabled, unlimited, reached, within):
        parts = await _row_parts(row)
        assert parts["ticks"] == expected["ticks"]
        assert parts["marker"] == "期間の経過 50%", parts
        assert parts["reset"] == expected["reset"]

    # pyfltr: allow-comment 有効な週予算の行は使用率と見込みを示す。
    # pyfltr: allow-comment 算出できれば到達の見込み、到達済みなら到達を示し、余裕があれば見込みを示さない。
    await expect(shared.locator(".metric-percent")).to_have_text("使用率 68%")
    await expect(shared.locator(".metric-warning")).to_have_text(re.compile(r"^上限に達する見込み: \d{4}-\d{2}-\d{2}"))
    await expect(shared.get_by_role("progressbar")).to_have_attribute("data-warning", "")
    await expect(reached.locator(".metric-percent")).to_have_text("使用率 120%")
    await expect(reached.locator(".metric-warning")).to_have_text("上限に到達")
    await expect(within.locator(".metric-percent")).to_have_text("使用率 10%")
    await expect(within.locator(".metric-warning")).to_have_count(0)
    await expect(within.get_by_role("progressbar")).not_to_have_attribute("data-warning", "")

    # pyfltr: allow-comment 無制限・無効の行は上限が無いため、使用率・帯・見込みを示さず、予算の状態を使用率の位置に示す。
    for row, status in ((unlimited, "週予算 無制限"), (disabled, "週予算 無効")):
        await expect(row.locator(".metric-percent")).to_have_text(status)
        await expect(row.get_by_role("progressbar")).to_have_count(0)
        await expect(row.locator(".metric-warning")).to_have_count(0)
        await expect(row).not_to_contain_text("見込み")

    # pyfltr: allow-comment 円の目安は判断に使う値の後ろへ下げ、上限の額には付けない。
    await expect(shared.locator(".payg-reference")).to_have_text("使用額の目安 約￥2,025")
    await expect(page.locator("#usage-payg")).not_to_contain_text("次の区切り")
    if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
        await page.locator("#usage-workspace").screenshot(path=Path(directory) / f"usage-payg-format-{width}.png")


@pytest.mark.asyncio(loop_scope="session")
async def test_payg_rows_without_a_known_week_show_no_period(screen_harness: _ScreenHarness) -> None:
    local = {
        "claude": {"budget_usd": 20, "unlimited": False, "used_usd": 25, "account": "", "peers": []},
        "codex": {"budget_usd": 20, "unlimited": False, "used_usd": 5, "account": "", "peers": []},
    }
    page = screen_harness.page
    expect = playwright.async_api.expect
    await _route_payg(page, local, {})
    await page.goto(screen_harness.base_url + "/usage")
    claude = page.locator('[data-payg-engine="claude"] .payg-host-row')
    codex = page.locator('[data-payg-engine="codex"] .payg-host-row')
    await expect(codex.locator(".metric-percent")).to_have_text("使用率 25%")
    for row in (claude, codex):
        parts = await _row_parts(row)
        assert parts["ticks"] == 0
        assert parts["marker"] is None
        assert parts["reset"] == []
        assert parts["progress"]
    # pyfltr: allow-comment 期間が分からなくても到達済みは示し、到達の時刻は作らない。
    await expect(claude.locator(".metric-warning")).to_have_text("上限に到達")
    await expect(codex.locator(".metric-warning")).to_have_count(0)
