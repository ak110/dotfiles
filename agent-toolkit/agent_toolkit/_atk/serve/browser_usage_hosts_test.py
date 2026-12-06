import asyncio
import datetime
import hashlib
import os
import pathlib
import subprocess
import time

import playwright.async_api
import pytest

from agent_toolkit._atk import usage_refresh
from agent_toolkit._atk.serve import settings_routes, usage_routes
from agent_toolkit._atk.serve.browser_support_test import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._common import state_paths, usage_observation, usage_settings

pytestmark = [pytest.mark.browser, pytest.mark.asyncio(loop_scope="session")]

_DAY = 86400


@pytest.fixture(autouse=True)
def isolate_usage(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(usage_observation, "state_dir", lambda: tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "config"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))


def _key(engine: str, account: str) -> str:
    return hashlib.sha256(f"{engine}:{account}".encode()).hexdigest()


def _window(engine: str, window_id: str, percent: float, observed_at: float, **extra: object) -> dict[str, object]:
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
    usage_settings.record_metadata(
        "claude", {"report_fetches": {"euryale-claude": {"at": now - 600, "windows": [["weekly_all", "all"]]}}}
    )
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
    monkeypatch.setattr(usage_refresh, "read_antigravity_usage", lambda: [])
    hosts = ("stheno", "eco@circe", "old-host", "down-host")
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: hosts)
    monkeypatch.setattr(settings_routes, "_remote_hosts", lambda: hosts)
    codex = {"key": _key("codex", "codex-shared")}

    def display(claude_key: str, percent: float) -> dict[str, object]:
        return {
            "windows": [_window("claude", "weekly_all", percent, now), _window("codex", "codex:primary", 81, now)],
            "metadata": {"claude": {"contract": "max"}, "codex": {"contract": "pro"}},
            "accounts": {"claude": {"key": claude_key}, "codex": codex},
            "claude_inventory": [],
            "refresh_failures": [],
        }

    snapshots = {
        "stheno": {"settings": {}, "usage_display": display(_key("claude", "mail-a"), 5)},
        "eco@circe": {"settings": {}, "usage_display": display(_key("claude", "mail-b"), 41)},
        "old-host": {
            "settings": {},
            "reset_editor": {
                "windows": [{**_window("claude", "weekly_all", 12, now), "account": "old"}],
                "accounts": {"claude": {"plan": "pro"}},
                "claude_inventory": [],
                "failed_engines": [],
            },
        },
    }

    def remote_snapshot(host: str, **_kwargs):
        if host == "down-host":
            raise subprocess.TimeoutExpired("ssh", 1)
        return snapshots[host], None

    monkeypatch.setattr(settings_routes, "_remote_snapshot", remote_snapshot)
    until = datetime.datetime(2099, 12, 16, 13, 59, tzinfo=datetime.timezone(datetime.timedelta(hours=9)))
    usage_settings.update_claude_reset_inventory(
        lambda _entries: [
            {
                "id": "fixture-right",
                "engine": "claude",
                "account": "euryale-claude",
                "scope": "weekly_all",
                "count": 1,
                "from": "2026-01-01T00:00:00+00:00",
                "until": until.isoformat(),
            }
        ]
    )
    page = screen_harness.page
    expect = playwright.async_api.expect
    destination = os.environ.get("ATK_USAGE_SCREENSHOTS")
    for width in (1280, 375):
        await page.set_viewport_size({"width": width, "height": 3200 if destination else 900})
        await page.goto(screen_harness.base_url + "/usage")
        headings = page.locator("#usage-content .metric-section h3")
        await expect(headings).to_have_text(
            [
                "Claude（browser-test・stheno）",
                "Claude（eco@circe）",
                "Claude（old-host）",
                "Codex（browser-test・stheno・eco@circe）",
                "Antigravity",
            ]
        )
        for product in ("Claude", "Codex"):
            await expect(page.get_by_role("link", name=f"{product}の公式の利用状況を開く")).to_have_count(1)
        merged = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test・stheno）")
        await expect(merged.get_by_role("progressbar", name="週 · 全体の使用率")).to_have_attribute("value", "5")
        circe = page.locator("#usage-content .metric-section").filter(has_text="Claude（eco@circe）")
        await expect(circe.get_by_role("progressbar", name="週 · 全体の使用率")).to_have_attribute("value", "41")
        await expect(page.locator("#usage-content")).to_contain_text("down-hostの利用枠を取得できません。")
        content = page.locator("#usage-content")
        for hidden in ("追加利用分", "観測", "前の観測", "未取得", "ローカル", "起動元", "プラン", "ペース保護", "もつ見込み"):
            await expect(content).not_to_contain_text(hidden)
        await expect(merged.get_by_text("週次リセット権 1回（12月16日 13:59まで）", exact=True)).to_be_visible()
        await expect(circe.get_by_text("週次リセット権", exact=False)).to_have_count(0)
        assert await page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        if destination:
            await page.screenshot(path=pathlib.Path(destination) / f"usage-hosts-{width}.png")
            await merged.get_by_role("button", name="リセット権を登録").click()
            await merged.get_by_role("form", name="リセット権の登録").scroll_into_view_if_needed()
            await page.screenshot(path=pathlib.Path(destination) / f"usage-hosts-{width}-form.png")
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
    usage_settings.record_metadata(
        "claude", {"report_fetches": {"euryale-claude": {"at": local_fetch, "windows": local_reported}}}
    )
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
    monkeypatch.setattr(usage_refresh, "read_antigravity_usage", lambda: [])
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
        "claude_inventory": [],
        "refresh_failures": ["Claude: 取得失敗"] if latest == "remote-failed" else [],
    }
    monkeypatch.setattr(
        settings_routes, "_remote_snapshot", lambda _host, **_: ({"settings": {}, "usage_display": remote}, None)
    )
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test・stheno）")
    await expect(section.get_by_role("progressbar", name="週 · Opusの使用率")).to_have_attribute("value", "12")
    await expect(section.get_by_role("progressbar", name="週 · 全体の使用率")).to_be_visible()
    await expect(section).not_to_contain_text("追加利用分")


async def test_claude_reset_right_can_be_registered_and_removed_from_the_usage_screen(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    _observe_local(now)
    monkeypatch.setattr(
        usage_refresh,
        "refresh_for_display",
        lambda **_: {**usage_settings.read_settings(), "refresh_context": usage_settings.context_id()},
    )
    monkeypatch.setattr(usage_refresh, "read_antigravity_usage", lambda: [])
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ())
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    await expect(section.get_by_text("登録済みのリセット権はありません。", exact=True)).to_be_visible()
    form = section.get_by_role("form", name="リセット権の登録")
    await expect(form).to_have_count(0)
    await section.get_by_role("button", name="リセット権を登録").click()
    await expect(form.get_by_label("回数")).to_be_focused()
    await form.get_by_role("button", name="キャンセル").click()
    await expect(form).to_have_count(0)
    await expect(section.get_by_role("button", name="リセット権を登録")).to_be_focused()
    await section.get_by_role("button", name="リセット権を登録").click()
    await form.get_by_label("回数").fill("1")
    await form.get_by_label("期限").fill("2099-12-16T13:59")
    release = asyncio.Event()
    attempts = []

    async def hold(route: playwright.async_api.Route) -> None:
        attempts.append(route.request.post_data_json)
        await release.wait()
        if len(attempts) == 1:
            await route.fulfill(status=503, json={"error": "一時的に保存できません", "next_action": "保存し直す"})
        else:
            await route.continue_()

    await page.route("**/api/usage/claude-reset-right", hold)
    await form.get_by_role("button", name="登録").click()
    await expect(form.get_by_role("progressbar", name="保存中")).to_be_visible()
    await expect(form.get_by_role("button", name="登録")).to_be_disabled()
    release.set()
    await expect(form.get_by_role("alert")).to_contain_text("保存できませんでした。一時的に保存できません")
    await expect(form.get_by_label("期限")).to_have_value("2099-12-16T13:59")
    await form.get_by_role("button", name="登録").click()
    status = section.locator("#usage-claude-right-self-status")
    await expect(status).to_have_text("登録しました。")
    await expect(form).to_have_count(0)
    assert attempts[1]["account_key"] == _key("claude", "mail-a")
    await expect(section.get_by_text("週次リセット権 1回（12月16日 13:59まで）", exact=True)).to_be_visible()
    (entry,) = usage_settings.read_settings()["claude_reset_inventory"]
    assert entry["account"] == "euryale-claude" and entry["scope"] == "weekly_all"
    await page.unroute("**/api/usage/claude-reset-right")
    await section.get_by_role("button", name="週次リセット権（12月16日 13:59まで）を削除").click()
    await expect(status).to_have_text("削除しました。")
    await expect(section.get_by_text("週次リセット権", exact=False)).to_have_count(0)
    await expect(section.get_by_text("登録済みのリセット権はありません。", exact=True)).to_be_visible()
    assert usage_settings.read_settings()["claude_reset_inventory"] == []


async def test_weekly_pace_guard_is_shown_only_while_it_stops_new_claude_work(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _observe_local(time.time())
    monkeypatch.setattr(
        usage_refresh,
        "refresh_for_display",
        lambda **_: {**usage_settings.read_settings(), "refresh_context": usage_settings.context_id()},
    )
    monkeypatch.setattr(usage_refresh, "read_antigravity_usage", lambda: [])
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ())
    blocked = False
    monkeypatch.setattr(
        usage_routes,
        "_claude_quota_guard",
        lambda _now: {"enabled": True, "threshold": 90, "forecast": "上限に達する見込み", "blocked": blocked},
    )
    page = screen_harness.page
    expect = playwright.async_api.expect
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    await page.goto(screen_harness.base_url + "/usage")
    await expect(section.get_by_role("progressbar", name="週 · 全体の使用率")).to_be_visible()
    await expect(section).not_to_contain_text("ペース保護")
    blocked = True
    await page.goto(screen_harness.base_url + "/usage")
    await expect(section.locator("p.metric-warning")).to_contain_text(
        "週次のペース保護で、browser-testからのClaudeのサブスクリプション委譲の新規起動を止めています"
    )
