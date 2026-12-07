import hashlib
import json
import os
import pathlib
import re
import subprocess
import time

import playwright.async_api
import pytest

from agent_toolkit._atk import config, usage_refresh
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
    await expect(warning).to_contain_text("下の「このアカウントの設定」で週次枠の保護を無効にするか余裕幅を調整してください。")
    await expect(warning).not_to_contain_text("リセット権")
    await expect(warning).not_to_contain_text("ペース保護")
    claude_details = section.locator("details.account-settings")
    await expect(claude_details).to_have_attribute("open", "")
    await expect(claude_details.locator(".account-settings-values")).not_to_be_visible()
    await _shot(page, "usage-guard")


async def _open_account_settings(section: playwright.async_api.Locator) -> playwright.async_api.Locator:
    details = section.locator("details.account-settings")
    await details.locator("summary").click()
    return details


async def test_account_settings_are_edited_in_the_account_section_and_saved_to_the_shared_table(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    details = section.locator("details.account-settings")
    await expect(details).not_to_have_attribute("open", "")
    await expect(details.locator("summary")).to_contain_text("週次枠の保護 有効 / 余裕幅 10%")
    assert await details.locator("summary").evaluate("node => getComputedStyle(node, '::before').content") == '"▸"'
    await _open_account_settings(section)
    assert await details.locator("summary").evaluate("node => getComputedStyle(node, '::before').content") == '"▾"'
    await expect(details.locator(".account-settings-values")).not_to_be_visible()
    waits = details.get_by_label("利用上限での待機", exact=True).locator("option")
    await expect(waits).to_have_text(["待たずに次の候補へ進む", "5時間枠の上限だけ待つ", "週次枠も含めて常に待つ"])
    guard = details.locator("form").filter(has=page.get_by_label("週次枠の保護", exact=True))
    await expect(guard).to_contain_text("既定値")
    await expect(guard).to_contain_text("新規起動を止めるか")
    await expect(details).not_to_contain_text("claude_worker_quota_guard")
    await guard.get_by_label("週次枠の保護", exact=True).select_option("false")
    await guard.get_by_role("button", name="保存").click()
    await expect(guard.locator('[id$="-status"]')).to_have_text("保存しました。")
    await expect(guard).to_contain_text("このアカウントの設定")
    await expect(details.locator("summary")).to_contain_text("週次枠の保護 無効")
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {
        "claude:mail-a": {"claude_worker_quota_guard": "false"}
    }
    assert config.resolve_mutable_setting("claude_worker_quota_guard") == "true"
    await page.reload()
    await _open_account_settings(section)
    guard = details.locator("form").filter(has=page.get_by_label("週次枠の保護", exact=True))
    await expect(guard.get_by_label("週次枠の保護", exact=True)).to_have_value("false")
    await guard.locator('[id$="-clear"]').click()
    await expect(guard).to_contain_text("既定値")
    assert config.resolve_mutable_setting("account_settings") == "{}"
    codex = page.locator("#usage-content .metric-section").filter(has_text="Codex（browser-test")
    await _open_account_settings(codex)
    wait = codex.locator("details.account-settings form").filter(has=page.get_by_label("利用上限での待機", exact=True))
    await wait.get_by_label("利用上限での待機", exact=True).select_option("always")
    await wait.get_by_role("button", name="保存").click()
    await expect(wait.locator('[id$="-status"]')).to_have_text("保存しました。")
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {
        "codex:codex-shared": {"codex_usage_limit_wait": "always"}
    }
    fast = codex.locator("details.account-settings form").filter(has=page.get_by_label("高速モード", exact=True))
    await expect(fast.get_by_label("高速モード", exact=True).locator("option")).to_have_text(["自動判定", "高速", "通常"])


async def test_account_setting_status_belongs_to_its_own_setting_and_invalid_input_is_not_saved(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    details = await _open_account_settings(section)
    margin = details.locator("form").filter(has=page.get_by_label("余裕幅", exact=True))
    wait = details.locator("form").filter(has=page.get_by_label("利用上限での待機", exact=True))
    await expect(margin).to_contain_text("0以上100未満の数値（%）")
    await margin.get_by_label("余裕幅", exact=True).fill("25")
    await margin.get_by_role("button", name="保存").click()
    await expect(margin.locator('[id$="-status"]')).to_have_text("保存しました。")
    await wait.get_by_label("利用上限での待機", exact=True).select_option("always")
    await expect(wait.locator('[id$="-status"]')).to_have_text("")
    await margin.get_by_label("余裕幅", exact=True).fill("100")
    await expect(margin.locator('[id$="-status"]')).to_have_text("")
    await margin.get_by_role("button", name="保存").click()
    await expect(margin.locator('[id$="-status"]')).to_contain_text("保存していません。0以上100未満の数値（%）")
    await expect(margin.get_by_label("余裕幅", exact=True)).to_have_attribute("aria-invalid", "true")
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {
        "claude:mail-a": {"claude_worker_quota_margin_percent": "25"}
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
    codex = page.locator("#usage-content .metric-section").filter(has_text="Codex（browser-test")
    details = await _open_account_settings(codex)
    margin = details.locator("form").filter(has=page.get_by_label("取り置きの幅", exact=True))
    field = margin.get_by_label("取り置きの幅", exact=True)
    await expect(field).to_have_attribute("placeholder", "プランごとの値")
    hint = margin.locator(".account-setting-hint")
    await expect(hint).to_have_text(
        "Codexの週次枠の取り置きで、使用率の閾値を100%から差し引く幅（%）。"
        "空欄（プランごとの値）、または0以上100未満の数値（%）で入力する。"
    )
    await field.fill("20")
    await margin.get_by_role("button", name="保存").click()
    await expect(margin.locator('[id$="-status"]')).to_have_text("保存しました。")
    await expect(details.locator("summary")).to_contain_text("取り置きの幅 20%")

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
    await expect(details.locator("summary")).to_contain_text("取り置きの幅 プランごとの値")
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {
        "codex:codex-shared": {"codex_worker_quota_margin_percent": ""}
    }
    await _shot(page, "usage-codex-reserve-margin-blank")

    claude = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    claude_margin = (await _open_account_settings(claude)).locator("form").filter(has=page.get_by_label("余裕幅", exact=True))
    await claude_margin.get_by_label("余裕幅", exact=True).fill("")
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
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    details = await _open_account_settings(section)
    await _shot(page, f"usage-account-settings-{width}")
    boxes = await details.evaluate(
        """node => {
          const edge = node.getBoundingClientRect().right;
          return {
            overflow: [...node.querySelectorAll("label, input, select, button, span, p")]
              .filter(item => item.getBoundingClientRect().right > edge + 0.5).map(item => item.textContent),
            widths: [...node.querySelectorAll("input, select")].map(item => Math.round(item.getBoundingClientRect().width)),
          };
        }"""
    )
    assert boxes["overflow"] == []
    assert len(set(boxes["widths"])) == 1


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
    await expect(section.locator("details.account-settings")).to_have_count(0)
    await expect(section).to_contain_text("このアカウントを識別できないため、アカウントごとの設定はできません。")


async def test_usage_sections_explain_that_nothing_is_observed_yet(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude")
    await expect(section).to_contain_text("利用枠をまだ観測していません。")
    await expect(section.locator("details.account-settings")).to_have_count(0)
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
    for name in ("Claude（browser-test）", "Codex（browser-test"):
        section = page.locator("#usage-content .metric-section").filter(has_text=name)
        await _open_account_settings(section)
        clipped = await section.locator("details.account-settings").evaluate(
            """node => {
              const canvas = document.createElement("canvas").getContext("2d");
              const clipped = [];
              for (const select of node.querySelectorAll("select")) {
                const style = getComputedStyle(select);
                canvas.font = `${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;
                const room = select.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight) - 24;
                for (const option of select.options) {
                  if (canvas.measureText(option.text).width > room) clipped.push(option.text);
                }
              }
              return clipped;
            }"""
        )
        assert clipped == []
        await _shot(page, f"usage-account-selects-{width}-{name[:5]}")
