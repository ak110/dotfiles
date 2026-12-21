import hashlib
import itertools
import os
import pathlib
import re
import subprocess
import time

import playwright.async_api
import pytest

from agent_toolkit._atk import antigravity_usage, usage_refresh
from agent_toolkit._atk.serve import settings_routes, usage_routes
from agent_toolkit._common import usage_observation, usage_settings
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401

pytestmark = [pytest.mark.browser, pytest.mark.asyncio(loop_scope="session")]

_DAY = 86400


def _key(engine: str, account: str) -> str:
    return hashlib.sha256(f"{engine}:{account}".encode()).hexdigest()


def _window(engine: str, window_id: str, percent: float | None, observed_at: float, **extra: object) -> dict[str, object]:
    return {
        "engine": engine,
        "window_id": window_id,
        "scope": "all",
        "used_percent": percent,
        "resets_at": observed_at + 3 * _DAY,
        "observed_at": observed_at,
        "duration_seconds": 7 * _DAY,
        **extra,
    }


def _observe_local(now: float) -> None:
    usage_settings.record_metadata("claude", {"account": "euryale-claude", "contract": "max", "account_key": "mail-a"})
    usage_settings.record_metadata("codex", {"account": "codex-shared", "contract": "pro"})
    usage_settings.record_claude_report_fetch("euryale-claude", now - 600, [["weekly_all", "all"]])
    window = usage_observation.QuotaWindow
    usage_observation.observe(
        [window("claude", "euryale-claude", "seven_day_overage_included", None, now - 14 * _DAY, now - 18 * _DAY)],
        setting_signature="hosts",
        active_seconds=0,
    )
    usage_observation.observe(
        [
            window("claude", "euryale-claude", "weekly_all", 4, now + 6 * _DAY, now - 600, contract="max"),
            window("codex", "codex-shared", "codex:primary", 80, now + 4 * _DAY, now - 600, duration_seconds=7 * _DAY),
        ],
        setting_signature="hosts",
        active_seconds=0,
    )


async def test_usage_sections_merge_hosts_by_account_and_name_failed_hosts(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    _observe_local(now)
    monkeypatch.setattr(
        usage_refresh,
        "refresh_for_display",
        lambda **_: {**usage_settings.read_settings(), "refresh_context": usage_settings.context_id()},
    )
    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", lambda: [])
    hosts = ("stheno", "eco@circe", "no-account", "old-host", "old-empty", "down-host")
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: hosts)
    monkeypatch.setattr(settings_routes, "_remote_hosts", lambda: hosts)
    codex = {"key": _key("codex", "codex-shared")}

    def display(claude_key: str, percent: float) -> dict[str, object]:
        return {
            "windows": [_window("claude", "weekly_all", percent, now), _window("codex", "codex:primary", 81, now)],
            "metadata": {"claude": {"contract": "max"}, "codex": {"contract": "pro"}},
            "accounts": {"claude": {"key": claude_key}, "codex": codex},
            "refresh_failures": ["Claude: 認証に失敗。claude auth statusで認証状態を確認してください。"],
        }

    snapshots = {
        "stheno": {"settings": {}, "usage_display": display(_key("claude", "mail-a"), 5)},
        "eco@circe": {"settings": {}, "usage_display": display(_key("claude", "mail-b"), 41)},
        "no-account": {"settings": {}, "usage_display": display("", 30)},
        "old-host": {
            "settings": {},
            "reset_editor": {
                "windows": [{**_window("claude", "weekly_all", 12, 1_600_000_000), "account": "old"}],
                "accounts": {"claude": {"plan": "pro"}},
                "failed_engines": [],
            },
        },
    }

    snapshots["old-empty"] = {"settings": {}, "reset_editor": {"windows": []}}

    def remote_snapshot(host: str, **_kwargs):
        if host == "down-host":
            raise subprocess.TimeoutExpired("ssh", 1)
        return snapshots[host], None

    monkeypatch.setattr(settings_routes, "_remote_snapshot", remote_snapshot)
    page = screen_harness.page
    expect = playwright.async_api.expect
    destination = os.environ.get("ATK_USAGE_SCREENSHOTS")
    for width in (1280, 360):
        await page.set_viewport_size({"width": width, "height": 3200 if destination else 900})
        await screen_harness.prepare_values()
        await page.goto(screen_harness.base_url + "/usage")
        headings = page.locator("#usage-content .metric-section h3")
        await expect(headings).to_have_text(
            [
                "Claude（browser-test・stheno）",
                "Claude（eco@circe）",
                "Claude（no-account）",
                "Codex",
                "Antigravity",
            ]
        )
        for product in ("Claude", "Codex"):
            await expect(page.get_by_role("link", name=f"{product}の公式の利用状況を開く")).to_have_count(1)
        merged = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test・stheno）")
        await expect(merged.get_by_role("progressbar", name="週 · 全体の使用率")).to_have_attribute("value", "5")
        await expect(merged.locator(".metric-quota-group > h4")).to_have_count(0)
        circe = page.locator("#usage-content .metric-section").filter(has_text="Claude（eco@circe）")
        await expect(circe.get_by_role("progressbar", name="週 · 全体の使用率")).to_have_attribute("value", "41")
        no_account = page.locator("#usage-content .metric-section").filter(has_text="Claude（no-account）")
        await expect(no_account).to_contain_text(
            "no-accountのClaudeのアカウントを確認できないため、他の端末とまとめていません。"
        )
        await expect(circe).not_to_contain_text("アカウントを確認できない")
        content = page.locator("#usage-content")
        notices = content.locator(".usage-host-notices")
        await expect(notices).to_contain_text("down-hostの利用枠を取得できません。SSH先が時間内に応答しませんでした。")
        await expect(notices).to_contain_text("old-host: SSH先のatkを更新してください。最後の観測: 2020-09-13")
        await expect(notices.get_by_text("old-empty: SSH先のatkを更新してください。", exact=True)).to_be_visible()
        await expect(circe).to_contain_text("Claude: 認証に失敗。claude auth statusで認証状態を確認してください。")
        await expect(content.locator('section[aria-labelledby="usage-claude-old-host"] progress')).to_have_count(0)
        for hidden in ("追加利用分", "前の観測", "未取得", "ローカル", "起動元", "ペース保護", "もつ見込み"):
            await expect(content).not_to_contain_text(hidden)
        # 契約のプランの行は出さない。Codexの取り置きの幅の「プランごとの値」は設定値の表示である。  # pyfltr: allow-comment
        await expect(content).not_to_contain_text(re.compile("プラン(?!ごとの値)"))
        await expect(content).not_to_contain_text("週次リセット権")
        assert await page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        if destination:
            await page.screenshot(path=pathlib.Path(destination) / f"usage-hosts-{width}.png")
            await page.get_by_role("region", name="従量課金", exact=True).screenshot(
                path=pathlib.Path(destination) / f"usage-hosts-{width}-payg.png"
            )


@pytest.mark.parametrize("latest", ["local", "remote", "remote-failed"])
async def test_usage_merge_drops_windows_missing_from_the_accounts_latest_complete_fetch(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, latest: str
) -> None:
    now = time.time()
    early, late = now - 700, now - 300
    usage_settings.record_metadata("claude", {"account": "euryale-claude", "contract": "max", "account_key": "mail-a"})
    local_fetch = late if latest != "remote" else early
    local_reported = [["weekly_all", "all"]] + ([["seven_day_overage_included", "all"]] if latest == "remote" else [])
    usage_settings.record_claude_report_fetch("euryale-claude", local_fetch, local_reported)
    window = usage_observation.QuotaWindow
    usage_observation.observe(
        [window("claude", "euryale-claude", "seven_day_overage_included", 30, now + 3 * _DAY, now - 650)],
        setting_signature="hosts",
        active_seconds=0,
    )
    usage_observation.observe(
        [window("claude", "euryale-claude", "weekly_all", 4, now + 6 * _DAY, local_fetch, contract="max")],
        setting_signature="hosts",
        active_seconds=0,
    )
    monkeypatch.setattr(
        usage_refresh,
        "refresh_for_display",
        lambda **_: {**usage_settings.read_settings(), "refresh_context": usage_settings.context_id()},
    )
    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", lambda: [])
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ("stheno",))
    remote_fetch = {
        "local": {"at": early, "windows": [["seven_day_overage_included", "all"], ["weekly_all", "all"]]},
        "remote": {"at": late, "windows": [["weekly_all", "all"]]},
        "remote-failed": None,
    }[latest]
    remote = {
        "windows": [
            _window("claude", "weekly_all", 5, early if latest != "remote" else late),
            _window("claude", "seven_day_overage_included", 31, now - 650),
            _window("claude", "weekly_scoped", 12, now, scope="model:opus"),
        ],
        "metadata": {"claude": {}, "codex": {}},
        "accounts": {"claude": {"key": _key("claude", "mail-a")}, "codex": {"key": None}},
        "report_fetch": remote_fetch,
        "refresh_failures": ["Claude: 取得失敗"] if latest == "remote-failed" else [],
    }
    monkeypatch.setattr(
        settings_routes, "_remote_snapshot", lambda _host, **_: ({"settings": {}, "usage_display": remote}, None)
    )
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator('section[aria-labelledby="usage-claude"]')
    await expect(section.locator(".metric-quota-group > h4")).to_have_text(["全体", "Opus"])
    await expect(section.get_by_role("progressbar", name="週 · Opusの使用率")).to_have_attribute("value", "12")
    await expect(section.get_by_role("progressbar", name="週 · 全体の使用率")).to_be_visible()
    await expect(section).not_to_contain_text("追加利用分")


def _serve_local_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        usage_refresh,
        "refresh_for_display",
        lambda **_: {**usage_settings.read_settings(), "refresh_context": usage_settings.context_id()},
    )
    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", lambda: [])
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ())


async def _shot(page: playwright.async_api.Page, name: str) -> None:
    if destination := os.environ.get("ATK_USAGE_SCREENSHOTS"):
        await page.screenshot(path=pathlib.Path(destination) / f"{name}.png")


@pytest.mark.parametrize("registered", [False, True])
async def test_usage_hides_internal_fields_even_from_older_hosts(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, registered: bool
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect

    async def legacy(route: playwright.async_api.Route) -> None:
        snapshot = await (await route.fetch()).json()
        snapshot.update(
            allocation={"current": True, "reason": "内部判断", "google_benefit": {"key_registered": registered}},
            stage_models=[{"stage": "execute", "origin": "initial", "candidates": "内部候補"}],
            claude_quota_guard={"blocked": True, "forecast": "保護中"},
            codex_fast_start={"speed": "高速", "source": "今回確認"},
        )
        peer = dict(snapshot)
        snapshot.update(payg_remote_hosts=["peer"], remote_usage={"peer": {"usage": peer}})
        await route.fulfill(json=snapshot)

    await page.route("**/api/usage", legacy)
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    content = page.locator("#usage-content")
    await expect(content.get_by_role("progressbar", name="週 · 全体の使用率")).to_be_visible()
    visible = await page.locator("#usage-workspace").inner_text()
    assert not re.search(r"[a-z_]+:", visible)
    for hidden in (
        "期間配分",
        "Google特典",
        "特典の状態",
        "工程別モデル",
        "内部候補",
        "内部判断",
        "上限の方針",
        "上限での待機",
        "手動利用の取り置き",
        "週次枠の保護",
        "週の利用枠の保護",
        "最後の起動時判定",
    ):
        assert hidden not in visible


async def _wait_usage_loaded(page: playwright.async_api.Page) -> None:
    """表示後の取り直しによる描き直しが終わるまで待つ。  pyfltr: allow-comment"""
    await playwright.async_api.expect(page.locator("#usage-refresh")).to_have_attribute("aria-busy", "false", timeout=15_000)


@pytest.mark.parametrize("width", [1440, 390, 320])
async def test_official_links_share_the_refresh_row_and_refresh_stays_at_the_right_edge(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    links = page.get_by_role("navigation", name="公式の利用状況").get_by_role("link")
    await playwright.async_api.expect(links).to_have_count(2)
    boxes = await page.locator("#usage-workspace .monitor-toolbar").evaluate(
        """toolbar => {
          const box = node => node.getBoundingClientRect();
          return {toolbar: box(toolbar), refresh: box(document.getElementById("usage-refresh")),
            links: [...toolbar.querySelectorAll("a")].map(box)};
        }"""
    )
    await _shot(page, f"usage-toolbar-{width}")
    assert abs(boxes["refresh"]["right"] - boxes["toolbar"]["right"]) <= 1
    if width >= 1024:
        assert all(abs(link["top"] - boxes["links"][0]["top"]) <= 1 for link in boxes["links"])
        assert boxes["refresh"]["top"] <= boxes["links"][0]["bottom"]


_LEFT_OFFSET = """row => {
  const value = row.querySelector(".settings-host-value");
  return value.firstElementChild.getBoundingClientRect().left - value.getBoundingClientRect().left;
}"""


async def test_usage_suggests_retry_without_an_account_identifier(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    _observe_local(now)
    usage_settings.record_metadata("claude", {"account": "euryale-claude", "contract": "max", "account_key": ""})
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator('section[aria-labelledby="usage-claude"]')
    await expect(section.locator(".account-settings")).to_have_count(0)
    await expect(section).to_contain_text("アカウントを識別できません。利用枠を再取得してください。")


async def test_used_percent_is_shown_as_a_rounded_integer(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    _observe_local(now)
    window = usage_observation.QuotaWindow
    usage_observation.observe(
        [window("claude", "euryale-claude", "weekly_all", 56.99999999999999, now + 6 * _DAY, now - 60, contract="max")],
        setting_signature="hosts",
        active_seconds=0,
    )
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator('section[aria-labelledby="usage-claude"]')
    await playwright.async_api.expect(section.locator(".metric-percent").first).to_have_text("使用率 57%")


async def test_usage_sections_explain_that_nothing_is_observed_yet(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    sections = page.locator("#usage-content .metric-section")
    section = sections.filter(has_text="Claude")
    await expect(section).to_contain_text("利用枠をまだ観測していません。")
    await expect(section.locator(".account-settings")).to_have_count(0)
    await expect(sections.filter(has_text="Codex")).to_have_count(0)


@pytest.mark.parametrize("newer", ["local", "remote", "none"])
async def test_value_less_five_hour_event_does_not_hide_the_usage_of_the_same_window(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, newer: str
) -> None:
    # pyfltr: allow-comment リセット時刻は分の境界にあり、/usageは小数秒、値を持たない通知は整数秒で届く。
    now = time.time()
    reset = float(int(now // 60) * 60 + 3600)
    usage_settings.record_metadata("claude", {"account": "euryale-claude", "contract": "max", "account_key": "mail-a"})
    with monkeypatch.context() as clock:
        if newer != "none":
            clock.setattr(usage_refresh.time, "time", lambda: now - 600)
            usage_refresh.record_claude_report(
                {"rate_limits": {"limits": [{"kind": "session", "percent": 46, "resets_at": reset + 0.228}]}}
            )
        if newer != "remote":
            clock.setattr(usage_refresh.time, "time", lambda: now - 300)
            usage_refresh.record_claude_event({"rateLimitType": "five_hour", "utilization": None, "resetsAt": reset})
    _serve_local_only(monkeypatch)
    if newer == "remote":
        monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ("stheno",))
        remote = {
            "windows": [
                {
                    **_window("claude", "session", None, now - 300, duration_seconds=18000, resets_at=reset),
                    "usage_observed_at": now - 300,
                }
            ],
            "metadata": {"claude": {"contract": "max"}, "codex": {}},
            "accounts": {"claude": {"key": _key("claude", "mail-a")}, "codex": {"key": None}},
            "refresh_failures": [],
        }
        monkeypatch.setattr(
            settings_routes, "_remote_snapshot", lambda _host, **_: ({"settings": {}, "usage_display": remote}, None)
        )
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": 1280, "height": 900})
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator('section[aria-labelledby="usage-claude"]')
    row = section.locator("article.metric-row").filter(has=page.get_by_role("heading", name="5時間"))
    await expect(row).to_have_count(1)
    await _shot(page, f"usage-five-hour-{newer}")
    if newer == "none":
        await expect(row.locator(".metric-percent")).to_have_text("使用率 不明")
        await expect(row.get_by_role("progressbar")).to_have_count(0)
    else:
        await expect(row.locator(".metric-percent")).to_have_text("使用率 46%")
        await expect(row.get_by_role("progressbar")).to_have_attribute("value", "46")


def _host_readings() -> list[tuple[str, ...]]:
    # pyfltr: allow-comment 端末へ割り当てる5時間枠の読み取り。
    # pyfltr: allow-comment carriedは値なしの通知へ古い値を補った行で、observed_atが最も新しい。
    pairs = [("carried", "fresh"), ("fresh", "carried")]
    return pairs + list(itertools.permutations(("value-less", "stale", "fresh")))


@pytest.mark.parametrize("readings", _host_readings(), ids="-".join)
async def test_host_merge_shows_the_most_recently_read_usage_of_the_same_window(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, readings: tuple[str, ...]
) -> None:
    now = time.time()
    reset = float(int(now // 60) * 60 + 3600)
    _observe_local(now)
    _serve_local_only(monkeypatch)
    rows = {
        "carried": {"used_percent": 40, "observed_at": now - 60, "usage_observed_at": now - 600},
        "value-less": {"used_percent": None, "observed_at": now - 60, "usage_observed_at": now - 60},
        "stale": {"used_percent": 40, "observed_at": now - 600, "usage_observed_at": now - 600},
        "fresh": {"used_percent": 46, "observed_at": now - 300, "usage_observed_at": now - 300},
    }
    hosts = tuple(f"host-{index}" for index in range(len(readings)))
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: hosts)

    def remote_snapshot(host: str, **_kwargs):
        reading = rows[readings[hosts.index(host)]]
        window = {**_window("claude", "session", None, now, duration_seconds=18000, resets_at=reset), **reading}
        display = {
            "windows": [window],
            "metadata": {"claude": {"contract": "max"}, "codex": {}},
            "accounts": {"claude": {"key": _key("claude", "mail-a")}, "codex": {"key": None}},
            "refresh_failures": [],
        }
        return {"settings": {}, "usage_display": display}, None

    monkeypatch.setattr(settings_routes, "_remote_snapshot", remote_snapshot)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator('section[aria-labelledby="usage-claude"]')
    row = section.locator("article.metric-row").filter(has=page.get_by_role("heading", name="5時間"))
    await expect(section.locator("h3")).to_have_text("Claude")
    await expect(row.locator(".metric-percent")).to_have_text("使用率 46%")


@pytest.mark.parametrize("reading", ["local", "remote"])
async def test_merged_claude_weekly_forecast_comes_from_the_adopted_reading(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, reading: str
) -> None:
    """2台の観測をまとめた行は、使用率を採用した観測の見込みを使う。  pyfltr: allow-comment"""
    now = time.time()
    resets_at = (int(now) // 60 + 6 * 1440) * 60
    local_at, remote_usage_at = (now - 60, now - 900) if reading == "local" else (now - 900, now - 60)
    usage_settings.record_metadata("claude", {"account": "euryale-claude", "contract": "max", "account_key": "mail-a"})
    usage_settings.record_claude_report_fetch("euryale-claude", local_at, [["weekly_all", "all"]])
    usage_observation.observe(
        [usage_observation.QuotaWindow("claude", "euryale-claude", "weekly_all", 4, resets_at, local_at, contract="max")],
        setting_signature="hosts",
        active_seconds=0,
    )
    _serve_local_only(monkeypatch)
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ("stheno",))
    remote = {
        "windows": [
            _window(
                "claude",
                "weekly_all",
                50,
                now,
                resets_at=resets_at,
                usage_observed_at=remote_usage_at,
                forecast={"kind": "exhausted", "at": now + 3600},
            )
        ],
        "metadata": {"claude": {}, "codex": {}},
        "accounts": {"claude": {"key": _key("claude", "mail-a")}, "codex": {"key": None}},
        "report_fetch": {"at": now, "windows": [["weekly_all", "all"]]},
        "refresh_failures": [],
    }
    monkeypatch.setattr(
        settings_routes, "_remote_snapshot", lambda _host, **_: ({"settings": {}, "usage_display": remote}, None)
    )
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator('section[aria-labelledby="usage-claude"]')
    bar = section.get_by_role("progressbar", name="週 · 全体の使用率")
    row = section.locator(".metric-row").filter(has=page.get_by_role("heading", name="週 · 全体", exact=True))
    if reading == "local":
        await expect(bar).to_have_attribute("value", "4")
        await expect(row).not_to_contain_text("上限に達する見込み")
    else:
        await expect(bar).to_have_attribute("value", "50")
        await expect(row.locator("p.metric-warning")).to_contain_text("上限に達する見込み")
