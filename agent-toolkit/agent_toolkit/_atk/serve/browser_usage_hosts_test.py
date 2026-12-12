import hashlib
import itertools
import json
import os
import pathlib
import re
import subprocess
import time
from typing import Literal

import playwright.async_api
import pytest

from agent_toolkit._atk import config, config_settings, usage_refresh
from agent_toolkit._atk.serve import settings_routes, usage_routes
from agent_toolkit._common import codex_fast_mode, usage_observation, usage_settings
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401  # pylint: disable=unused-import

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
    monkeypatch.setattr(usage_refresh, "read_antigravity_usage", lambda: [])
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
    for width in (1280, 375):
        await page.set_viewport_size({"width": width, "height": 3200 if destination else 900})
        await page.goto(screen_harness.base_url + "/usage")
        headings = page.locator("#usage-content .metric-section h3")
        await expect(headings).to_have_text(
            [
                "Claude（browser-test・stheno）",
                "Claude（eco@circe）",
                "Claude（no-account）",
                "Codex（browser-test・stheno・eco@circe・no-account）",
                "browser-testの期間配分",
                "Antigravity",
            ]
        )
        for product in ("Claude", "Codex"):
            await expect(page.get_by_role("link", name=f"{product}の公式の利用状況を開く")).to_have_count(1)
        merged = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test・stheno）")
        await expect(merged.get_by_role("progressbar", name="週 · 全体の使用率")).to_have_attribute("value", "5")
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


def _serve_local_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        usage_refresh,
        "refresh_for_display",
        lambda **_: {**usage_settings.read_settings(), "refresh_context": usage_settings.context_id()},
    )
    monkeypatch.setattr(usage_refresh, "read_antigravity_usage", lambda: [])
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ())


async def _shot(page: playwright.async_api.Page, name: str) -> None:
    if destination := os.environ.get("ATK_USAGE_SCREENSHOTS"):
        await page.screenshot(path=pathlib.Path(destination) / f"{name}.png")


async def test_weekly_pace_guard_is_shown_only_while_it_stops_new_claude_work(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    blocked = False
    monkeypatch.setattr(
        usage_routes,
        "_claude_quota_guard",
        lambda _now: {
            "enabled": True,
            "threshold": 90,
            "forecast": "上限に達する見込み（12月9日(水) 10:00）",
            "blocked": blocked,
        },
    )
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": 1280, "height": 900})
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    await page.goto(screen_harness.base_url + "/usage")
    await expect(section.get_by_role("progressbar", name="週 · 全体の使用率")).to_be_visible()
    await expect(section).not_to_contain_text("ペース保護")
    blocked = True
    await page.goto(screen_harness.base_url + "/usage")
    warning = section.locator("p.metric-warning")
    await expect(warning).to_contain_text(
        "週次枠の保護で、browser-testからのClaudeのサブスクリプション委譲の新規起動を止めています"
    )
    await expect(warning).to_contain_text("を止めています。上限に達する見込み（12月9日(水) 10:00）。リセットを待つか、")
    await expect(warning).to_contain_text("下の「アカウントの設定」で週次枠の保護を無効にするか余裕幅を調整してください。")
    await expect(warning).not_to_contain_text("リセット権")
    await expect(warning).not_to_contain_text("ペース保護")
    # pyfltr: allow-comment 保護で止めている間も、アカウントの設定の行はユーザーが開くまで閉じておく。
    for key in ("claude_worker_quota_guard", "claude_worker_quota_margin_percent", "claude_usage_limit_wait"):
        await expect(_account_row(section, key)).not_to_have_attribute("open", "")
    await _shot(page, "usage-guard")


async def _wait_usage_loaded(page: playwright.async_api.Page) -> None:
    """表示後の取り直しによる描き直しが終わるまで待つ。  pyfltr: allow-comment"""
    await playwright.async_api.expect(page.locator("#usage-refresh")).to_have_attribute("aria-busy", "false", timeout=15_000)


def _account_row(section: playwright.async_api.Locator, key: str) -> playwright.async_api.Locator:
    return section.locator(f'.account-settings details.settings-row[data-setting="{key}"]')


async def _open_account_setting(section: playwright.async_api.Locator, key: str) -> playwright.async_api.Locator:
    row = _account_row(section, key)
    if await row.get_attribute("open") is None:
        await row.locator("summary").click()
    return row


async def _open_account_settings(section: playwright.async_api.Locator) -> playwright.async_api.Locator:
    group = section.locator(".account-settings")
    for key in await group.locator("details.settings-row").evaluate_all("rows => rows.map(row => row.dataset.setting)"):
        await _open_account_setting(section, key)
    return group


async def test_account_setting_opened_before_toggle_stays_open_through_redraw(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """開いた直後で`toggle`がまだ届かない間に描き直しても、ユーザーが開いた設定の折りたたみは閉じない。  pyfltr: allow-comment

    `toggle`は開閉より後にタスクとして届くため、表示直後の取り直しと重なると記録前に作り直されて閉じていた。
    時間の前後に頼らないよう、`toggle`をwindowの捕捉段階で止めて「まだ届いていない」状態を作る。
    """
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/usage")
    await _wait_usage_loaded(page)
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    wait = _account_row(section, "claude_usage_limit_wait")
    await expect(wait).not_to_have_attribute("open", "")
    await page.evaluate("window.addEventListener('toggle', event => event.stopImmediatePropagation(), true)")
    await wait.locator("summary").click()
    await expect(wait).to_have_attribute("open", "")
    await wait.evaluate("node => { node.dataset.beforeRedraw = '1'; }")
    await page.locator("#usage-refresh").click()
    redrawn = section.locator(
        '.account-settings details.settings-row[data-setting="claude_usage_limit_wait"]:not([data-before-redraw])'
    )
    await expect(redrawn).to_have_count(1, timeout=15_000)
    await expect(redrawn).to_have_attribute("open", "")


async def test_account_settings_are_edited_in_the_account_section_and_saved_to_the_shared_table(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/usage")
    await _wait_usage_loaded(page)
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    group = section.locator(".account-settings")
    await expect(group.get_by_role("heading", name="アカウントの設定")).to_be_visible()
    # pyfltr: allow-comment 設定画面と同じく、設定ごとに「設定キーと現在値」の行として畳む。
    await expect(group.locator("details.settings-row > summary .settings-row-label")).to_have_text(
        [
            "claude_subscription_permitted",
            "claude_credits_permitted",
            "claude_worker_quota_guard",
            "claude_worker_quota_margin_percent",
            "claude_usage_limit_wait",
        ]
    )
    await expect(
        _account_row(section, "claude_subscription_permitted").locator("summary .settings-current-values")
    ).to_have_text("inherit")
    guard = _account_row(section, "claude_worker_quota_guard")
    await expect(guard).not_to_have_attribute("open", "")
    await expect(guard.locator("summary .settings-current-values")).to_have_text("true")
    await expect(_account_row(section, "claude_worker_quota_margin_percent").locator("summary")).to_contain_text("10%")
    assert await guard.locator("summary").evaluate("node => getComputedStyle(node, '::before').content") == '"▸"'
    await _open_account_setting(section, "claude_worker_quota_guard")
    assert await guard.locator("summary").evaluate("node => getComputedStyle(node, '::before').content") == '"▾"'
    # pyfltr: allow-comment 項目名は見出しの1回だけ見せる。
    assert await guard.locator("label").evaluate("node => node.getBoundingClientRect().width") <= 1
    await expect(guard.get_by_label("claude_worker_quota_guard", exact=True)).to_be_visible()
    await expect(guard.locator("summary .settings-current-values")).not_to_be_visible()
    await expect(_account_row(section, "claude_usage_limit_wait").locator("form")).not_to_be_visible()
    wait = await _open_account_setting(section, "claude_usage_limit_wait")
    waits = wait.get_by_label("claude_usage_limit_wait", exact=True).locator("option")
    await expect(waits).to_have_text(["never", "five-hour", "always"])
    await expect(guard).to_contain_text("新規起動を止めるか")
    await guard.get_by_label("claude_worker_quota_guard", exact=True).select_option("false")
    await guard.get_by_role("button", name="保存").click()
    await expect(guard.locator('[id$="-status"]')).to_have_text("保存しました。")
    # pyfltr: allow-comment 値の出所の行・印と消去ボタンは出さない（アカウントの値の消去はCLIの--clearで行う）。
    await expect(guard).not_to_contain_text("値の出所")
    await expect(guard.get_by_role("button")).to_have_text(["保存"])
    await guard.locator("summary").click()
    await expect(guard.locator("summary")).not_to_contain_text("アカウント別の値")
    await expect(guard.locator("summary .settings-current-values")).to_have_text("false")
    await guard.locator("summary").click()
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {
        "claude:mail-a": {"claude_worker_quota_guard": "false"}
    }
    assert config.resolve_mutable_setting("claude_worker_quota_guard") == "true"
    await page.reload()
    await _wait_usage_loaded(page)
    guard = await _open_account_setting(section, "claude_worker_quota_guard")
    await expect(guard.get_by_label("claude_worker_quota_guard", exact=True)).to_have_value("false")
    codex = page.locator("#usage-content .metric-section").filter(has_text="Codex（browser-test")
    wait = await _open_account_setting(codex, "codex_usage_limit_wait")
    await wait.get_by_label("codex_usage_limit_wait", exact=True).select_option("always")
    await wait.get_by_role("button", name="保存").click()
    await expect(wait.locator('[id$="-status"]')).to_have_text("保存しました。")
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {
        "claude:mail-a": {"claude_worker_quota_guard": "false"},
        "codex:codex-shared": {"codex_usage_limit_wait": "always"},
    }
    await expect(_account_row(codex, "codex_fast_mode")).to_have_count(0)


@pytest.mark.parametrize("width", [1440, 390, 320])
async def test_official_links_share_the_refresh_row_and_refresh_stays_at_the_right_edge(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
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


@pytest.mark.parametrize("width", [1440, 390, 320])
async def test_account_settings_rows_match_the_settings_screen_rows(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": width, "height": 1400})
    await page.goto(screen_harness.base_url + "/settings")
    await page.locator("#settings-search").fill("claude_code_mode")
    mode = page.locator('#settings-content details.settings-row[data-setting="claude_code_mode"]')
    await mode.locator(":scope > summary").click()
    await expect(mode.locator(".settings-host-value select").first).to_be_visible()
    settings_offset = await mode.evaluate(_LEFT_OFFSET)
    await _shot(page, f"settings-code-mode-open-{width}")

    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    guard = await _open_account_setting(section, "claude_worker_quota_guard")
    await guard.get_by_label("claude_worker_quota_guard", exact=True).select_option("true")
    await guard.get_by_role("button", name="保存").click()
    await expect(guard.locator('[id$="-status"]')).to_have_text("保存しました。")
    margin = await _open_account_setting(section, "claude_worker_quota_margin_percent")
    # pyfltr: allow-comment 入力欄は設定画面の同じ種類の行と同じく値の列の左端にそろえる。
    for row in (guard, margin):
        assert abs(await row.evaluate(_LEFT_OFFSET) - settings_offset) <= 2
    # pyfltr: allow-comment 余裕幅は2桁の値に見合う幅で右寄せにし、単位を欄の外の右に置く。
    # pyfltr: allow-comment 幅は描画環境のフォントの数字の幅で比べる（emで比べると数字の字幅の違うフォントで外れる）。
    field = await margin.evaluate(
        """row => {
          const input = row.querySelector(".settings-host-value > input");
          const unit = row.querySelector(".settings-host-value > .settings-input-unit");
          const box = node => node.getBoundingClientRect();
          const context = document.createElement("canvas").getContext("2d");
          const font = getComputedStyle(input);
          context.font = `${font.fontStyle} ${font.fontWeight} ${font.fontSize} ${font.fontFamily}`;
          return {digits: box(input).width / context.measureText("0").width,
            align: getComputedStyle(input).textAlign, unit: unit.textContent,
            unitAfter: box(unit).left >= box(input).right,
            middle: Math.abs((box(unit).top + box(unit).bottom) / 2 - (box(input).top + box(input).bottom) / 2)};
        }"""
    )
    assert field["digits"] <= 9 + 0.05 and field["align"] in ("end", "right") and field["unit"] == "%"
    assert field["unitAfter"] and field["middle"] <= 4, field
    await _shot(page, f"usage-account-open-{width}")
    for row in (guard, margin):
        await row.locator("summary").click()
    # pyfltr: allow-comment 閉じた行は、狭い幅でも項目名と現在値が省略されずに読める。
    for row, current in ((guard, "true"), (margin, "10%")):
        summary = row.locator("summary")
        await expect(summary.locator(".settings-current-values")).to_be_visible()
        await expect(summary.locator(".settings-current-values")).to_contain_text(current)
        clipped = await summary.locator(".settings-row-label, .settings-current-values").evaluate_all(
            "nodes => nodes.map(node => node.scrollWidth > node.clientWidth || node.getBoundingClientRect().width < 1)"
        )
        assert clipped == [False, False]
    await expect(guard.locator("summary")).not_to_contain_text("アカウント別の値")
    await _shot(page, f"usage-account-closed-{width}")


async def test_account_setting_status_belongs_to_its_own_setting_and_invalid_input_is_not_saved(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/usage")
    await _wait_usage_loaded(page)
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    await _open_account_settings(section)
    margin = _account_row(section, "claude_worker_quota_margin_percent")
    wait = _account_row(section, "claude_usage_limit_wait")
    await expect(margin).to_contain_text("0以上100未満の数値（%）")
    await margin.get_by_label("claude_worker_quota_margin_percent", exact=True).fill("25")
    await margin.get_by_role("button", name="保存").click()
    await expect(margin.locator('[id$="-status"]')).to_have_text("保存しました。")
    await wait.get_by_label("claude_usage_limit_wait", exact=True).select_option("always")
    await expect(wait.locator('[id$="-status"]')).to_have_text("")
    await margin.get_by_label("claude_worker_quota_margin_percent", exact=True).fill("100")
    await expect(margin.locator('[id$="-status"]')).to_have_text("")
    await margin.get_by_role("button", name="保存").click()
    await expect(margin.locator('[id$="-status"]')).to_contain_text("保存していません。0以上100未満の数値（%）")
    margin_input = margin.get_by_label("claude_worker_quota_margin_percent", exact=True)
    await expect(margin_input).to_have_attribute("aria-invalid", "true")
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {
        "claude:mail-a": {"claude_worker_quota_margin_percent": "25"}
    }


async def test_margin_row_is_shown_only_while_the_saved_guard_is_enabled(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/usage")
    await _wait_usage_loaded(page)
    sections = page.locator("#usage-content .metric-section")
    claude = sections.filter(has_text="Claude（browser-test）")
    codex = sections.filter(has_text="Codex（browser-test")
    margin = await _open_account_setting(claude, "claude_worker_quota_margin_percent")
    await margin.get_by_label("claude_worker_quota_margin_percent", exact=True).fill("25")
    await margin.get_by_role("button", name="保存").click()
    await expect(margin.locator('[id$="-status"]')).to_have_text("保存しました。")

    for section, engine in ((claude, "claude"), (codex, "codex")):
        guard = await _open_account_setting(section, f"{engine}_worker_quota_guard")
        await guard.get_by_label(f"{engine}_worker_quota_guard", exact=True).select_option("false")
        await expect(_account_row(section, f"{engine}_worker_quota_margin_percent")).to_have_count(1)
        await guard.get_by_role("button", name="保存").click()
        await expect(guard.locator('[id$="-status"]')).to_have_text("保存しました。")
        await expect(_account_row(section, f"{engine}_worker_quota_margin_percent")).to_have_count(0)
        await expect(_account_row(section, f"{engine}_usage_limit_wait")).to_have_count(1)
    await _shot(page, "usage-account-guard-off")

    guard = _account_row(claude, "claude_worker_quota_guard")
    await guard.get_by_label("claude_worker_quota_guard", exact=True).select_option("true")
    await guard.get_by_role("button", name="保存").click()
    await expect(guard.locator('[id$="-status"]')).to_have_text("保存しました。")
    restored = _account_row(claude, "claude_worker_quota_margin_percent")
    await expect(restored.locator("summary .settings-current-values")).to_have_text("25%")
    assert json.loads(config.resolve_mutable_setting("account_settings"))["claude:mail-a"] == {
        "claude_worker_quota_margin_percent": "25",
        "claude_worker_quota_guard": "true",
    }


async def test_codex_reserve_margin_saves_a_blank_as_the_plan_value_and_rejects_non_numbers(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codexの取り置きの幅は空欄でプランごとの値へ戻せる。  pyfltr: allow-comment

    数値でない入力とClaudeの余裕幅の空欄は保存しない。
    """
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/usage")
    await _wait_usage_loaded(page)
    codex = page.locator("#usage-content .metric-section").filter(has_text="Codex（browser-test")
    details = await _open_account_settings(codex)
    margin = details.locator("form").filter(has=page.get_by_label("codex_worker_quota_margin_percent", exact=True))
    field = margin.get_by_label("codex_worker_quota_margin_percent", exact=True)
    await expect(field).to_have_attribute("placeholder", "プランごとの値")
    row = _account_row(codex, "codex_worker_quota_margin_percent")
    hint = row.locator(".setting-description")
    await expect(hint).to_have_text(
        "Codexの週次枠の取り置きで、使用率の閾値を100%から差し引く幅（%。週の90%経過で0へ直線で減らす）。"
        "空欄（プランごとの値）、または0以上100未満の数値（%）で入力する。"
    )
    await field.fill("20")
    await margin.get_by_role("button", name="保存").click()
    await expect(margin.locator('[id$="-status"]')).to_have_text("保存しました。")
    await expect(row.locator("summary .settings-current-values")).to_have_text("20%")

    await field.fill("")
    await field.press_sequentially("e")
    await margin.get_by_role("button", name="保存").click()
    await expect(margin.locator('[id$="-status"]')).to_contain_text("保存していません。空欄（プランごとの値）、または")
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {
        "codex:codex-shared": {"codex_worker_quota_margin_percent": "20"}
    }

    await field.fill("")
    await margin.get_by_role("button", name="保存").click()
    await expect(margin.locator('[id$="-status"]')).to_have_text("保存しました。")
    await expect(row.locator("summary .settings-current-values")).to_have_text("プランごとの値")
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {
        "codex:codex-shared": {"codex_worker_quota_margin_percent": ""}
    }
    await _shot(page, "usage-codex-reserve-margin-blank")

    claude = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    claude_margin = (
        (await _open_account_settings(claude))
        .locator("form")
        .filter(has=page.get_by_label("claude_worker_quota_margin_percent", exact=True))
    )
    await claude_margin.get_by_label("claude_worker_quota_margin_percent", exact=True).fill("")
    await claude_margin.get_by_role("button", name="保存").click()
    await expect(claude_margin.locator('[id$="-status"]')).to_contain_text("保存していません。0以上100未満の数値（%）")


@pytest.mark.parametrize("width", [390, 320])
async def test_account_settings_fit_narrow_screens(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.goto(screen_harness.base_url + "/usage")
    await _wait_usage_loaded(page)
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    group = await _open_account_settings(section)
    await _shot(page, f"usage-account-settings-{width}")
    overflow = await group.evaluate(
        """node => {
          const edge = node.getBoundingClientRect().right;
          return [...node.querySelectorAll("label, input, select, button, span, p")]
            .filter(item => item.getBoundingClientRect().right > edge + 0.5).map(item => item.textContent);
        }"""
    )
    assert overflow == []


async def test_account_settings_explain_why_they_are_missing_without_an_account_identifier(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    _observe_local(now)
    usage_settings.record_metadata("claude", {"account": "euryale-claude", "contract": "max", "account_key": ""})
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    await expect(section.locator(".account-settings")).to_have_count(0)
    await expect(section).to_contain_text("このアカウントを識別できないため、アカウントごとの設定はできません。")


async def test_unmoved_host_values_are_shown_while_the_account_is_unknown(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    _observe_local(now)
    usage_settings.record_metadata("claude", {"account": "euryale-claude", "contract": "max", "account_key": ""})
    path = config_settings.config_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config_settings.load_config_strict() | {"claude_worker_quota_guard": "false"}), encoding="utf-8")
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    await expect(section).to_contain_text("設定は既定値で動きます。")
    await expect(section.locator(".metric-warning")).to_contain_text(
        "アカウントの設定へ移していない値があります（claude_worker_quota_guard=false）"
    )
    codex = page.locator("#usage-content .metric-section").filter(has_text="Codex（browser-test")
    await expect(codex.locator(".account-settings")).to_have_count(1)
    await expect(codex).not_to_contain_text("移していない値")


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
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    await playwright.async_api.expect(section.locator(".metric-percent").first).to_have_text("使用率 57%")


@pytest.mark.parametrize(
    ("tier", "source", "automatic", "shown"),
    [
        ("priority", "current", True, "高速・同額期間（今回確認）"),
        ("default", "current", True, "通常（今回確認）"),
        ("priority", "allocation", False, "高速（期間配分の判断）"),
    ],
)
async def test_codex_account_settings_show_the_last_start_decision_without_a_speed_row(
    screen_harness: _ScreenHarness,
    monkeypatch: pytest.MonkeyPatch,
    tier: str,
    source: Literal["current", "allocation"],
    automatic: bool,
    shown: str,
) -> None:
    _observe_local(time.time())
    decision = codex_fast_mode.FastTier(tier, "planType=plusは提供対象外", source, automatic=automatic)
    with codex_fast_mode.apply_outgoing_metadata({}, codex_fast_mode.outgoing_metadata(None, decision, record_start=True)):
        pass
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/usage")
    await _wait_usage_loaded(page)
    codex = page.locator("#usage-content .metric-section").filter(has_text="Codex（browser-test")
    group = codex.locator(".account-settings")
    await playwright.async_api.expect(group).to_contain_text(f"Codexの速度の最後の起動時判定: {shown}")
    await playwright.async_api.expect(_account_row(codex, "codex_fast_mode")).to_have_count(0)
    if source == "allocation" or tier == "default":
        await playwright.async_api.expect(group).not_to_contain_text("同額")


async def test_usage_sections_explain_that_nothing_is_observed_yet(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude")
    await expect(section).to_contain_text("利用枠をまだ観測していません。")
    await expect(section.locator(".account-settings")).to_have_count(0)
    await expect(page.locator("#usage-content .metric-section").filter(has_text="Codex")).to_have_count(0)


@pytest.mark.parametrize("width", [1280, 390, 320])
async def test_account_setting_selects_show_every_option_without_clipping(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.goto(screen_harness.base_url + "/usage")
    await _wait_usage_loaded(page)
    for name in ("Claude（browser-test）", "Codex（browser-test"):
        section = page.locator("#usage-content .metric-section").filter(has_text=name)
        await _open_account_settings(section)
        clipped = await section.locator(".account-settings").evaluate(
            """node => {
              // pyfltr: allow-comment 選択肢の最長の文と矢印が収まる幅（max-content）より狭く描かれた選択欄を探す。
              const clipped = [];
              for (const select of node.querySelectorAll("select")) {
                const shown = select.getBoundingClientRect().width;
                const previous = select.style.cssText;
                select.style.cssText += ";inline-size: max-content; max-inline-size: none; flex: none";
                const needed = select.getBoundingClientRect().width;
                select.style.cssText = previous;
                if (shown + 0.5 < needed) clipped.push(select.name);
              }
              return clipped;
            }"""
        )
        assert clipped == []
        await _shot(page, f"usage-account-selects-{width}-{name[:5]}")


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
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test")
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
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test・host-0")
    row = section.locator("article.metric-row").filter(has=page.get_by_role("heading", name="5時間"))
    await expect(section).to_contain_text("・".join(hosts))
    await expect(row.locator(".metric-percent")).to_have_text("使用率 46%")
