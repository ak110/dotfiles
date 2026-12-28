import copy
import hashlib
import json
import os
import pathlib
import time
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import antigravity_usage, config, config_screen, usage_refresh
from agent_toolkit._atk.serve import settings_routes, usage_routes
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import usage_observation, usage_settings
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser, pytest.mark.asyncio(loop_scope="session")]

_DAY = 86400


def _observe_codex(now: float, stock: int | None) -> None:
    metadata: dict[str, object] = {"account": "codex-shared", "contract": "pro"}
    if stock is not None:
        metadata["reset_available_count"] = stock
    usage_settings.record_metadata("codex", metadata)
    window = usage_observation.QuotaWindow
    usage_observation.observe(
        [
            window(
                "codex",
                "codex-shared",
                "codex:primary",
                96,
                now + 4 * _DAY,
                now - 600,
                duration_seconds=7 * _DAY,
                contract="pro",
            )
        ],
    )


def _serve_local_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        usage_refresh,
        "refresh_for_display",
        lambda **_: {**usage_settings.read_settings(), "refresh_context": usage_settings.context_id()},
    )
    monkeypatch.setattr(antigravity_usage, "read_antigravity_usage", lambda: [])
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ())


async def _loaded_codex(page: playwright.async_api.Page, base_url: str) -> playwright.async_api.Locator:
    await page.goto(base_url + "/usage")
    await playwright.async_api.expect(page.locator("#usage-refresh")).not_to_have_attribute("aria-busy", "true", timeout=15_000)
    return page.locator("#usage-content .metric-section").filter(has_text="Codex")


async def _shot(page: playwright.async_api.Page, name: str) -> None:
    if destination := os.environ.get("ATK_USAGE_SCREENSHOTS"):
        await page.screenshot(path=pathlib.Path(destination) / f"{name}.png")


@pytest.mark.parametrize(("stock", "width"), [(0, 1440), (None, 390)])
async def test_codex_auto_reset_can_be_turned_on_without_reset_stock(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, stock: int | None, width: int
) -> None:
    _observe_codex(time.time(), stock)
    _serve_local_only(monkeypatch)
    await screen_harness.prepare_values()
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": width, "height": 900})
    codex = await _loaded_codex(page, screen_harness.base_url)
    if stock is not None:
        await expect(codex.locator(".metric-recovery")).to_contain_text("0回")
    usage = page.locator("#usage-workspace")
    await expect(
        usage.locator(
            "form, input, select, textarea, [data-setting], [data-payg-edit], a[href*='/settings?'], a[href$='/settings']"
        )
    ).to_have_count(0)
    await expect(usage).not_to_contain_text("アカウントの設定")
    await _shot(page, f"usage-read-only-{width}")

    await page.goto(screen_harness.base_url + "/settings?group=usage")
    group = page.locator("#settings-group-connections .account-settings")
    await expect(group).to_have_count(1)
    await expect(page.locator('[data-setting$="_permitted"]')).to_have_count(0)
    row = group.locator('[data-setting="codex_auto_reset"]')
    await row.locator("summary").click()
    field = row.get_by_label("browser-test", exact=True)
    for choice in ("true", "false", ""):
        await field.select_option(choice)
        await row.get_by_role("button", name="保存").click()
        await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
        expected = {"codex:codex-shared": {"codex_auto_reset": choice}} if choice else {}
        assert json.loads(config.resolve_mutable_setting("account_settings")) == expected
        await expect(field).to_have_value(choice)
        await row.locator("summary").click()
        await expect(row.locator("summary .settings-current-values")).to_have_text(choice or "false")
        await row.locator("summary").click()
    await group.scroll_into_view_if_needed()
    await _shot(page, f"settings-codex-auto-reset-{width}")
    overflow = await measure(
        group,
        """node => {
          const edge = node.getBoundingClientRect().right;
          return [...node.querySelectorAll("label, input, select, button, span, p")]
            .filter(item => item.getBoundingClientRect().right > edge + 0.5).map(item => item.textContent);
        }""",
    )
    assert overflow == []

    await expect(group.get_by_role("heading")).to_have_text("codex:codex-shared")


@routed_responses
@pytest.mark.parametrize("peer_value", ["false", "true"])
async def test_shared_account_shows_each_known_origin_without_another_editor(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, peer_value: str
) -> None:
    _serve_local_only(monkeypatch)
    snapshot: dict = dict(config_screen.settings_snapshot(tmp_path))
    snapshot.update(shared_identity="fixture-shared", hosts=["fixture-peer"])
    snapshot["settings"]["account_settings"]["shared"] = True
    snapshot["codex_account"] = "codex:fixture"
    item = {
        "key": "codex_auto_reset",
        "choices": ["true", "false"],
        "origin": "default",
        "value": "false",
        "description": "Codexの自動リセット",
    }
    snapshot["usage_display"] = {
        "accounts": {"codex": {"key": "fixture-account"}},
        "account_settings": {"codex": [item]},
    }
    peer = copy.deepcopy(snapshot)
    peer.update(settings_state="ready")
    peer["usage_display"]["account_settings"]["codex"][0].update(value=peer_value, origin="account")
    posts: list[str] = []

    async def settings(route: playwright.async_api.Route) -> None:
        if route.request.method != "GET":
            posts.append(route.request.method)
        await route.fulfill(json=peer if "host=fixture-peer" in route.request.url else snapshot)

    page = screen_harness.page
    await page.set_viewport_size({"width": 320, "height": 640})
    await page.route("**/api/settings**", settings)
    await page.goto(screen_harness.base_url + "/settings?group=usage")
    account = page.locator('[data-setting="codex_auto_reset"]')
    await account.locator("summary").click()
    expect = playwright.async_api.expect
    await expect(account.get_by_role("combobox")).to_have_count(1)
    await expect(account.locator(".settings-row-note")).to_have_text("browser-testの実効値: false（既定値）")
    await expect(account.locator(".settings-shared-peer-notes")).to_have_text(
        f"fixture-peerの実効値: {peer_value}（アカウントの設定）"
    )
    assert posts == []
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")


async def test_settings_target_only_the_selected_account(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _observe_codex(time.time(), 0)
    _serve_local_only(monkeypatch)
    host = "fixture-peer"
    account = "codex:peer"
    account_key = hashlib.sha256(account.encode()).hexdigest()
    saved: str | None = None
    monkeypatch.setattr(config_access, "remote_hosts", lambda: (host,))

    def snapshot(target: str, **_options: bool) -> tuple[dict, None]:
        assert target == host
        item = {
            "key": "codex_auto_reset",
            "choices": ["true", "false"],
            "origin": "account" if saved else "default",
            "value": saved or "false",
            "description": "Codexの自動リセット",
        }
        return {
            "settings": {},
            "codex_account": account,
            "usage_display": {
                "accounts": {"codex": {"key": account_key}},
                "account_settings": {"codex": [item]},
            },
        }, None

    def update(target: str, payload: dict, _expected: object) -> None:
        nonlocal saved
        assert target == host
        assert payload == {
            "action": "account-setting",
            "engine": "codex",
            "key": "codex_auto_reset",
            "account_key": account_key,
            "value": "true",
        }
        saved = payload["value"]

    monkeypatch.setattr(config_access, "remote_snapshot", snapshot)
    monkeypatch.setattr(settings_routes, "_remote_update", update)
    await screen_harness.prepare_values()
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/settings?group=usage")
    accounts = page.locator("#settings-group-connections .account-settings")
    local = accounts.filter(has=page.get_by_role("heading", name="codex:codex-shared"))
    remote = accounts.filter(has=page.get_by_role("heading", name=account))
    await expect(accounts).to_have_count(2)
    await local.locator("summary").click()
    await local.get_by_label("browser-test", exact=True).select_option("false")
    await remote.locator("summary").click()
    await expect(remote.locator(".settings-default-value")).to_contain_text("既定値:")
    await expect(remote.locator(".settings-row-note")).to_have_text("実効値: false（既定値）")
    await remote.get_by_label(host, exact=True).select_option("true")
    await remote.get_by_role("button", name="保存").click()
    await expect(remote.locator(".settings-item-result")).to_have_text("保存しました。")
    assert saved == "true"
    await expect(remote.locator(".settings-row-note")).to_have_text("実効値: true（アカウントの設定）")
    await expect(local.get_by_label("browser-test", exact=True)).to_have_value("false")
    assert json.loads(config.resolve_mutable_setting("account_settings")) == {}


@routed_responses
async def test_deleted_account_setting_shows_the_default_before_the_host_is_read_again(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_local_only(monkeypatch)
    snapshot: dict = dict(config_screen.settings_snapshot(tmp_path))
    snapshot.update(hosts=["fixture-peer"], codex_account="codex:fixture")
    item = {
        "key": "codex_auto_reset",
        "choices": ["true", "false"],
        "origin": "account",
        "value": "true",
        "description": "Codexの自動リセット",
    }
    peer = copy.deepcopy(snapshot)
    peer.update(
        settings_state="ready",
        usage_display={"accounts": {"codex": {"key": "fixture-account"}}, "account_settings": {"codex": [item]}},
    )
    snapshot["usage_display"] = {"accounts": {}, "account_settings": {}}
    posts: list[typing.Any] = []

    async def settings(route: playwright.async_api.Route) -> None:
        if route.request.method == "POST":
            posts.append(route.request.post_data_json)
            await route.fulfill(json={"saved": True})
        elif "host=fixture-peer" not in route.request.url:
            await route.fulfill(json=snapshot)
        elif posts:
            await route.fulfill(json={"settings_state": "pending", "hosts": ["fixture-peer"], "automatic_errors": {}})
        else:
            await route.fulfill(json=peer)

    page = screen_harness.page
    await page.route("**/api/settings**", settings)
    await page.goto(screen_harness.base_url + "/settings?group=usage")
    row = page.locator('[data-setting="codex_auto_reset"]')
    await row.locator("summary").click()
    expect = playwright.async_api.expect
    await expect(row.locator(".settings-row-note")).to_have_text("実効値: true（アカウントの設定）")
    await row.get_by_role("combobox").select_option("")
    await row.get_by_role("button", name="保存").click()
    await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    assert [post["value"] for post in posts] == [None]
    await expect(row.locator(".settings-row-note")).to_have_text("実効値: false（既定値）")
    await expect(row.locator("summary .settings-current-values")).to_contain_text("false")
