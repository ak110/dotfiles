import asyncio
import contextlib
import datetime
import json
import os
import pathlib
import re
import threading
import time
from collections.abc import Generator
from typing import Literal

import playwright.async_api
import pytest

from agent_toolkit._atk import antigravity_usage, usage_failures, usage_refresh
from agent_toolkit._common import usage_observation, usage_settings
from agent_toolkit._testing.config_support import _main
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _pause_clock,
    _step_read_retry,
    press_usage_refresh,
    retry_pressed,
    watch_retry_presses,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]


@pytest.mark.cpu_limit(
    0.7,
    reason="実ブラウザーで取得障害の前後に、キーボードで利用枠へ移動して観測値を保てるか確かめる",
)
@pytest.mark.asyncio(loop_scope="session")
async def test_usage_displays_observations_and_refresh_failure_without_losing_values(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    day = 86400
    usage_settings.record_metadata("codex", {"account": "fixture-account", "contract": "promax", "reset_available_count": 0})
    usage_observation.observe(
        [
            usage_observation.QuotaWindow(
                "codex",
                "fixture-account",
                "codex:primary",
                80,
                now + 3.5 * day,
                now,
                contract="promax",
                duration_seconds=7 * day,
            )
        ],
    )
    started = threading.Event()
    release = threading.Event()

    def refresh_for_display(*, force: bool = False, **_kwargs):
        if force:
            started.set()
            if not release.wait():
                raise TimeoutError
        return {
            "refresh_context": usage_settings.context_id(),
            "last_refresh_at": time.time(),
            "refresh_failures": ["Codex: 接続できない"] if started.is_set() else [],
        }

    monkeypatch.setattr(usage_refresh, "refresh_for_display", refresh_for_display)
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    screen = page.locator("#screen-usage")
    await expect(page.locator("#update-status")).to_be_hidden()
    await expect(screen.get_by_role("progressbar", name="週 · 第1枠の使用率")).to_have_attribute("value", "80")
    await expect(screen.locator("#usage-content .metric-tick")).to_have_count(6)
    await expect(screen.locator("#usage-content .metric-warning")).to_contain_text("上限に達する見込み")
    await expect(screen).to_contain_text("0回")
    await expect(screen).not_to_contain_text("fixture-account")
    await expect(screen.locator("#usage-attention")).to_have_count(0)
    await expect(screen.locator("#usage-content .metric-row")).not_to_contain_text("観測")
    try:
        await press_usage_refresh(page)
        button = screen.locator("#usage-refresh")
        await expect(button).to_have_text("再取得")
        await expect(button).to_be_disabled()
        await expect(button).to_have_attribute("aria-busy", "true")
        assert await measure(button, "node => getComputedStyle(node, '::before').content !== 'none'")
        await expect(screen.get_by_role("progressbar")).to_be_visible()
    finally:
        release.set()
    await expect(page.locator("#update-status")).to_contain_text("利用枠を取得できません。")
    await expect(page.locator("#update-status")).to_contain_text("表示は最新でないことがあります。")
    await expect(screen.get_by_text("browser-testの利用枠を取得できません。", exact=True)).to_be_visible()
    await expect(screen.get_by_text("取得失敗: Codex:", exact=False)).to_have_count(0)
    await expect(screen.get_by_role("progressbar")).to_have_attribute("value", "80")
    await expect(screen.get_by_text("codex:primary", exact=True)).to_have_count(0)
    assert started.is_set()
    await expect(page).to_have_url(screen_harness.base_url + "/usage")


@contextlib.contextmanager
def _process_timezone(name: str) -> Generator[None]:
    previous = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


@pytest.mark.parametrize("failure_context", ["current", "other", "recovered"])
@pytest.mark.asyncio(loop_scope="session")
async def test_cli_and_web_quota_rows_show_the_same_observations(
    screen_harness: _ScreenHarness,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure_context: str,
) -> None:
    now = time.time()
    for engine in ("claude", "codex"):
        usage_settings.record_metadata(engine, {"account": f"fixture-{engine}", "contract": "plan"})
    count = {"current": 2, "other": 0, "recovered": None}[failure_context]
    usage_settings.record_metadata("codex", {"reset_available_count": count})
    window = usage_observation.QuotaWindow
    usage_observation.observe(
        [
            window(
                "codex", "fixture-codex", "codex:secondary", 80.5, now + 5000, now, contract="plan", duration_seconds=604800
            ),
            window("claude", "fixture-claude", "weekly_all", 32, now + 4000, now - 120, contract="plan"),
            window("codex", "fixture-codex", "codex:primary", 10, now + 3000, now, contract="plan", duration_seconds=18000),
        ],
    )
    usage_observation.observe(
        [window("claude", "fixture-claude", "weekly_all", None, now + 4000, now, contract="plan")],
    )
    context = usage_settings.context_id()
    settings = {
        **usage_settings.read_settings(),
        "refresh_context": "previous-context" if failure_context == "other" else context,
        "refresh_failures": [] if failure_context == "recovered" else ["Codex: 接続できない"],
    }
    usage_settings.settings_path().write_text(json.dumps(settings), encoding="utf-8")
    refreshed = (
        settings
        if failure_context == "current"
        else {
            **settings,
            "refresh_context": context,
            "refresh_failures": [],
            "last_refresh_at": now,
        }
    )
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda **_kwargs: refreshed)
    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", lambda: [])
    with _process_timezone("Asia/Tokyo"):
        assert _main(tmp_path, "config", "usage") == 0
    report = capsys.readouterr().out
    cli = re.findall(r"^(.+): 観測残量=([^、]+)、次回リセット=([^、]+)、", report, flags=re.MULTILINE)
    assert len(cli) == 3, report

    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    rows = page.locator("#usage-content .metric-row")
    await playwright.async_api.expect(rows).to_have_count(3)
    browser_rows = await rows.evaluate_all(
        """rows => rows.map(row => {
            const heading = row.closest(".metric-section").querySelector(".metric-provider h3");
            const provider = heading.textContent.replace(/（.*）$/u, "");
            const name = row.querySelector("h5").getAttribute("aria-label");
            const used = row.querySelector("progress").value;
            const recovery = row.querySelector("dd").textContent.split("（")[0];
            return [provider + " · " + name, used, recovery];
        })"""
    )
    assert [tuple(row) for row in browser_rows] == [
        (name, 100 - float(remaining.rstrip("%")), recovery) for name, remaining, recovery in cli
    ]
    await playwright.async_api.expect(rows.first).not_to_contain_text("観測残量")
    codex_recovery = page.locator("#usage-codex-recovery").locator("..")
    inventory = codex_recovery.locator("dt").filter(has_text=re.compile(r"^在庫$")).locator("..").locator("dd")
    if count is None:
        await playwright.async_api.expect(inventory).to_have_count(0)
        assert "Codex リセット権 在庫: 未取得" in report
    else:
        await playwright.async_api.expect(inventory).to_have_text(f"{count}回")
        assert f"Codex リセット権 在庫: {await inventory.inner_text()}" in report
    assert ("取得失敗: Codex: 接続できない" in report) is (failure_context == "current")
    codex_report = next(line for line in report.splitlines() if line.startswith("Codex · 5時間"))
    assert ("前回の使用率の観測" in codex_report) is (failure_context == "current")
    assert ("枠の観測=" in codex_report) is (failure_context != "current")
    codex = rows.filter(has=page.get_by_role("heading", name="5時間 · 第1枠", exact=True))
    await playwright.async_api.expect(
        codex.get_by_role("progressbar", name="5時間 · 第1枠の使用率", exact=True)
    ).to_have_attribute("value", "10")
    await playwright.async_api.expect(page.locator("#usage-content")).not_to_contain_text("観測")
    await playwright.async_api.expect(page.locator("#usage-content summary")).to_have_count(0)
    await playwright.async_api.expect(rows.first.get_by_role("progressbar", name="週 · 全体の使用率")).to_have_attribute(
        "value", "32"
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_usage_is_prepared_before_the_first_screen_switch(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refresh_for_display(*, force: bool = False, **_kwargs):
        return {
            "refresh_context": usage_settings.context_id(),
            "last_refresh_at": time.time(),
            "refresh_failures": [],
            "force": force,
        }

    monkeypatch.setattr(usage_refresh, "refresh_for_display", refresh_for_display)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    async with page.expect_response("**/api/usage"):
        await page.goto(screen_harness.base_url + "/")
    await expect(page.locator("#entry-list .entry-row").first).to_be_visible()
    await expect(page.locator("#screen-usage .metric-section").first).to_be_attached()
    await page.get_by_role("navigation", name="画面").get_by_role("link", name="利用枠").click()
    await expect(page).to_have_title("利用枠 - atk serve")
    await expect(page.locator("#screen-usage .metric-section").first).to_be_visible()
    assert sum(url.endswith("/api/usage/refresh") for url in screen_harness.requests) == 0
    await page.go_back()
    await expect(page).to_have_title("ワークアイテム - atk serve")
    await expect(page.locator("#entry-list .entry-row").first).to_be_visible()
    assert sum(url.endswith("/api/usage/refresh") for url in screen_harness.requests) == 0
    await page.go_forward()
    await expect(page).to_have_title("利用枠 - atk serve")
    await expect(page.locator("#screen-usage")).to_be_visible()
    assert sum(url.endswith("/api/usage/refresh") for url in screen_harness.requests) == 0


def _quota_observation_cases() -> tuple[datetime.datetime, dict[str, object]]:
    fixed_time = datetime.datetime(2026, 11, 27, tzinfo=datetime.UTC)
    now = fixed_time.timestamp()
    week = 7 * 86400
    sample = {"scope": "all", "observed_at": now, "resets_at": now + week / 2, "duration_seconds": week}
    return fixed_time, {
        "windows": [
            dict(sample, engine="claude", window_id="weekly_all", used_percent=32, usage_observed_at=now - 7200),
            dict(sample, engine="codex", window_id="codex:primary", used_percent=80),
            dict(
                sample,
                engine="codex",
                window_id="codex:secondary",
                used_percent=62,
                resets_at=now - 60,
                duration_seconds=18000,
            ),
            dict(sample, engine="codex", window_id="codex:other", used_percent=None, limit_name="観測値なし"),
        ],
        "metadata": {},
        "permissions": [],
        "last_refresh_at": now,
    }


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(("period", "label"), [(7 * 86400, "週"), (30 * 86400, "30日"), (86400, "24時間"), (None, "期間不明")])
async def test_same_period_quota_rows_show_their_own_name_values_and_deadline(
    screen_harness: _ScreenHarness, period: int | None, label: str
) -> None:
    page = screen_harness.page
    now = datetime.datetime(2026, 11, 27, tzinfo=datetime.UTC)
    reset = now.replace(day=28) + datetime.timedelta(seconds=period or 86400)
    sample = {
        "engine": "codex",
        "scope": "all",
        "observed_at": now.timestamp(),
        "duration_seconds": period,
    }
    payload = {
        "windows": [
            dict(sample, window_id="codex:primary", limit_name="共有枠", used_percent=20, resets_at=reset.timestamp()),
            dict(
                sample,
                window_id="codex:secondary",
                limit_name="共有枠",
                used_percent=75,
                resets_at=reset.timestamp() + 86400,
            ),
            dict(sample, window_id="codex:other", limit_name="別枠", used_percent=30, resets_at=reset.timestamp()),
        ],
        "metadata": {"codex": {"reset_available_count": 2}},
        "permissions": [],
        "last_refresh_at": now.timestamp(),
    }
    await page.clock.set_fixed_time(now)
    await page.route("**/api/usage", lambda route: route.fulfill(json=payload))
    await page.route("**/api/usage/refresh", lambda route: route.fulfill(json=payload))
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    for slot, value, deadline in [("第1枠", "20%", reset), ("第2枠", "75%", reset + datetime.timedelta(days=1))]:
        row = page.locator("#usage-content .metric-row").filter(has=page.get_by_text(f"{label} · {slot}", exact=True))
        await expect(row.get_by_text(value, exact=True)).to_be_visible()
        await expect(row.get_by_text(deadline.date().isoformat(), exact=False)).to_be_visible()
    other = page.locator(".metric-quota-group").filter(has=page.get_by_role("heading", name="別枠", exact=True))
    await expect(other.locator("h5")).to_have_text(label)
    await expect(other.locator("h5")).not_to_contain_text("別枠")
    shared = page.locator(".metric-quota-group").filter(has=page.get_by_role("heading", name="共有枠", exact=True))
    await expect(shared.locator("h5")).to_have_text([f"{label} · 第1枠", f"{label} · 第2枠"])
    await expect(page.locator("#usage-codex-recovery + dl")).to_contain_text("2回")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_usage_distinguishes_observation_age_elapsed_and_forecast(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    fixed_time, payload = _quota_observation_cases()
    release = asyncio.Event()

    async def fulfill(route: playwright.async_api.Route) -> None:
        await release.wait()
        await route.fulfill(json=payload)

    expect = playwright.async_api.expect
    await page.clock.set_fixed_time(fixed_time)
    await page.route("**/api/usage", fulfill)
    await page.route("**/api/usage/refresh", fulfill)
    screen = page.locator("#screen-usage")
    loading = screen.get_by_role("progressbar", name="利用枠を取得中", exact=True)
    try:
        await screen_harness.prepare_values()
        await page.goto(screen_harness.base_url + "/usage")
        await expect(loading).to_be_visible()
        await expect(screen.get_by_role("button", name="再取得")).to_be_disabled()
    finally:
        release.set()
    await expect(loading).to_be_hidden()
    await expect(screen.get_by_role("button", name="再取得")).to_be_enabled()

    rows = screen.locator("#usage-content .metric-row")
    fresh = rows.filter(has=page.get_by_role("heading", name="週 · 第1枠", exact=True))
    stale = rows.filter(has=page.get_by_role("heading", name="週 · 全体", exact=True))
    expired = rows.filter(has=page.get_by_role("heading", name="5時間 · 第2枠", exact=True))
    unknown = rows.filter(has=page.get_by_role("heading", name="週 · 観測値なし", exact=True))
    await expect(rows).to_have_count(3)
    await expect(expired).to_have_count(0)
    cases: tuple[tuple[Literal["light", "dark"], int], ...] = (("light", 1280), ("dark", 1280), ("light", 360))
    for color_scheme, width in cases:
        await page.emulate_media(color_scheme=color_scheme)
        await page.set_viewport_size({"width": width, "height": 960})
        await expect(fresh.get_by_role("progressbar", name="週 · 第1枠の使用率")).to_have_attribute("value", "80")
        await expect(fresh.get_by_text("期間の経過 50%", exact=True)).to_be_visible()
        await expect(fresh.locator(".metric-tick")).to_have_count(6)
        await expect(fresh.locator(".metric-tick")).to_have_count(6)
        await expect(fresh.get_by_text("次回リセット", exact=True)).to_be_visible()
        await expect(screen.get_by_text("2026-11-28(土) 06:00", exact=False)).to_have_count(1)
        await expect(fresh.get_by_text("2026-11-28(土) 06:00", exact=False)).to_be_visible()
        await expect(fresh.get_by_text("2026-11-30(月) 21:00", exact=False)).to_be_visible()
        assert await measure(
            fresh.locator(".metric-track"),
            """track => {
            const scale = track.getBoundingClientRect();
            const needle = track.querySelector('.metric-needle').getBoundingClientRect();
            const label = track.querySelector('.metric-marker').getBoundingClientRect();
            return Math.abs(needle.left - scale.left - scale.width / 2) < 1 &&
                label.left >= scale.left && label.right <= scale.right;
        }""",
        )
        await expect(stale.locator("summary")).to_have_count(0)
        await expect(stale.get_by_role("progressbar", name="週 · 全体の使用率")).to_have_attribute("value", "32")
        await expect(unknown).not_to_contain_text("使用率")
        await expect(unknown.get_by_role("progressbar")).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_usage_recovers_without_showing_first_failure(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = 0

    def refresh_for_display(**_kwargs):
        nonlocal attempts
        attempts += 1
        return {
            "refresh_context": usage_settings.context_id(),
            "last_refresh_at": time.time(),
            "refresh_failures": ["Codex: 接続できない"] if attempts == 1 else [],
        }

    monkeypatch.setattr(usage_refresh, "refresh_for_display", refresh_for_display)
    page = screen_harness.page
    await page.clock.install()
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    banner = page.locator("#update-status")
    await playwright.async_api.expect(page.locator("#screen-usage .metric-section").first).to_be_visible()
    await playwright.async_api.expect(banner).to_be_hidden()
    await page.clock.fast_forward(1800)
    await playwright.async_api.expect(page.locator("#screen-usage").get_by_role("button", name="再取得")).to_be_enabled()
    await playwright.async_api.expect(banner).to_be_hidden()
    assert attempts == 2


@routed_responses
@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.asyncio(loop_scope="session")
async def test_repeated_usage_failure_has_only_one_recovery_action(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    attempts = 0

    def refresh_for_display(**_kwargs):
        nonlocal attempts
        attempts += 1
        return {
            "refresh_context": usage_settings.context_id(),
            "last_refresh_at": time.time(),
            "refresh_failures": ["Codex: 一時失敗"] if attempts <= 2 else [],
        }

    monkeypatch.setattr(usage_refresh, "refresh_for_display", refresh_for_display)
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    refresh_calls = 0
    release = asyncio.Event()

    async def hold_refresh(route: playwright.async_api.Route) -> None:
        nonlocal refresh_calls
        refresh_calls += 1
        await release.wait()
        await route.continue_()

    await page.route("**/api/usage/refresh", hold_refresh)
    await screen_harness.prepare_values()
    await _pause_clock(page)
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    banner = page.locator("#update-status")
    await _step_read_retry(page, lambda: attempts)
    await expect(banner).to_contain_text("利用枠を取得できません。")
    assert attempts == 2
    await expect(page.get_by_role("button", name="再取得", exact=True)).to_have_count(1)
    retry = banner.get_by_role("button", name="再取得")
    await retry.focus()
    retry_box = await measured_box(retry)
    links = page.locator("#usage-official-links a").first
    link_box = await measured_box(links)
    assert retry_box and link_box
    try:
        async with page.expect_request("**/api/usage/refresh"):
            await retry.press("Enter")
        await expect(page.locator("#usage-refresh")).to_have_js_property("hidden", False)
        retrying = banner.get_by_role("button", name="再取得")
        await expect(retrying).to_have_attribute("aria-busy", "true")
        await expect(retrying).to_be_disabled()
        await expect(retrying).to_be_focused()
        assert await measured_box(retrying) == retry_box
        assert await measured_box(links) == link_box
        await expect(page.get_by_role("button", name="再取得", exact=True)).to_have_count(1)
        await expect(banner.get_by_role("status")).to_contain_text("再取得しています。")
        await retrying.press("Enter")
        assert refresh_calls == 1
        await links.focus()
        await expect(links).to_be_focused()
    finally:
        release.set()
    # 結果の通知は次の描画で読むため、時計を止めたままでは反映されない。 pyfltr: allow-comment(判断の理由)
    await page.clock.resume()
    await expect(banner).to_be_hidden()
    await expect(page.get_by_role("button", name="再取得", exact=True)).to_be_enabled()
    await expect(links).to_be_focused()
    assert attempts == 3


@routed_responses
@pytest.mark.parametrize("automatic_started", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_usage_retry_reads_the_result_of_an_accepted_refresh(
    screen_harness: _ScreenHarness, automatic_started: bool
) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    await _pause_clock(page)
    await page.goto(screen_harness.base_url + "/usage")
    refresh = page.locator("#usage-refresh")
    await expect(refresh).to_be_enabled()
    posts = 0
    failures = 0
    release = asyncio.Event()

    async def accept(route: playwright.async_api.Route) -> None:
        nonlocal posts
        posts += 1
        await route.fulfill(json={"windows": [], "refreshing": True, "metadata": {"codex": {"reset_available_count": 1}}})

    async def read(route: playwright.async_api.Route) -> None:
        nonlocal failures
        if not posts:
            await route.continue_()
        elif await retry_pressed(page):
            await route.fulfill(json={"windows": [], "refreshing": False, "metadata": {"codex": {"reset_available_count": 2}}})
        else:
            failures += 1
            if failures == 3:
                await release.wait()
            await route.fulfill(status=503, json={"error": "一時失敗"})

    await page.route("**/api/usage/refresh", accept)
    await page.route("**/api/usage", read)
    await refresh.press("Enter")
    stock = page.locator("#usage-codex-recovery + dl")
    await expect(stock).to_contain_text("1回")
    await expect(refresh).to_be_disabled()
    await page.evaluate("document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'usage'}}))")
    await _step_read_retry(page, lambda: failures)
    banner = page.locator("#update-status")
    retry = banner.get_by_role("button", name="再取得")
    await expect(retry).to_be_focused()
    await watch_retry_presses(page)
    try:
        if automatic_started:
            await _step_read_retry(page, lambda: failures, count=3)
        await retry.press("Enter")
    finally:
        release.set()
    await expect(stock).to_contain_text("2回")
    await expect(banner).to_be_hidden()
    await expect(refresh).to_be_enabled()
    await expect(refresh).to_be_focused()
    assert posts == 1


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_usage_failure_moves_the_focus_to_the_only_retry_and_back(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    await page.set_viewport_size({"width": 320, "height": 200})
    await page.goto(screen_harness.base_url + "/usage")
    refresh = page.locator("#usage-refresh")
    await expect(refresh).to_be_enabled()

    pressed = False

    async def fail(route: playwright.async_api.Route) -> None:
        nonlocal pressed
        pressed = pressed or route.request.url.endswith("/refresh")
        # 押す前に自動の読み直しが失敗すると、帯が先に出て、押すボタンが隠れる。 pyfltr: allow-comment(判断の理由)
        if not pressed or await retry_pressed(page):
            await route.continue_()
        else:
            await route.fulfill(status=503, json={"error": "一時失敗"})

    await page.route("**/api/usage", fail)
    await page.route("**/api/usage/refresh", fail)
    await refresh.press("Enter")
    banner = page.locator("#update-status")
    await expect(banner).to_contain_text("利用枠を取得できません。")
    await expect(page.get_by_role("button", name="再取得", exact=True)).to_have_count(1)
    retry = banner.get_by_role("button", name="再取得")
    await expect(retry).to_be_focused()
    await expect(retry).to_be_in_viewport(ratio=1)
    await watch_retry_presses(page)
    await retry.press("Enter")
    await expect(banner).to_be_hidden()
    await expect(refresh).to_be_focused()
    await expect(refresh).to_be_in_viewport(ratio=1)


@pytest.mark.cpu_limit(
    0.8,
    reason="実ブラウザーで提供元別取得の失敗・復旧と、既存の操作が並行できることを確かめる。",
)
@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.asyncio(loop_scope="session")
async def test_antigravity_display_failure_does_not_block_existing_usage(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    mode = "missing"
    blocked = threading.Event()
    release = threading.Event()

    def antigravity():
        if mode == "missing":
            return []
        if mode == "failed":
            blocked.set()
            if not release.wait():
                raise TimeoutError
            raise ValueError("provider fixture failed")
        return [
            {
                "group": "Gemini Models",
                "name": "Weekly Remaining" if width == 1440 else "表示名を変えた週の枠",
                "duration_seconds": 604800,
                "remaining_fraction": 0.4,
                "resets_at": time.time() + 3600,
            }
        ]

    def refresh_for_display(*, force: bool = False, **_kwargs):
        return {
            "refresh_context": usage_settings.context_id(),
            "last_refresh_at": time.time(),
            "refresh_failures": [],
            "force": force,
        }

    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", antigravity)
    monkeypatch.setattr(usage_refresh, "refresh_for_display", refresh_for_display)
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    main = page.locator("#usage-workspace")
    card = main.get_by_role("region", name="Antigravity", exact=True)
    refresh = main.get_by_role("button", name="再取得")
    subscriptions = main.locator("#usage-content")
    headings = subscriptions.locator("h3")
    provider_heading = subscriptions.get_by_role("heading", name="Claude", exact=True)
    await expect(provider_heading).to_be_visible()
    await expect(card).to_have_count(0)

    mode = "available"
    await press_usage_refresh(page)
    await expect(card).to_be_visible()
    await expect(headings).to_have_text(["Claude", "Antigravity"])
    await expect(card.locator(".metric-row h5")).to_have_text("週")
    await expect(card.locator(".metric-percent")).to_have_text("60%")
    await expect(card.get_by_text("観測残量 40%")).to_have_count(0)
    await expect(card.get_by_text(re.compile(r"\d{4}-\d\d-\d\d\(.\) \d\d:\d\d")).filter(visible=True)).to_have_count(1)
    await expect(card.get_by_text("JST")).to_have_count(0)
    await expect(card.locator(".metric-details dd")).to_contain_text("（")

    mode = "failed"
    try:
        await press_usage_refresh(page)
        await asyncio.to_thread(blocked.wait)
        await expect(refresh).to_be_enabled()
        await expect(page.get_by_role("progressbar", name="Antigravityを再取得中")).to_be_visible()
        await expect(card).not_to_contain_text("前回")
        await expect(provider_heading).to_be_visible()
        await expect(card.get_by_text("60%", exact=True)).to_be_visible()
    finally:
        release.set()
    await expect(page.get_by_role("progressbar", name="Antigravityを再取得中")).to_be_hidden()
    await expect(card.locator("summary")).to_have_count(0)
    await expect(card).not_to_contain_text("前回")
    await expect(card).not_to_contain_text("観測")
    await expect(card.get_by_text("60%", exact=True)).to_be_visible()
    await expect(card.get_by_role("progressbar", name="Gemini Models・週の使用率")).to_be_visible()
    await expect(page.locator("#update-status")).to_contain_text("Antigravityの利用枠を取得できません。")
    await expect(page.locator("#update-status")).to_contain_text("表示は最新でないことがあります。")
    await expect(page.locator("#update-status")).to_contain_text("browser-testで「agy」を起動し")

    mode = "available"
    await expect(page.locator("#update-status")).to_be_hidden(timeout=45_000)
    await expect(card.get_by_role("progressbar", name="Gemini Models・週の使用率")).to_be_visible()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_displayed_failure_clears_by_periodic_refresh_after_recovery(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = 0
    recovered = False

    def refresh_for_display(**_kwargs):
        nonlocal attempts
        attempts += 1
        return {
            "refresh_context": usage_settings.context_id(),
            "last_refresh_at": time.time(),
            "refresh_failures": [] if recovered else ["Codex: ValueError: 時間内に応答しませんでした"],
        }

    monkeypatch.setattr(usage_refresh, "refresh_for_display", refresh_for_display)
    page = screen_harness.page
    await _pause_clock(page)
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    expect = playwright.async_api.expect
    banner = page.locator("#update-status")
    await _step_read_retry(page, lambda: attempts)
    await expect(banner).to_contain_text("利用枠を取得できません。")
    assert attempts == 2
    recovered = True
    screen_harness.observations.request("local-usage")
    await page.clock.fast_forward(300_000)
    await page.clock.resume()
    await expect(banner).to_be_hidden()
    await expect(page.locator("#screen-usage").get_by_role("button", name="再取得", exact=True)).to_be_enabled()
    assert attempts == 3


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_antigravity_failure_is_shown_by_the_age_of_its_own_values(screen_harness: _ScreenHarness) -> None:
    now = time.time()
    codex = {
        "engine": "codex",
        "window_id": "codex:primary",
        "scope": "all",
        "used_percent": 20,
        "observed_at": now,
        "resets_at": now + 3600,
        "duration_seconds": 18000,
    }
    quota: dict[str, object] = {
        "group": "Gemini Models",
        "name": "Weekly Remaining",
        "duration_seconds": 604800,
        "remaining_fraction": 0.6,
        "resets_at": now + 3600,
    }
    quotas: list[dict[str, object]] = []
    observed_at = None

    async def usage(route: playwright.async_api.Route) -> None:
        antigravity = {"windows": quotas, "observed_at": observed_at, "stale": True}
        failures = usage_failures.fields([usage_failures.unspecified("agy")])
        payload = {"windows": [codex], **failures, "manual": False, "antigravity": antigravity}
        response = await route.fetch()
        await route.fulfill(json={**await response.json(), **payload})

    page = screen_harness.page
    await page.route("**/api/usage", usage)
    expect = playwright.async_api.expect
    notice = page.locator("#update-status")
    await page.goto(screen_harness.base_url + "/usage")
    await expect(notice).to_contain_text("Antigravityの利用枠を取得できません。")
    quotas = [quota]
    observed_at = now - 7200
    await page.reload()
    await expect(page.locator("#usage-antigravity")).to_contain_text("40%")
    await expect(notice).to_contain_text("Antigravityの利用枠を取得できません。")
    observed_at = now - 60
    await page.reload()
    await expect(page.locator("#usage-antigravity")).to_contain_text("40%")
    await expect(notice).to_be_hidden()
