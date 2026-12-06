import asyncio
import datetime
import hashlib
import os
import pathlib
import re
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
            "claude_inventory": [],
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
                "claude_inventory": [],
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
        for hidden in ("追加利用分", "前の観測", "未取得", "ローカル", "起動元", "プラン", "ペース保護", "もつ見込み"):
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


def _serve_local_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        usage_refresh,
        "refresh_for_display",
        lambda **_: {**usage_settings.read_settings(), "refresh_context": usage_settings.context_id()},
    )
    monkeypatch.setattr(usage_refresh, "read_antigravity_usage", lambda: [])
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ())


def _right(account: str, identifier: str = "fixture-right") -> dict[str, object]:
    return {
        "id": identifier,
        "engine": "claude",
        "account": account,
        "scope": "weekly_all",
        "count": 1,
        "from": "2026-01-01T00:00:00+00:00",
        "until": "2099-12-16T13:59:00+09:00",
    }


async def _shot(page: playwright.async_api.Page, name: str) -> None:
    if destination := os.environ.get("ATK_USAGE_SCREENSHOTS"):
        await page.screenshot(path=pathlib.Path(destination) / f"{name}.png")


async def test_claude_reset_right_can_be_registered_and_removed_from_the_usage_screen(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": 1280, "height": 900})
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    open_button = section.get_by_role("button", name="リセット権を登録")
    await expect(open_button).to_be_visible()
    await expect(section).not_to_contain_text("ありません")
    form = section.get_by_role("form", name="リセット権の登録")
    await expect(form).to_have_count(0)
    await open_button.click()
    await expect(form.get_by_label("回数")).to_be_focused()
    await form.get_by_label("回数").fill("3")
    await form.get_by_label("期限").fill("2099-12-16T13:59")
    await _shot(page, "usage-right-form-filled")
    await form.get_by_role("button", name="キャンセル").click()
    await expect(form).to_have_count(0)
    await expect(open_button).to_be_focused()
    await open_button.click()
    await expect(form.get_by_label("回数")).to_have_value("1")
    await expect(form.get_by_label("期限")).to_have_value("")
    await _shot(page, "usage-right-form-reopened")
    await form.get_by_label("回数").fill("2")
    await form.get_by_label("期限").fill("2099-12-16T13:59")
    async with page.expect_response("**/api/usage/refresh"):
        await page.locator("#usage-refresh").click()
    await expect(form.get_by_label("回数")).to_have_value("2")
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
    await expect(form.get_by_label("回数")).to_have_value("2")
    await expect(form.get_by_label("期限")).to_have_value("2099-12-16T13:59")
    await form.get_by_role("button", name="登録").click()
    status = section.locator("#usage-claude-right-self-status")
    await expect(status).to_have_text("登録しました。")
    await expect(form).to_have_count(0)
    assert attempts[1]["account_key"] == _key("claude", "mail-a") and attempts[1]["count"] == 2
    await expect(section.get_by_text("週次リセット権 2回（12月16日 13:59まで）", exact=True)).to_be_visible()
    (entry,) = usage_settings.read_settings()["claude_reset_inventory"]
    assert entry["account"] == "euryale-claude" and entry["scope"] == "weekly_all"
    await page.unroute("**/api/usage/claude-reset-right")
    await section.get_by_role("button", name="週次リセット権（12月16日 13:59まで）を削除").click()
    await expect(status).to_have_text("削除しました。")
    await expect(section.get_by_text("週次リセット権", exact=False)).to_have_count(0)
    await expect(section).not_to_contain_text("ありません")
    assert usage_settings.read_settings()["claude_reset_inventory"] == []


@pytest.mark.parametrize("edited", [True, False])
async def test_reset_right_input_is_discarded_when_the_hosts_account_changes(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, edited: bool
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    usage_settings.update_claude_reset_inventory(
        lambda _entries: [_right("euryale-claude", "a-right"), _right("other-b", "b-right")]
    )
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": 1280, "height": 900})
    await page.goto(screen_harness.base_url + "/usage")
    section = page.locator("#usage-content .metric-section").filter(has_text="Claude（browser-test）")
    await section.get_by_role("button", name="リセット権を登録").click()
    form = section.get_by_role("form", name="リセット権の登録")
    if edited:
        await form.get_by_label("回数").fill("2")
        await form.get_by_label("期限").fill("2099-12-16T13:59")
    usage_settings.record_metadata("claude", {"account": "other-b", "contract": "max", "account_key": "mail-b"})
    async with page.expect_response("**/api/usage/refresh"):
        await page.locator("#usage-refresh").click()
    await expect(form).to_have_count(0)
    notice = page.locator("#usage-account-notices")
    if edited:
        await expect(notice.locator(".usage-account-notice > span")).to_have_text(
            "browser-testのClaudeのアカウントが変わったため、リセット権の入力を取り消しました。"
        )
    else:
        await expect(notice).to_have_text("")
    await _shot(page, f"usage-right-switched-{'edited' if edited else 'unedited'}")
    await section.get_by_role("button", name="リセット権を登録").click()
    await expect(form.get_by_label("回数")).to_have_value("1")
    await expect(form.get_by_label("期限")).to_have_value("")
    assert [entry["id"] for entry in usage_settings.read_settings()["claude_reset_inventory"]] == ["a-right", "b-right"]
    await section.get_by_role("button", name="週次リセット権（12月16日 13:59まで）を削除").click()
    await expect(section.locator("#usage-claude-right-self-status")).to_have_text("削除しました。")
    assert [entry["id"] for entry in usage_settings.read_settings()["claude_reset_inventory"]] == ["a-right"]


@pytest.mark.parametrize("registered", [False, True])
async def test_weekly_pace_guard_is_shown_only_while_it_stops_new_claude_work(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, registered: bool
) -> None:
    _observe_local(time.time())
    _serve_local_only(monkeypatch)
    if registered:
        usage_settings.update_claude_reset_inventory(lambda _entries: [_right("euryale-claude")])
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
        "週次のペース保護で、browser-testからのClaudeのサブスクリプション委譲の新規起動を止めています"
    )
    await expect(warning).to_contain_text("を止めています。上限に達する見込み（12月9日(水) 10:00）。リセットを待つか、")
    await expect(warning).to_contain_text("設定のclaude_worker_quota_guardで解除してください。")
    if registered:
        await expect(warning).to_contain_text("リセット権を使う")
    else:
        await expect(warning).not_to_contain_text("リセット権")
    await _shot(page, f"usage-guard-{'with' if registered else 'without'}-right")


@pytest.mark.parametrize("edited", [True, False])
@pytest.mark.parametrize("target", ["local", "remote"])
async def test_reset_right_drafts_follow_account_changes_even_when_sections_merge(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, target: str, edited: bool
) -> None:
    now = time.time()
    _observe_local(now)
    _serve_local_only(monkeypatch)
    hosts = ("stheno", "eco@circe")
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: hosts)
    monkeypatch.setattr(settings_routes, "_remote_hosts", lambda: hosts)
    accounts = {"": "mail-a", "stheno": "mail-a", "eco@circe": "mail-b"}
    saved: list[tuple[str, dict]] = []

    def display(host: str) -> dict[str, object]:
        return {
            "windows": [_window("claude", "weekly_all", 5, now)],
            "metadata": {"claude": {}, "codex": {}},
            "accounts": {"claude": {"key": _key("claude", accounts[host])}, "codex": {"key": None}},
            "claude_inventory": [],
            "refresh_failures": [],
        }

    monkeypatch.setattr(
        settings_routes, "_remote_snapshot", lambda host, **_: ({"settings": {}, "usage_display": display(host)}, None)
    )
    monkeypatch.setattr(settings_routes, "_remote_update", lambda host, payload: saved.append((host, payload)))
    owner = "" if target == "local" else "eco@circe"
    original = accounts[owner]
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": 1280, "height": 1400})
    content = page.locator("#usage-content")
    forms = content.get_by_role("form", name="リセット権の登録")
    notice = page.locator("#usage-account-notices")
    message = f"{owner or 'browser-test'}のClaudeのアカウントが変わったため、リセット権の入力を取り消しました。"

    def section_of(name: str) -> playwright.async_api.Locator:
        return content.locator(".metric-section").filter(has=page.locator("h3", has_text=re.compile(name)))

    async def switch(account: str) -> None:
        accounts[owner] = account
        if not owner:
            usage_settings.record_metadata("claude", {"account": f"local-{account}", "contract": "max", "account_key": account})
        async with (
            page.expect_response("**/api/usage/refresh"),
            page.expect_response(
                lambda response: (
                    response.url.endswith("/api/usage/remote") and "eco@circe" in (response.request.post_data or "")
                )
            ),
        ):
            await page.locator("#usage-refresh").click()

    async def open_form(name: str) -> None:
        await section_of(name).get_by_role("button", name="リセット権を登録").click()
        if edited:
            await forms.get_by_label("回数").fill("2")
            await forms.get_by_label("期限").fill("2099-12-16T13:59")

    async def discarded() -> None:
        await expect(forms).to_have_count(0)
        if edited:
            await expect(notice).to_contain_text(message)
        else:
            await expect(content).not_to_contain_text("入力を取り消しました")

    own_section = r"^Claude（browser-test" if target == "local" else r"^Claude（eco@circe）$"
    await page.goto(screen_harness.base_url + "/usage")
    await expect(section_of(r"^Claude（eco@circe）$")).to_have_count(1)
    # pyfltr: allow-comment 別アカウントへの切替。
    await open_form(own_section)
    await switch("mail-c")
    await discarded()
    # pyfltr: allow-comment 元のアカウントへの復帰で、下書きは戻らない。
    await switch(original)
    await expect(forms).to_have_count(0)
    # pyfltr: allow-comment 共有アカウントへの統合。
    await open_form(own_section)
    await switch("mail-b" if target == "local" else "mail-a")
    await discarded()
    if target == "remote" and edited:
        destination = os.environ.get("ATK_USAGE_SCREENSHOTS")
        for width in (1280, 375):
            await page.set_viewport_size({"width": width, "height": 1400})
            if destination:
                await page.screenshot(path=pathlib.Path(destination) / f"usage-right-merged-remote-{width}.png")
        await page.set_viewport_size({"width": 1280, "height": 1400})
    # pyfltr: allow-comment 共有からの分離。自ホストの入力は自ホストのアカウントが変わった時だけ捨てる。
    merged = r"^Claude（browser-test・stheno・eco@circe）$" if target == "remote" else r"^Claude（browser-test・eco@circe）$"
    await open_form(merged)
    await switch(original)
    if target == "local":
        await discarded()
    else:
        await expect(forms).to_have_count(1)
        await forms.get_by_role("button", name="キャンセル").click()
    # pyfltr: allow-comment 同じアカウントのままの再取得と、保存失敗からの再送。
    await open_form(own_section)
    await switch(original)
    await expect(forms).to_have_count(1)
    expected = "2" if edited else "1"
    await expect(forms.get_by_label("回数")).to_have_value(expected)
    await forms.get_by_label("期限").fill("2099-12-16T13:59")
    failures = [True]

    async def fail_once(route: playwright.async_api.Route) -> None:
        if failures:
            failures.pop()
            await route.fulfill(status=503, json={"error": "一時的に保存できません"})
        else:
            await route.continue_()

    await page.route("**/api/usage/claude-reset-right", fail_once)
    await forms.get_by_role("button", name="登録").click()
    await expect(forms.get_by_role("alert")).to_contain_text("保存できませんでした。")
    await expect(forms.get_by_label("回数")).to_have_value(expected)
    await forms.get_by_role("button", name="登録").click()
    await expect(forms).to_have_count(0)
    if target == "remote":
        assert [(host, payload["account_key"], payload["count"]) for host, payload in saved] == [
            ("eco@circe", _key("claude", "mail-b"), int(expected))
        ]
    else:
        (entry,) = usage_settings.read_settings()["claude_reset_inventory"]
        assert entry["count"] == int(expected) and entry["account"] == "local-mail-a"


async def test_discard_notices_are_status_and_close_only_by_their_own_host(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    _observe_local(now)
    _serve_local_only(monkeypatch)
    hosts = ("stheno", "eco@circe")
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: hosts)
    monkeypatch.setattr(settings_routes, "_remote_hosts", lambda: hosts)
    accounts = {"stheno": "mail-c", "eco@circe": "mail-b"}

    def display(host: str) -> dict[str, object]:
        return {
            "windows": [_window("claude", "weekly_all", 5, now)],
            "metadata": {"claude": {}, "codex": {}},
            "accounts": {"claude": {"key": _key("claude", accounts[host])}, "codex": {"key": None}},
            "claude_inventory": [],
            "refresh_failures": [],
        }

    monkeypatch.setattr(
        settings_routes, "_remote_snapshot", lambda host, **_: ({"settings": {}, "usage_display": display(host)}, None)
    )
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": 1280, "height": 1400})
    content = page.locator("#usage-content")
    notices = page.locator("#usage-account-notices")

    def section_of(host: str) -> playwright.async_api.Locator:
        return content.locator(".metric-section").filter(has=page.locator("h3", has_text=f"Claude（{host}）"))

    async def edit_and_switch(host: str, account: str) -> None:
        await section_of(host).get_by_role("button", name="リセット権を登録").click()
        await content.get_by_role("form", name="リセット権の登録").get_by_label("回数").fill("2")
        accounts[host] = account
        async with page.expect_response(
            lambda response: response.url.endswith("/api/usage/remote") and host in (response.request.post_data or "")
        ):
            await page.locator("#usage-refresh").click()
        await expect(content.get_by_role("form", name="リセット権の登録")).to_have_count(0)

    await page.goto(screen_harness.base_url + "/usage")
    await expect(notices).to_have_attribute("role", "status")
    await expect(section_of("eco@circe")).to_have_count(1)
    await edit_and_switch("eco@circe", "mail-d")
    await edit_and_switch("stheno", "mail-e")
    circe = "eco@circeのClaudeのアカウントが変わったため、リセット権の入力を取り消しました。"
    stheno = "sthenoのClaudeのアカウントが変わったため、リセット権の入力を取り消しました。"
    await expect(notices.locator(".usage-account-notice > span")).to_have_text([circe, stheno])
    destination = os.environ.get("ATK_USAGE_SCREENSHOTS")
    for width in (1280, 375):
        await page.set_viewport_size({"width": width, "height": 1400})
        if destination:
            await page.screenshot(path=pathlib.Path(destination) / f"usage-discard-notices-{width}.png")
    await page.set_viewport_size({"width": 1280, "height": 1400})
    await section_of("browser-test").get_by_role("button", name="リセット権を登録").click()
    await expect(notices.locator(".usage-account-notice > span")).to_have_text([circe, stheno])
    await content.get_by_role("form", name="リセット権の登録").get_by_role("button", name="キャンセル").click()
    await section_of("eco@circe").get_by_role("button", name="リセット権を登録").click()
    await expect(notices.locator(".usage-account-notice > span")).to_have_text([stheno])
    await notices.get_by_role("button", name="sthenoの取消の通知を閉じる").click()
    await expect(notices.locator(".usage-account-notice")).to_have_count(0)
    await expect(page.locator("#usage-refresh")).to_be_focused()
