import datetime
import os
import re
import time
from pathlib import Path

import playwright.async_api
import pytest

from agent_toolkit._atk import usage_refresh
from agent_toolkit._common import usage_observation, usage_settings
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    assert_screen_layout,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]


async def _route_payg(
    page: playwright.async_api.Page, local: dict, remotes: dict[str, dict], fetched_at: datetime.datetime | None = None
) -> None:
    fetched = (fetched_at or datetime.datetime.now(datetime.UTC)).isoformat()

    async def usage(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        snapshot = await response.json()
        snapshot["payg_remote_hosts"] = list(remotes)
        snapshot["remote_budgets"] = {host: {"payg_budget": values, "fetched_at": fetched} for host, values in remotes.items()}
        snapshot["payg_snapshot"] = {
            "budgets": local,
            "budget_observed_at": {engine: datetime.datetime.fromisoformat(fetched).timestamp() for engine in local},
            "rate": {"jpy_per_usd": 150, "reference_date": "2026-12-02"},
            "rate_ttl": 3600,
        }
        await route.fulfill(json=snapshot)

    await page.route("**/api/usage", usage)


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


@routed_responses
@pytest.mark.cpu_limit(1.0, reason="サブスクリプションと従量課金の5行を実ブラウザーで描き、行ごとの部品を比べる")
@pytest.mark.asyncio(loop_scope="session")
async def test_payg_rows_follow_the_subscription_format_for_each_state(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    )
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {"refresh_context": usage_settings.context_id()})
    end = (start + datetime.timedelta(days=7)).isoformat()
    week = start.isoformat()
    local = {
        "claude": {"budget_usd": 20, "unlimited": False, "used_usd": 7.5, "account": "team", "resets_at": end, "peers": []},
        "gemini": {"budget_usd": 10, "unlimited": False, "used_usd": 8, "account": "", "resets_at": end, "peers": []},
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
    await _route_payg(page, local, remotes, fixed)
    await screen_harness.prepare_values()
    for width in [1280, 360]:
        async with _at_viewport(page, width, 900):
            await page.mouse.move(0, 0)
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
            gemini = page.get_by_role("region", name="Antigravity（Gemini API）", exact=True).locator(".payg-host-row")
            await expect(gemini.locator(".metric-reading")).to_have_text("USD 8 / 10")
            await expect(gemini.get_by_role("progressbar")).to_have_attribute("value", "80")
            await expect(gemini.locator(".metric-warning")).to_contain_text("上限に達する見込み")
            await expect(shared.locator(".metric-reading")).to_have_text("USD 14 / 20")
            await expect(within.locator(".metric-reading")).to_have_text("USD 3 / 30")

            expected = await _row_parts(subscription)
            assert expected["ticks"] == 6
            assert expected["reset"] == ["次回リセット"]
            for row in (shared, unlimited, reached, within, gemini):
                parts = await _row_parts(row)
                assert parts["ticks"] == expected["ticks"]
                assert parts["marker"] == "期間の経過 50%", parts
                assert parts["reset"] == expected["reset"]

            await expect(shared.locator(".metric-percent")).to_have_text("68%")
            await expect(shared.locator(".metric-warning")).to_have_text(re.compile(r"^上限に達する見込み: \d{4}-\d{2}-\d{2}"))
            await expect(shared.get_by_role("progressbar")).to_have_attribute("data-warning", "")
            await expect(reached.locator(".metric-percent")).to_have_text("120%")
            await expect(reached.locator(".metric-warning")).to_have_text("上限に到達")
            await expect(within.locator(".metric-percent")).to_have_text("10%")
            await expect(within.locator(".metric-warning")).to_have_count(0)
            await expect(within.get_by_role("progressbar")).not_to_have_attribute("data-warning", "")

            await expect(disabled).to_have_count(0)
            await expect(unlimited.locator(".metric-reading")).to_have_text("USD 3 / 無制限")
            await expect(unlimited.get_by_role("progressbar")).to_have_count(0)
            await expect(unlimited.locator(".metric-warning")).to_have_count(0)
            await expect(unlimited).not_to_contain_text("見込み")

            amount = shared.locator(".metric-reading")
            await expect(shared).not_to_contain_text("￥")
            await amount.hover()
            assert "約￥2,025" in await measure(amount, "node => getComputedStyle(node, '::after').content")
            await page.keyboard.press("Escape")
            assert await measure(amount, "node => getComputedStyle(node, '::after').content") == "none"
            await expect(page.locator("#usage-payg")).not_to_contain_text("次の区切り")
            if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                await page.locator("#usage-workspace").screenshot(path=Path(directory) / f"usage-payg-format-{width}.png")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_payg_rows_without_a_known_week_show_no_period(screen_harness: _ScreenHarness) -> None:
    local = {
        "claude": {"budget_usd": 20, "unlimited": False, "used_usd": 25, "account": "", "peers": []},
        "codex": {"budget_usd": 20, "unlimited": False, "used_usd": 5, "account": "", "peers": []},
    }
    page = screen_harness.page
    expect = playwright.async_api.expect
    await _route_payg(page, local, {})
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    claude = page.locator('[data-payg-engine="claude"] .payg-host-row')
    codex = page.locator('[data-payg-engine="codex"] .payg-host-row')
    await expect(codex.locator(".metric-percent")).to_have_text("25%")
    for row in (claude, codex):
        parts = await _row_parts(row)
        assert parts["ticks"] == 0
        assert parts["marker"] is None
        assert parts["reset"] == []
        assert parts["progress"]
    await expect(claude.locator(".metric-warning")).to_have_text("上限に到達")
    await expect(codex.locator(".metric-warning")).to_have_count(0)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("reason", ["", "取得失敗"])
async def test_empty_payg_groups_are_hidden(screen_harness: _ScreenHarness, reason: str) -> None:
    page = screen_harness.page
    zero = {"usage_state": "zero", "budget_usd": 0, "used_usd": 0, "unlimited": False}
    shared = {**zero, "account": "team", "week_start": datetime.datetime.now(datetime.UTC).isoformat()}
    local = {"codex": shared, "claude": {**shared, "reason": reason, "account": ""}, "gemini": shared}
    remote = {
        "codex": {**shared, "budget_usd": 20 if reason else 0},
        "claude": shared,
        "gemini": {**shared, "reason": reason},
    }
    await _route_payg(page, local, {"peer": remote})
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-payg")
    expect = playwright.async_api.expect
    await expect(page.locator("#usage-refresh")).to_be_enabled()
    if reason:
        await expect(section).not_to_contain_text(reason)
        await expect(section.locator(".payg-host-row")).to_have_count(1)
        await expect(section).not_to_contain_text("設定不一致")
        await expect(section.locator(".metric-track")).to_have_count(1)
        await expect(section).to_contain_text("次回リセット")
    else:
        await expect(section).to_be_hidden()


@routed_responses
@pytest.mark.cpu_limit(3.5, reason="13通りのGemini従量課金の表示条件を同じサーバーとブラウザーで順に検証する。")
@pytest.mark.asyncio(loop_scope="session")
async def test_unused_gemini_payg_is_hidden_per_host(screen_harness: _ScreenHarness) -> None:
    await screen_harness.prepare_values()
    page = screen_harness.page
    cases = (
        "all-unused",
        "one-used",
        "no-key",
        "shared-failed",
        "legacy-peer",
        "tiny",
        "yen",
        "shared-yen",
        "unknown",
        "positive-budget",
        "unlimited",
        "old",
        "mixed",
    )
    for case in cases:
        try:
            await _verify_unused_gemini_payg(screen_harness, page, case)
            await assert_screen_layout(page)
        except BaseException as error:
            error.add_note(f"条件: {case}")
            raise
        finally:
            await page.unroute_all(behavior="ignoreErrors")


async def _verify_unused_gemini_payg(screen_harness: _ScreenHarness, page: playwright.async_api.Page, case: str) -> None:
    week = datetime.datetime.now(datetime.UTC).isoformat()
    unused = {"budget_usd": 0, "used_usd": 0, "unlimited": False, "account": "", "week_start": week, "usage_state": "zero"}
    local = {"gemini": unused}
    remote: dict[str, dict] = {"stheno": {"gemini": unused}, "circe": {"gemini": unused}}
    if case == "no-key":
        local = {"gemini": {**unused, "budget_usd": 20, "key_configured": False}}
    if case == "one-used":
        remote["stheno"] = {"gemini": {**unused, "used_usd": 1.2, "usage_state": "positive"}}
    if case == "shared-failed":
        local = {"gemini": {**unused, "account": "team"}}
        remote = {
            "stheno": {"gemini": {**unused, "account": "team"}},
            "circe": {
                "gemini": {**unused, "account": "team", "reason": "agyの使用量を取得できません。", "usage_state": "unknown"}
            },
        }
    fetched = None
    if case in ("legacy-peer", "mixed"):
        legacy = {key: value for key, value in unused.items() if key != "usage_state"}
        if case == "mixed":
            local = {"gemini": {**unused, "account": "team", "used_usd": 2, "usage_state": "positive"}}
            legacy["account"] = "team"
        remote["circe"] = {"gemini": {**legacy, "omittable": True}}
    if case in ("yen", "shared-yen"):
        account = "team" if case == "shared-yen" else ""
        local = {"gemini": {**unused, "budget_usd": 10 if account else 0, "account": account}}
        remote["circe"] = {
            "gemini": {**unused, "budget_usd": 10, "account": account, "used_usd": 0.4, "usage_state": "positive"}
        }
    if case == "tiny":
        remote["circe"] = {"gemini": {**unused, "budget_usd": 10, "usage_state": "positive"}}
    if case == "unknown":
        remote["circe"] = {
            "gemini": {
                **unused,
                "usage_state": "unknown",
                "budget_usd": 20,
                "reason": "agyの記録に、使用量か単価を読めない応答があります。",
            }
        }
    if case == "positive-budget":
        remote["circe"] = {"gemini": {**unused, "budget_usd": 2}}
    if case == "unlimited":
        remote["circe"] = {"gemini": {**unused, "budget_usd": None, "unlimited": True}}
    if case == "old":
        fetched = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=2)
    await _route_payg(page, local, remote, fetched)
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    await expect(page.locator("#usage-refresh")).to_be_enabled()
    gemini = page.locator('[data-payg-engine="gemini"]')
    rows = gemini.locator(".payg-host-row")
    if case not in ("tiny", "yen", "shared-yen", "unknown", "positive-budget", "unlimited"):
        await expect(rows).to_have_count(0)
        await expect(gemini).to_be_hidden()
        await expect(page.locator("#usage-payg")).not_to_contain_text("単価のあるモデルの使用量")
    else:
        await expect(rows).to_have_count(1)
        await expect(rows).to_contain_text("circe")
        if case == "tiny":
            await expect(rows).to_contain_text("USD 1未満")
            await expect(rows.locator(".metric-reading")).not_to_have_attribute("data-tooltip", re.compile(".+"))
        if case in ("yen", "shared-yen"):
            await expect(rows.locator(".metric-reading")).to_have_attribute("data-tooltip", re.compile("約.*60"))
        if case == "unknown":
            await expect(rows).to_contain_text("不明 / USD 20")
            await expect(rows).to_contain_text("不明")
            await expect(rows).not_to_contain_text("使用量か単価を読めない")


@routed_responses
@pytest.mark.parametrize(("widths", "payg_engines"), [((1440, 899, 390), 1), ((1440,), 3)])
@pytest.mark.asyncio(loop_scope="session")
async def test_payg_card_width_aligns_with_subscription_columns_and_wraps_when_more(
    screen_harness: _ScreenHarness,
    monkeypatch: pytest.MonkeyPatch,
    widths: tuple[int, ...],
    payg_engines: int,
) -> None:
    now = time.time()
    windows = [
        usage_observation.QuotaWindow(
            "codex",
            "fixture-codex",
            "codex:primary",
            40,
            now + 3.5 * 86400,
            now,
            contract="promax",
            duration_seconds=7 * 86400,
        )
    ]
    usage_settings.record_metadata("codex", {"account": "fixture-codex", "contract": "promax", "reset_available_count": 0})
    usage_settings.record_metadata("claude", {"account": "fixture-claude", "contract": "team"})
    windows.append(
        usage_observation.QuotaWindow(
            "claude",
            "fixture-claude",
            "weekly_all",
            50,
            now + 3.5 * 86400,
            now,
            contract="team",
            duration_seconds=7 * 86400,
        )
    )
    usage_observation.observe(windows)
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {"refresh_context": usage_settings.context_id()})
    end = (datetime.datetime.fromtimestamp(now, datetime.UTC) + datetime.timedelta(days=3.5)).isoformat()
    active_budget = {
        "budget_usd": 20,
        "unlimited": False,
        "used_usd": 0,
        "usage_state": "zero",
        "account": "",
        "resets_at": end,
        "peers": [],
    }
    off_budget = {
        "budget_usd": 0,
        "unlimited": False,
        "used_usd": 0,
        "usage_state": "zero",
        "account": "",
        "resets_at": end,
        "peers": [],
    }
    local = {
        "claude": active_budget,
        "codex": active_budget if payg_engines >= 2 else off_budget,
        "gemini": active_budget if payg_engines >= 3 else off_budget,
    }
    page = screen_harness.page
    expect = playwright.async_api.expect
    await _route_payg(page, local, {})
    await screen_harness.prepare_values()
    for width in widths:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/usage")
            sub_cards = page.locator("#usage-content > .metric-section:not([hidden])")
            payg_cards = page.locator("#usage-payg > .metric-columns > .metric-section:not([hidden])")
            await expect(sub_cards).to_have_count(2)
            await expect(payg_cards).to_have_count(payg_engines)
            await expect(payg_cards.first.locator(".metric-reading")).to_have_text("USD 0 / 20")

            boxes = await page.evaluate(
                """() => ({
                    sub: [...document.querySelectorAll('#usage-content > .metric-section:not([hidden])')].map(n => {
                        const r = n.getBoundingClientRect();
                        return {left: r.left, width: r.width, top: r.top, bottom: r.bottom};
                    }),
                    payg: [...document.querySelectorAll(
                        '#usage-payg > .metric-columns > .metric-section:not([hidden])')].map(n => {
                        const r = n.getBoundingClientRect();
                        return {left: r.left, width: r.width, top: r.top, bottom: r.bottom};
                    }),
                })"""
            )
            assert abs(boxes["payg"][0]["left"] - boxes["sub"][0]["left"]) <= 1.0, boxes
            assert abs(boxes["payg"][0]["width"] - boxes["sub"][0]["width"]) <= 1.0, boxes
            if width == 1440:
                assert boxes["payg"][0]["width"] < 750, boxes
            if payg_engines == 3 and width == 1440:
                assert abs(boxes["payg"][1]["left"] - boxes["sub"][1]["left"]) <= 1.0, boxes
                assert boxes["payg"][2]["top"] >= boxes["payg"][0]["bottom"], boxes
