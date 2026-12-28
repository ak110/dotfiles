import asyncio
import threading
import time

import playwright.async_api
import pytest

from agent_toolkit._atk import antigravity_usage, config_settings, usage_failures, usage_refresh
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import usage_observation, usage_settings
from agent_toolkit._testing import isolation
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    press_usage_refresh,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser, pytest.mark.asyncio(loop_scope="session")]


@pytest.fixture(autouse=True)
def _real_usage_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    isolation.allow_usage_refresh(monkeypatch)


@pytest.mark.parametrize("crossed_reset", [False, True])
async def test_claude_report_and_sdk_windows_render_once(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, crossed_reset: bool
) -> None:
    now = int(time.time()) // 60 * 60
    day = 86400
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: usage_refresh.RefreshResult([]))
    usage_settings.record_metadata("claude", {"account": "local-claude", "contract": "max"})
    with monkeypatch.context() as earlier:
        earlier.setattr(usage_refresh.time, "time", lambda: now - 60)
        usage_refresh.record_claude_report(
            {
                "rate_limits": {
                    "limits": [
                        {"kind": "weekly_all", "percent": 80, "resets_at": now - 20 if crossed_reset else now + day},
                        {"kind": "weekly_new_kind", "percent": 20, "resets_at": now + day},
                    ]
                }
            },
            contract="max",
        )
    with monkeypatch.context() as later:
        later.setattr(usage_refresh.time, "time", lambda: now + 1)
        usage_refresh.record_claude_event(
            {
                "rateLimitType": "seven_day",
                "status": "allowed" if crossed_reset else "rejected",
                "resetsAt": now + (7 if crossed_reset else 1) * day - (20 if crossed_reset else 0),
            }
        )
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    rows = page.locator("#usage-content article.metric-row")
    await expect(rows).to_have_count(2)
    unknown = rows.filter(has=page.get_by_role("heading", name="weekly_new_kind", exact=True))
    await expect(unknown).to_contain_text("期間")
    await expect(unknown.locator(".metric-tick")).to_have_count(0)
    weekly = rows.filter(has=page.locator(".metric-tick"))
    await expect(weekly).to_have_count(1)
    if crossed_reset:
        await expect(weekly.locator(".metric-percent")).to_have_text("不明")
        await expect(weekly).not_to_contain_text("見込みは出せません")
        await expect(weekly.get_by_role("progressbar")).to_have_count(0)
    else:
        await expect(weekly).to_contain_text("上限に到達")
        await expect(weekly.get_by_role("progressbar")).to_have_attribute("value", "80")


async def test_antigravity_distinguishes_missing_from_expired_usage(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    buckets = [
        {
            "group": "Gemini Models",
            "name": name,
            "duration_seconds": duration,
            "remaining_fraction": fraction,
            "resets_at": resets_at,
        }
        for name, duration, fraction, resets_at in (
            ("Weekly Remaining", 7 * 86400, 0.4, now + 3600),
            ("Five Hour Limit Remaining", 5 * 3600, 0.6, now + 3600),
            ("Missing", None, None, now + 3600),
            ("Expired", None, 0.2, now - 3600),
        )
    ]
    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", lambda: buckets)
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_kwargs: {"refresh_failures": []})
    page = screen_harness.page
    await screen_harness.prepare_values()
    for width in [1440, 390]:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/usage")
            expect = playwright.async_api.expect
            card = page.get_by_role("region", name="Antigravity", exact=True)
            rows = card.locator("article.metric-row")
            await expect(rows).to_have_count(4)
            short = rows.filter(has=page.get_by_role("heading", name="5時間", exact=True))
            await expect(short.locator(".metric-tick")).to_have_count(4)
            await expect(short.locator(".metric-marker")).to_contain_text("期間の経過")
            weekly = rows.filter(has=page.get_by_role("heading", name="週", exact=True))
            await expect(weekly.get_by_role("progressbar")).to_have_attribute("value", "60")
            await expect(card.locator("summary")).to_have_count(0)
            await expect(card).not_to_contain_text("観測")
            for title in ("Missing", "Expired"):
                row = rows.filter(has=page.get_by_role("heading", name=title, exact=True))
                await expect(row.get_by_role("progressbar")).to_have_count(0)
                await expect(row).not_to_contain_text("使用率")
            async with page.expect_response("**/api/usage/refresh"):
                await page.get_by_role("button", name="再取得").evaluate("node => node.click()")
            await expect(page.locator("#usage-antigravity-loading")).to_be_hidden()


@routed_responses
async def test_antigravity_follows_the_clock_and_disappears_without_data(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    now = int(time.time())
    bucket = {
        "group": "Gemini Models",
        "name": "Five Hour Limit Remaining",
        "duration_seconds": 5 * 3600,
        "remaining_fraction": 0.4,
        "resets_at": now + 1800,
    }
    antigravity: dict | None = {"windows": [bucket], "observed_at": now}

    async def usage(route: playwright.async_api.Route) -> None:
        await route.fulfill(json={"windows": [], "metadata": {}, "antigravity": antigravity})

    await page.route("**/api/usage", usage)
    await page.route("**/api/usage/refresh", usage)
    await page.clock.set_fixed_time(now)
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    card = page.get_by_role("region", name="Antigravity", exact=True)
    await expect(card.get_by_role("progressbar")).to_have_attribute("value", "60")
    await expect(card).to_contain_text("期間の経過 90%")
    heading = card.get_by_role("heading", name="5時間", exact=True)
    await heading.focus()
    await heading.evaluate("node => { window.quotaHeading = node; }")
    refresh = page.locator("#usage-refresh")

    async def reload() -> None:
        async with page.expect_response("**/api/usage/refresh"):
            await refresh.evaluate("node => node.click()")
        await expect(refresh).to_be_enabled()

    await reload()
    assert await heading.evaluate("node => node === window.quotaHeading")
    await page.clock.set_fixed_time(now + 900)
    await reload()
    await expect(card).to_contain_text("期間の経過 95%")
    await expect(heading).to_be_focused()
    await page.clock.set_fixed_time(now + 2000)
    await reload()
    await expect(card.get_by_role("progressbar")).to_have_count(0)
    await expect(card.locator(".metric-percent")).to_have_count(0)
    await expect(card.locator(".metric-details dd")).to_have_text("不明")
    antigravity = None
    await reload()
    await expect(page.locator("#usage-antigravity")).to_be_hidden()
    await expect(refresh).to_be_focused()


async def test_antigravity_shows_forecast_and_reached_like_other_engines(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    day = 86400
    buckets = [
        {
            "group": "Gemini Models",
            "name": name,
            "duration_seconds": duration,
            "remaining_fraction": fraction,
            "resets_at": resets_at,
        }
        for name, duration, fraction, resets_at in (
            ("Weekly Remaining", 7 * day, 0.2, now + 4 * day),
            ("Five Hour Limit Remaining", 5 * 3600, 0.0, now + 3600),
            ("Daily Requests", None, 0.0, now + 3600),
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
            rows = card.locator("article.metric-row")
            await expect(rows).to_have_count(3)
            weekly = rows.filter(has=page.get_by_role("heading", name="週", exact=True))
            await expect(weekly.locator("p.metric-warning")).to_contain_text("上限に達する見込み: ")
            await expect(weekly.get_by_role("progressbar")).to_have_attribute("data-warning", "")
            short = rows.filter(has=page.get_by_role("heading", name="5時間", exact=True))
            await expect(short.locator("p.metric-warning")).to_have_text("上限に到達")
            await expect(short.get_by_role("progressbar")).to_have_attribute("data-warning", "")
            unknown = rows.filter(has=page.get_by_role("heading", name="Daily Requests", exact=True))
            await expect(unknown.locator(".metric-percent")).to_have_text("100%")
            await expect(unknown.locator("p.metric-warning")).to_have_count(0)
            await expect(unknown.get_by_role("progressbar")).not_to_have_attribute("data-warning", "")


@routed_responses
async def test_missing_usage_still_reports_only_a_current_rejection(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    now = time.time()

    async def observation(route: playwright.async_api.Route) -> None:
        await route.fulfill(
            json={
                "windows": [
                    {
                        "engine": "claude",
                        "scope": scope,
                        "window_id": "five_hour",
                        "used_percent": None,
                        "rejected": rejected,
                        "duration_seconds": 18000,
                        "observed_at": now - 240,
                        "resets_at": None if offset is None else now + offset,
                    }
                    for scope, rejected, offset in (
                        ("rejected", True, 3600),
                        ("missing", False, 3600),
                        ("expired", True, -120),
                        ("unscheduled", False, None),
                    )
                ],
                "metadata": {},
                "last_refresh_at": now - 240,
            }
        )

    await page.route("**/api/usage", observation)
    await page.route("**/api/usage/refresh", observation)
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    rows = page.locator('.metric-row:has(h5[id^="usage-claude-quota"])')
    expect = playwright.async_api.expect
    await expect(rows).to_have_count(3)
    await expect(rows.filter(has=page.locator('h5[id*="%22expired%22"]'))).to_have_count(0)
    for scope, reached in (("rejected", True), ("missing", False)):
        row = rows.filter(has=page.locator(f'h5[id*="%22{scope}%22"]'))
        await expect(row.locator(".metric-percent")).to_have_text("不明")
        await expect(row.get_by_role("progressbar")).to_have_count(0)
        await expect(row.locator("summary")).to_have_count(0)
        await expect(row.get_by_text("次回リセット", exact=True)).to_be_visible()
        await expect(row.get_by_text("上限に到達", exact=True)).to_have_count(int(reached))
        await expect(row.locator('.metric-track[data-period="five-hour"]')).to_have_count(1)
    unscheduled = rows.filter(has=page.locator('h5[id*="%22unscheduled%22"]'))
    await expect(unscheduled.locator(".metric-percent")).to_have_text("不明")
    await expect(unscheduled.get_by_text("次回リセット", exact=True)).to_be_visible()
    await expect(unscheduled.locator(".metric-details dd")).to_have_text("不明")


async def test_reset_inventory_distinguishes_zero_and_missing(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage_refresh.record_codex(
        {
            "ordinaryUsageAllowed": False,
            "spendControlReached": True,
            "rateLimitReachedType": "weekly",
            "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
            "rateLimitResetCredits": {
                "availableCount": 0,
                "credits": [
                    {"status": "used", "resetType": "codexRateLimits"},
                    {"status": "available", "resetType": "codexRateLimits"},
                ],
            },
        },
        account="fixture",
        contract="pro",
    )

    def refresh(**_kwargs):
        usage_refresh.record_codex({}, account="fixture", contract="pro")
        return usage_refresh.RefreshResult([])

    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: usage_refresh.RefreshResult([]))
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    inventory = page.locator("dl > div").filter(has=page.get_by_text("在庫", exact=True))
    balance = page.locator("dl > div").filter(has=page.get_by_text("クレジット残高", exact=True))
    await expect(inventory.locator("dd")).to_have_text("0回")
    await expect(balance).to_have_count(0)
    await expect(page.get_by_text("Codexの利用枠 · 使用済み", exact=True)).to_have_count(0)
    await expect(page.get_by_text("Codexの利用枠 · 利用可能", exact=True)).to_have_count(0)
    for label in ("通常利用", "支出上限", "上限に達した枠"):
        await expect(page.get_by_text(label, exact=True)).to_have_count(0)
    monkeypatch.setattr(usage_refresh, "refresh", refresh)
    await press_usage_refresh(page)
    await expect(inventory).to_have_count(0)
    await expect(balance).to_have_count(0)
    await expect(page.get_by_text("期限は取得できません。")).to_have_count(0)


@pytest.mark.cpu_limit(0.75, reason="更新操作で複数モデルとClaudeの各状態を実ブラウザーで照合する。CI実測は0.509秒。")
async def test_model_quota_displays_names_and_claude_states_after_refresh(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(time.time())
    reset = now + 3 * 86400
    scope = {"model": {"display_name": "Fable"}, "surface": "CLI"}
    usage_settings.record_metadata("claude", {"account": "local-claude", "contract": "max"})
    usage_refresh.record_claude_report(
        {
            "rate_limits": {
                "limits": [
                    {"kind": "weekly_all", "percent": 5, "resets_at": reset, "group": "weekly", "severity": "normal"},
                    {
                        "kind": "weekly_scoped",
                        "percent": 22,
                        "resets_at": reset,
                        "scope": scope,
                        "group": "weekly",
                        "severity": "warning",
                        "is_active": False,
                    },
                    {"kind": "weekly_scoped", "percent": 40, "scope": "broken", "resets_at": reset},
                    {"kind": "weekly_scoped", "percent": 35, "scope": {"surface": "CLI"}, "resets_at": reset},
                    {"kind": "seven_day_overage_included", "percent": 30, "resets_at": reset, "is_active": True},
                ]
            }
        },
        contract="max",
    )
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: usage_refresh.RefreshResult([]))
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    rows = page.locator("#usage-content article.metric-row")
    name = "週 · Fable（CLI）"
    model = rows.filter(has=page.get_by_role("heading", name=name, exact=True))
    for refresh in (False, True):
        if refresh:
            await press_usage_refresh(page)
        await expect(model).to_have_count(1)
        await expect(model).to_be_visible()
        await expect(rows.get_by_text("提供元がこの枠に警告を返しました。", exact=True)).to_have_count(0)
        await expect(page.get_by_text("無効 · 提供元の警告あり", exact=True)).to_have_count(0)
        await expect(rows.get_by_text("display_name", exact=False)).to_have_count(0)
        await expect(rows.get_by_role("heading", name="週 · 対象不明")).to_be_visible()
        await expect(rows.get_by_role("heading", name="週 · 全体")).to_be_visible()
        await expect(rows.get_by_role("heading", name="週の利用枠（追加利用分を含む）")).to_be_visible()

    await page.set_viewport_size({"width": 320, "height": 720})
    await press_usage_refresh(page)
    await expect(model).to_be_visible()
    await expect(page.get_by_role("checkbox", name="手動リセットを推奨する")).to_have_count(0)


async def test_failed_refresh_displays_newer_independent_observation(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    now = int(time.time())

    def observe(percent: int, observed_at: int) -> None:
        usage_observation.observe(
            [
                usage_observation.QuotaWindow(
                    "codex", "fixture", "codex:primary", percent, now + 7200, observed_at, duration_seconds=18000
                )
            ],
        )

    def refresh(**_kwargs):
        assert release.wait()
        return usage_refresh.RefreshResult([usage_failures.without_reason("codex")])

    usage_settings.record_metadata("codex", {"account": "fixture"})
    observe(20, now - 7200)
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: usage_refresh.RefreshResult([]))
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    status = page.locator("#update-status")
    await expect(status).to_be_hidden()
    await expect(page.get_by_role("progressbar")).to_have_attribute("value", "20")
    monkeypatch.setattr(usage_refresh, "refresh", refresh)
    try:
        await press_usage_refresh(page)
        await expect(page.get_by_role("button", name="再取得")).to_be_disabled()
        observe(45, now)
    finally:
        release.set()
    await expect(status).to_contain_text("利用枠を取得できません。")
    await expect(page.get_by_role("progressbar")).to_have_attribute("value", "45")
    await expect(page.get_by_text("取得失敗: Codex:", exact=False)).to_have_count(0)
    await expect(page.locator("#usage-content .metric-row")).not_to_contain_text("1時間以上前")


@pytest.mark.cpu_limit(
    0.65,
    reason="実Chromium・HTTPでのナビゲーションを測る。共有ブラウザーの準備と終了は全体上限だけに計上する",
    call_limit=0.65,
)
async def test_main_navigation_opens_local_usage_without_duplicate_settings_link(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    config_settings.save_config({"remote_hosts": '["fixture-remote"]'})
    snapshot = {
        "settings": {},
        "paths": {},
        "usage": [{"engine": "codex", "window_id": "fixture-remote-window", "used_percent": 57}],
    }
    monkeypatch.setattr(config_access, "remote_snapshot", lambda _host, **_kwargs: (snapshot, None))
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: usage_refresh.RefreshResult([]))
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await page.get_by_role("navigation", name="設定の分類").get_by_text("接続・利用枠", exact=True).click()
    settings = page.locator("#screen-settings")
    await expect(settings).not_to_contain_text("fixture-remote-window")
    navigation_started = time.monotonic()
    await expect(settings.get_by_role("link", name="利用枠の使用率とリセット権を見る")).to_have_count(0)
    await settings.get_by_role("navigation", name="画面").get_by_role("link", name="利用枠", exact=True).click()
    usage = page.locator("#screen-usage")
    await expect(usage.get_by_role("button", name="再取得")).to_be_enabled()
    await expect(usage).not_to_contain_text("fixture-remote-window")
    request.node.user_properties.append(("usage_settings_navigation_seconds", time.monotonic() - navigation_started))


@pytest.mark.parametrize(
    ("contract", "session_active", "expected_headings", "absent_headings"),
    [
        ("team", True, ["5時間 · 全体", "週 · 全体", "週 · Fable"], []),
        ("team", False, ["5時間 · 全体", "週 · 全体", "週 · Fable"], []),
        ("max", None, ["週 · 全体", "週 · Fable"], ["5時間 · 全体"]),
    ],
    ids=["team_session_active", "team_weekly_active", "max"],
)
async def test_claude_team_and_max_reports_display_all_observed_windows(
    screen_harness: _ScreenHarness,
    monkeypatch: pytest.MonkeyPatch,
    contract: str,
    session_active: bool | None,
    expected_headings: list[str],
    absent_headings: list[str],
) -> None:
    now = int(time.time())
    fable = {"model": {"display_name": "Fable"}, "surface": None}
    weekly_reset = now + 3 * 86400
    rows: list[tuple[str, str, int, int, object, bool]] = [
        ("weekly_all", "weekly", 69, weekly_reset, None, not session_active),
        ("weekly_scoped", "weekly", 32, weekly_reset, fable, False),
    ]
    if session_active is not None:
        rows.insert(0, ("session", "session", 58, now + 3 * 3600, None, session_active))
    limits = [
        {"kind": k, "group": g, "percent": p, "resets_at": r, "scope": s, "severity": "normal", "is_active": a}
        for k, g, p, r, s, a in rows
    ]
    usage_settings.record_metadata("claude", {"account": "local-claude", "contract": contract})
    usage_refresh.record_claude_report({"rate_limits": {"limits": limits}}, contract=contract)
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: usage_refresh.RefreshResult([]))
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    cards = page.locator("#usage-content article.metric-row")
    await expect(cards).to_have_count(len(expected_headings))
    for heading in expected_headings:
        await expect(cards.get_by_role("heading", name=heading, exact=True)).to_be_visible()
    for heading in absent_headings:
        await expect(cards.get_by_role("heading", name=heading, exact=True)).to_have_count(0)
    await expect(page.locator("#usage-attention").get_by_text("無効", exact=False)).to_have_count(0)


@routed_responses
async def test_refresh_keeps_keyboard_focus_while_and_after_refreshing(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_: {})
    page = screen_harness.page
    expect = playwright.async_api.expect
    release = asyncio.Event()
    release.set()
    requests = 0

    async def held(route: playwright.async_api.Route) -> None:
        nonlocal requests
        requests += 1
        await release.wait()
        await route.continue_()

    await page.route("**/api/usage/refresh", held)
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    refresh = page.locator("#usage-refresh")
    await expect(refresh).not_to_have_attribute("aria-busy", "true")
    before = requests
    release.clear()
    try:
        await refresh.focus()
        await refresh.press("Enter")
        await expect(refresh).to_have_text("再取得")
        await expect(refresh).to_have_attribute("aria-busy", "true")
        await expect(refresh).to_be_disabled()
        await expect(refresh).to_be_focused()
        await refresh.press("Enter")
        await refresh.evaluate("node => node.click()")
        await expect(refresh).to_be_focused()
    finally:
        release.set()
    await expect(refresh).to_have_text("再取得")
    await expect(refresh).not_to_have_attribute("aria-busy", "true")
    await expect(refresh).to_be_enabled()
    await expect(refresh).to_be_focused()
    assert requests == before + 1
