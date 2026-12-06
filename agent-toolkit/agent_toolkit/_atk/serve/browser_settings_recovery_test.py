import asyncio
import copy
import pathlib
import threading

import playwright.async_api
import pytest

from agent_toolkit._atk import config, config_settings
from agent_toolkit._atk.serve import settings_routes
from agent_toolkit._atk.serve.browser_settings_test import (  # noqa: F401  # pylint: disable=unused-import
    _open_setting,
    isolate_observation_refresh,
)
from agent_toolkit._atk.serve.browser_support_test import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)

pytestmark = [pytest.mark.browser]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    "expected",
    [("first-host", "second-host"), ("first-host", "before-host"), ("first-host", "second-host", "first-host")],
)
async def test_pending_save_blocks_only_the_latest_requested_value(
    screen_harness: _ScreenHarness, expected: tuple[str, ...]
) -> None:
    config_settings.save_config({"serve_host": "before-host"})
    page = screen_harness.page
    sent: list[str] = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def delay_save(route: playwright.async_api.Route) -> None:
        if route.request.method == "POST":
            payload = route.request.post_data_json
            assert isinstance(payload, dict)
            value = payload["value"]
            sent.append(value)
            if len(sent) == 1:
                first_started.set()
                await release_first.wait()
        await route.continue_()

    await page.route("**/api/settings", delay_save)
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    editor = page.locator('[data-setting="serve_host"]')
    await _open_setting(editor)
    field = editor.get_by_label("browser-test", exact=True)
    save = editor.get_by_role("button", name="保存", exact=True)
    expect = playwright.async_api.expect
    result = editor.locator("[data-row-result]")
    try:
        await field.fill(expected[0])
        await save.click()
        await asyncio.wait_for(first_started.wait(), timeout=4)
        await expect(save).to_be_disabled()
        await expect(save).to_be_focused()
        await save.press("Enter")
        for value in expected[1:]:
            await field.fill(value)
            await expect(result).to_have_text("前の値を保存中")
            await expect(save).to_be_enabled()
            await save.click()
            await expect(save).to_be_disabled()
            await expect(save).to_be_focused()
            await expect(result).to_have_text("保存中")
        assert sent == ["first-host"]
    finally:
        release_first.set()
    await expect(result).to_contain_text(f"保存しました: {expected[-1]}")
    assert sent == list(expected)
    assert config_settings.load_config()["serve_host"] == expected[-1]
    await expect(page.locator("#settings-unsaved")).to_be_empty()


@pytest.mark.asyncio(loop_scope="session")
async def test_remote_host_settings_are_limited_to_the_local_setting_list(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_settings.save_config({"remote_hosts": '["demo-host"]'})
    # 旧版のatkは、このホストに無い設定とその保存値を返しうる。  # pyfltr: allow-comment
    snapshot = {"settings": {"retired_remote_setting": {"saved": '[{"id":"retired-saved-value"}]'}}, "paths": {}}
    monkeypatch.setattr(settings_routes, "_remote_snapshot", lambda _host, **_kwargs: (snapshot, None))
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("利用枠", exact=True).click()
    expect = playwright.async_api.expect
    await expect(page.locator('[data-setting="claude_usage_limit_wait"] [data-host="demo-host"]')).to_contain_text(
        "このホストのatkにはない設定です"
    )
    await expect(page.locator('[data-setting="retired_remote_setting"]')).to_have_count(0)
    await expect(page.locator("#settings-content")).not_to_contain_text("retired-saved-value")


@pytest.mark.asyncio(loop_scope="session")
async def test_settings_periodic_read_preserves_draft_and_reports_a_newer_saved_value(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    page = screen_harness.page
    await page.set_viewport_size({"width": 1440, "height": 1000})
    await page.clock.install()
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    editor = page.locator('[data-setting="serve_host"]')
    field = editor.get_by_label("browser-test", exact=True)
    await _open_setting(editor)
    await field.fill("draft-host")
    await field.evaluate("field => field.setSelectionRange(2, 5)")
    field_before = await field.evaluate("control => control.getBoundingClientRect().top")
    config.update_settings({"action": "set", "key": "serve_host", "value": "saved-host"})
    await page.clock.fast_forward(30_000)
    expect = playwright.async_api.expect
    result = editor.locator("[data-row-result]")
    await expect(result).to_have_text("保存値が変わりました（最新: saved-host）。保存すると入力した値で上書きします。")
    await expect(field).to_have_value("draft-host")
    await expect(field).to_be_focused()
    assert await field.evaluate("field => [field.selectionStart, field.selectionEnd]") == [2, 5]
    assert await field.evaluate("control => control.getBoundingClientRect().top") == pytest.approx(field_before, abs=1)
    await expect(page.locator("#settings-unsaved")).to_contain_text("未保存の変更: 1件")
    assert config_settings.load_config()["serve_host"] == "saved-host"
    await editor.get_by_role("button", name="保存", exact=True).click()
    await expect(result).to_contain_text("保存しました: draft-host")
    await expect(page.locator("#settings-unsaved")).to_be_empty()
    assert config_settings.load_config()["serve_host"] == "draft-host"


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("next_value", ["draft-host", "other-host"])
async def test_saving_over_an_unseen_change_is_rejected_with_the_latest_value(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, next_value: str
) -> None:
    """拒否の後に同じ入力で保存し直すと上書きし、保存済みの値へ戻して保存すると古い失敗だけを消す。  pyfltr: allow-comment"""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    editor = page.locator('[data-setting="serve_host"]')
    field = editor.get_by_label("browser-test", exact=True)
    await _open_setting(editor)
    await field.fill("draft-host")
    config.update_settings({"action": "set", "key": "serve_host", "value": "other-host"})
    await editor.get_by_role("button", name="保存", exact=True).click()
    expect = playwright.async_api.expect
    await expect(editor.get_by_role("alert")).to_contain_text("保存値が他で変更されました。最新の保存値: other-host")
    await expect(field).to_have_value("draft-host")
    assert config_settings.load_config()["serve_host"] == "other-host"
    await field.fill(next_value)
    await editor.get_by_role("button", name="保存", exact=True).click()
    if next_value == "draft-host":
        await expect(editor.locator("[data-row-result]")).to_contain_text("保存しました: draft-host")
    else:
        await expect(editor.locator(".settings-item-result")).to_have_text("変更はありません。")
        await expect(editor.get_by_role("alert")).to_have_count(0)
        await expect(editor.locator("[data-row-result]")).to_have_text("")
    assert config_settings.load_config()["serve_host"] == next_value


@pytest.mark.asyncio(loop_scope="session")
async def test_settings_search_and_unsaved_navigation(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    search = page.get_by_label("設定を検索")
    await search.fill("serve_host")
    editor = page.locator('[data-setting="serve_host"]')
    await expect(editor).to_be_visible()
    await expect(page.locator('[data-setting="execute_model"]')).to_be_hidden()
    await _open_setting(editor)
    await editor.get_by_label("browser-test", exact=True).fill("draft-host")
    await expect(page.locator("#settings-unsaved")).to_contain_text("未保存の変更: 1件")
    page.once("dialog", lambda dialog: dialog.dismiss())
    await page.get_by_role("navigation", name="画面").get_by_role("link", name="セッション").click()
    await expect(editor.get_by_label("browser-test", exact=True)).to_have_value("draft-host")
    await search.fill("")
    await page.get_by_role("button", name="serve_hostへ移動").click()
    await expect(editor.get_by_label("browser-test", exact=True)).to_be_focused()
    await page.get_by_role("button", name="未保存の変更を取り消す").click()
    await expect(page.locator("#settings-unsaved")).to_be_empty()


@pytest.mark.parametrize("same_shared", [True, False])
@pytest.mark.asyncio(loop_scope="session")
async def test_shared_setting_has_one_common_row_and_saves_locally(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, same_shared: bool
) -> None:
    snapshot = config.settings_snapshot(tmp_path)
    shared = snapshot["settings"]["execute_model"]
    shared.update(shared=True, shared_sync=True, saved="claude:sonnet/medium", effective="claude:sonnet/medium")
    snapshot.update(shared_identity="same", hosts=["remote"])
    peer = copy.deepcopy(snapshot)
    peer.update(settings_state="ready", shared_identity="same" if same_shared else "other")
    posts: list[tuple[str, dict]] = []

    async def settings(route: playwright.async_api.Route) -> None:
        is_remote = "host=remote" in route.request.url
        if route.request.method == "POST":
            body = route.request.post_data_json
            assert isinstance(body, dict)
            posts.append(("remote" if is_remote else "", body))
            target = peer if is_remote else snapshot
            target["settings"]["execute_model"]["saved"] = posts[-1][1]["value"]
            await route.fulfill(json={"saved": True})
        else:
            await route.fulfill(json=peer if is_remote else snapshot)

    page = screen_harness.page
    await page.route("**/api/settings**", settings)
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    editor = page.locator('[data-setting="execute_model"]')
    await _open_setting(editor)
    common = editor.get_by_label("共通")
    await expect(common).to_have_value("claude:sonnet/medium")
    await expect(editor.get_by_label("browser-test", exact=True)).to_have_count(0)
    other = editor.get_by_label("remote（共有外）")
    await expect(other).to_have_count(0 if same_shared else 1)
    await common.fill("codex:sol/high")
    await editor.get_by_role("button", name="保存", exact=True).click()
    await expect(editor.locator('[data-host=""] [data-row-result]')).to_contain_text("保存しました: codex:sol/high")
    assert posts == [
        ("", {"action": "set", "key": "execute_model", "value": "codex:sol/high", "expected": "claude:sonnet/medium"})
    ]
    review = page.locator('[data-setting="review_model"]')
    await _open_setting(review)
    await expect(review.get_by_label("browser-test", exact=True)).to_be_visible()
    await expect(review.get_by_label("remote")).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_retrying_a_failed_host_keeps_editing_in_another_item(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    config_settings.save_config({"remote_hosts": '["cold", "offline"]'})
    snapshot = config.settings_snapshot(tmp_path)
    unavailable = {"cold", "offline"}
    release = threading.Event()

    def remote_snapshot(host: str, **_kwargs):
        if host in unavailable:
            raise ValueError("SSH接続に失敗しました")
        assert release.wait(8)
        return copy.deepcopy(snapshot), None

    monkeypatch.setattr(settings_routes, "_remote_snapshot", remote_snapshot)
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    host_item = page.locator('[data-setting="serve_host"]')
    await _open_setting(host_item)
    cold = host_item.locator('[data-host="cold"]')
    await expect(cold).to_contain_text("取得できません")
    failures = page.locator("#settings-group-serve [data-host-failures]")
    await expect(failures.locator('[data-failed-host="cold"]')).to_contain_text("cold: SSH接続に失敗しました")
    unavailable.remove("cold")
    port = page.locator('[data-setting="serve_port"]')
    port_field = port.get_by_label("browser-test", exact=True)
    await failures.locator('[data-failed-host="cold"]').get_by_role("button", name="再取得").click()
    try:
        await _open_setting(port)
        await port_field.fill("54010")
        await port_field.evaluate("field => { field.setSelectionRange(1, 3); window.recoveryInput = field; }")
    finally:
        release.set()
    await expect(host_item.get_by_label("cold")).to_be_visible()
    await expect(port_field).to_be_focused()
    assert await port_field.evaluate(
        "field => field === window.recoveryInput && field.selectionStart === 1 && field.selectionEnd === 3"
    )
    await page.keyboard.type("9")
    await expect(port_field).to_have_value("5910")
    await expect(host_item.locator('[data-host="offline"]')).to_contain_text("取得できません")
    await expect(failures.get_by_role("button", name="再取得")).to_have_count(1)
