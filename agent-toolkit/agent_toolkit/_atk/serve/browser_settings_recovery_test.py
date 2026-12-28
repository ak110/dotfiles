import asyncio
import copy
import json
import pathlib
import threading
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen, config_settings, config_usage
from agent_toolkit._atk.serve.browser_settings_test import (  # noqa: F401
    _observe_settings_reads,
    _open_setting,
    _wait_settings_read,
    add_temporary,
    isolate_observation_refresh,
)
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import usage_settings
from agent_toolkit._testing import serve_layout_guard
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    press_when_ready,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses, wait_out_resends
from agent_toolkit._testing.serve_browser_wi_support import _restore_draft

pytestmark = [pytest.mark.browser]

_READ_AGAIN = """["", "remote"].forEach(host => document.dispatchEvent(
    new CustomEvent("atk-observation", {detail: {kind: "settings", host}})))"""


@routed_responses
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
    result = editor.locator(".settings-item-result")
    try:
        await field.fill(expected[0])
        await save.click()
        await first_started.wait()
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
    await expect(result).to_have_text("保存しました。")
    await expect(field).to_have_value(expected[-1])
    assert sent == list(expected)
    assert config_settings.load_config()["serve_host"] == expected[-1]
    await expect(editor.locator(":scope > summary .settings-draft-state")).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_remote_host_settings_are_limited_to_the_local_setting_list(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_settings.save_config({"remote_hosts": '["demo-host"]'})
    snapshot = {"settings": {"retired_remote_setting": {"saved": '[{"id":"retired-saved-value"}]'}}, "paths": {}}
    monkeypatch.setattr(config_access, "remote_snapshot", lambda _host, **_kwargs: (snapshot, None))
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("環境", exact=True).click()
    expect = playwright.async_api.expect
    await expect(page.locator('[data-setting="agents_concurrency"] [data-host="demo-host"]')).to_contain_text(
        "このホストのatkにはない設定です"
    )
    await expect(page.locator('[data-setting="retired_remote_setting"]')).to_have_count(0)
    await expect(page.locator("#settings-content")).not_to_contain_text("retired-saved-value")


@pytest.mark.asyncio(loop_scope="session")
async def test_settings_periodic_read_preserves_draft_and_reports_a_newer_saved_value(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    field_before = await measure(field, "control => control.getBoundingClientRect().top")
    config_screen.update_settings({"action": "set", "key": "serve_host", "value": "saved-host"})
    await page.clock.fast_forward(30_000)
    expect = playwright.async_api.expect
    result = editor.locator("[data-row-result]")
    await expect(result).to_have_text("保存値が変わりました（最新: saved-host）。保存すると入力した値で上書きします。")
    await expect(field).to_have_value("draft-host")
    await expect(field).to_be_focused()
    assert await field.evaluate("field => [field.selectionStart, field.selectionEnd]") == [2, 5]
    assert await measure(field, "control => control.getBoundingClientRect().top") == pytest.approx(field_before, abs=1)
    await expect(editor.locator(":scope > summary .settings-draft-state")).to_be_visible()
    assert config_settings.load_config()["serve_host"] == "saved-host"
    await editor.get_by_role("button", name="保存", exact=True).click()
    await expect(editor.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(result).to_have_text("")
    await expect(editor.locator(":scope > summary .settings-draft-state")).to_be_hidden()
    assert config_settings.load_config()["serve_host"] == "draft-host"


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("next_value", ["draft-host", "other-host"])
async def test_saving_over_an_unseen_change_is_rejected_with_the_latest_value(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, next_value: str
) -> None:
    page = screen_harness.page
    await _observe_settings_reads(page)
    await page.goto(screen_harness.base_url + "/settings")
    await _wait_settings_read(page)
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    editor = page.locator('[data-setting="serve_host"]')
    field = editor.get_by_label("browser-test", exact=True)
    await _open_setting(editor)
    await field.fill("draft-host")
    config_screen.update_settings({"action": "set", "key": "serve_host", "value": "other-host"})
    await editor.get_by_role("button", name="保存", exact=True).click()
    expect = playwright.async_api.expect
    await expect(editor.get_by_role("alert")).to_contain_text("保存値が他で変更されました。最新の保存値: other-host")
    await expect(field).to_have_value("draft-host")
    assert config_settings.load_config()["serve_host"] == "other-host"
    await field.fill(next_value)
    save = editor.get_by_role("button", name="保存", exact=True)
    if next_value == "draft-host":
        await save.click()
        await expect(editor.locator(".settings-item-result")).to_have_text("保存しました。")
    else:
        await expect(save).to_be_disabled()
        await expect(editor.get_by_role("alert")).to_have_count(0)
        await expect(editor.locator("[data-row-result]")).to_have_text("")
    assert config_settings.load_config()["serve_host"] == next_value


@pytest.mark.asyncio(loop_scope="session")
async def test_settings_search_and_unsaved_value_is_restorable_after_leaving(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    search = page.get_by_label("設定を検索")
    await search.fill("serve_host")
    editor = page.locator('[data-setting="serve_host"]')
    await expect(editor).to_be_visible()
    other = page.locator('[data-setting="serve_port"]')
    await expect(other).to_have_count(1)
    await expect(other).to_be_hidden()
    await _open_setting(editor)
    await editor.get_by_label("browser-test", exact=True).fill("draft-host")
    await expect(editor.locator(":scope > summary .settings-draft-state")).to_be_visible()
    await page.get_by_role("navigation", name="画面").get_by_role("link", name="セッション").click()
    await expect(page.locator("#screen-sessions")).to_be_visible()
    await page.get_by_role("navigation", name="画面").get_by_role("link", name="設定").click()
    await expect(editor.get_by_label("browser-test", exact=True)).to_have_value("127.0.0.1")
    await _restore_draft(editor)
    await expect(editor.get_by_label("browser-test", exact=True)).to_have_value("draft-host")


@routed_responses
@pytest.mark.parametrize("same_shared", [True, False])
@pytest.mark.asyncio(loop_scope="session")
async def test_shared_setting_has_one_common_row_and_saves_locally(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, same_shared: bool
) -> None:
    snapshot = config_screen.settings_snapshot(tmp_path)
    shared = snapshot["settings"]["agents_concurrency"]
    shared.update(shared=True, saved="2", effective="2", source="共有")
    snapshot["shared_identity"] = "same"
    peer = copy.deepcopy(snapshot)
    peer["shared_identity"] = "same" if same_shared else "other"
    peer["settings"]["agents_concurrency"]["source"] = "AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY"
    overridden = copy.deepcopy(peer)
    overridden["settings"]["agents_concurrency"].update(effective="4", source="一時指定")
    posts: list[tuple[str, dict]] = []

    async def settings(route: playwright.async_api.Route) -> None:
        is_remote = "host=remote" in route.request.url
        if route.request.method == "POST":
            body = route.request.post_data_json
            assert isinstance(body, dict)
            posts.append(("remote" if is_remote else "", body))
            target = peer if is_remote else snapshot
            target["settings"]["agents_concurrency"]["saved"] = posts[-1][1]["value"]
            await route.fulfill(json={"saved": True})
        else:
            is_overridden = "host=overridden" in route.request.url
            remote_snapshot = overridden if is_overridden else peer
            data = {**remote_snapshot, "settings_state": "ready"} if is_remote or is_overridden else snapshot
            await route.fulfill(json={**data, "hosts": ["remote", "overridden"]})

    page = screen_harness.page
    await page.route("**/api/settings**", settings)
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    navigation = page.get_by_role("navigation", name="設定の分類")
    await navigation.get_by_role("button", name="環境", exact=True).click()
    editor = page.locator('[data-setting="agents_concurrency"]')
    await _open_setting(editor)
    common = editor.get_by_label("共通")
    await expect(common).to_have_value("2")
    await expect(editor.get_by_label("browser-test", exact=True)).to_have_count(0)
    other = editor.get_by_label("remote（共有外）")
    await expect(other).to_have_count(0 if same_shared else 1)
    await expect(editor.get_by_role("textbox")).to_have_count(1 if same_shared else 3)
    peer_notes = editor.locator(".settings-shared-peer-notes")
    if same_shared:
        await expect(peer_notes.get_by_role("listitem")).to_have_count(2)
        await expect(peer_notes.get_by_text("remoteの実効値: 2（環境変数）", exact=True)).to_be_visible()
        await expect(peer_notes.get_by_text("overriddenの実効値: 4（一時指定）", exact=True)).to_be_visible()
        await expect(editor.locator(".settings-row-note")).to_be_empty()
    else:
        await expect(peer_notes).to_be_hidden()
    await expect(editor).not_to_contain_text("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY")
    assert posts == []
    await common.fill("3")
    await editor.get_by_role("button", name="保存", exact=True).click()
    await expect(editor.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(common).to_have_value("3")
    assert posts == [("", {"action": "set", "key": "agents_concurrency", "value": "3", "expected": "2"})]
    host_row = page.locator('[data-setting="claude_credits_env"]')
    await navigation.get_by_role("button", name="接続・資格情報", exact=True).click()
    await _open_setting(host_row)
    await expect(host_row.get_by_label("browser-test", exact=True)).to_be_visible()
    await expect(host_row.get_by_label("remote")).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_retrying_a_failed_host_keeps_editing_in_another_item(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_settings.save_config({"remote_hosts": '["cold", "offline"]'})
    snapshot = config_screen.settings_snapshot(tmp_path)
    unavailable = {"cold", "offline"}
    release = threading.Event()

    def remote_snapshot(host: str, **_kwargs):
        if host in unavailable:
            raise ValueError("SSH接続に失敗しました")
        assert release.wait()
        return copy.deepcopy(snapshot), None

    monkeypatch.setattr(config_access, "remote_snapshot", remote_snapshot)
    page = screen_harness.page
    await screen_harness.prepare_values()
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
    await press_when_ready(failures.locator('[data-failed-host="cold"]').get_by_role("button", name="再取得"))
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


@routed_responses
@pytest.mark.cpu_limit(
    2.0, reason="入力中に取得を失敗させてから回復させ、実ブラウザーで同じ欄とフォーカスが残ることを確かめる。"
)
@pytest.mark.parametrize("form", ["temporary", "repository", "not-shared"])
@pytest.mark.asyncio(loop_scope="session")
async def test_failed_refresh_keeps_the_field_being_edited(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, form: str
) -> None:
    repo = "github.com/example/project"
    config_usage.update_temporary("codex_payg_weekly_budget_usd", "5", "2099-01-02T03:04:05+00:00")
    snapshot = config_screen.settings_snapshot(tmp_path)
    snapshot["settings"]["agents_concurrency"].update(shared=True, saved="2", effective="2", source="共有")
    snapshot["shared_identity"] = "same"
    snapshot["repositories"] = {repo: {"edit": "allow", "path": "/srv/project"}}
    peer = copy.deepcopy(snapshot)
    peer["shared_identity"] = "other"
    broken = ""

    async def settings(route: playwright.async_api.Route) -> None:
        if broken == "all" or broken == "remote" and "host=remote" in route.request.url:
            await route.abort()
            return
        data = {**peer, "settings_state": "ready"} if "host=remote" in route.request.url else snapshot
        await route.fulfill(json={**data, "hosts": ["remote"]})

    group, selector, label = {
        "temporary": ("temporary", '[data-temporary-host="remote"]', "codex_payg_weekly_budget_usd"),
        "repository": ("repos", f'[data-repository="{repo}"]', "remote path"),
        "not-shared": ("other", '[data-setting="agents_concurrency"]', "remote（共有外）"),
    }[form]
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.route("**/api/settings**", settings)
    await page.goto(f"{screen_harness.base_url}/settings?group={group}")
    item = page.locator(selector)
    await _open_setting(item)
    field = item.get_by_label(label, exact=True)
    await field.fill("1")
    await field.evaluate("field => { window.editedField = field; }")
    failed_host = page.locator(f'#settings-group-{group} [data-failed-host="remote"]')
    failed_screen = page.get_by_text("設定を取得できません", exact=False).filter(visible=True)
    value = "1"
    for broken in ("remote", "", "all", ""):
        await page.evaluate(_READ_AGAIN)
        await expect(failed_host).to_have_count(int(broken == "remote"))
        await expect(failed_screen).to_have_count(int(bool(broken)))
        await expect(item).to_have_attribute("open", "")
        await expect(field).to_be_focused()
        assert await field.evaluate("field => field === window.editedField")
        await page.keyboard.type("0")
        value += "0"
        await expect(field).to_have_value(value)


@routed_responses
@pytest.mark.parametrize("way", ["key", "picker"])
@pytest.mark.asyncio(loop_scope="session")
async def test_entering_a_deadline_scrolls_back_to_the_field_pushed_out_by_failures(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, way: str
) -> None:
    snapshot = config_screen.settings_snapshot(tmp_path)
    broken = False

    async def settings(route: playwright.async_api.Route) -> None:
        if broken and "host=remote" in route.request.url:
            await route.abort()
        else:
            await route.fulfill(json={**snapshot, "settings_state": "ready", "hosts": ["remote"]})

    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.route("**/api/settings**", settings)
    async with _at_viewport(page, 320, 400):
        await page.goto(screen_harness.base_url + "/settings?group=temporary")
        item = page.locator('[data-temporary-host=""]')
        await _open_setting(item)
        until = item.get_by_label("until", exact=True)
        await until.focus()
        await until.evaluate("field => field.scrollIntoView({block: 'end'})")
        broken = True
        await page.evaluate(_READ_AGAIN)
        await expect(page.locator('#settings-group-temporary [data-failed-host="remote"]')).to_be_attached()
        await expect(until).not_to_be_in_viewport(ratio=1)
        if way == "key":
            await page.keyboard.type("2")
        else:
            await until.evaluate(
                """field => {
                    field.value = "2099-03-04T05:06:07";
                    field.dispatchEvent(new Event("input", {bubbles: true}));
                }"""
            )
        await expect(until).to_be_in_viewport(ratio=1)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_refresh_keeps_the_retry_button_focused_beside_provider_warnings(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path
) -> None:
    snapshot = config_screen.settings_snapshot(tmp_path)
    snapshot["provider_warnings"] = [{"message": "合成の警告1"}]

    async def settings(route: playwright.async_api.Route) -> None:
        if "host=remote" in route.request.url:
            await route.fulfill(status=400, json={"error": "合成の失敗"})
        else:
            await route.fulfill(json={**snapshot, "hosts": ["remote"]})

    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.route("**/api/settings**", settings)
    await page.goto(screen_harness.base_url + "/settings?group=connections")
    group = page.locator("#settings-group-connections")
    retry = group.get_by_role("button", name="remoteの設定を再取得")
    await retry.focus()
    snapshot["provider_warnings"] = [{"message": "合成の警告2"}]
    await page.evaluate(_READ_AGAIN)
    await expect(group.locator("[data-host-failures] + [data-provider-warning]")).to_contain_text("合成の警告2")
    await expect(retry).to_be_focused()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_focus_moves_to_the_common_row_when_a_peer_row_is_merged(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path
) -> None:
    snapshot = config_screen.settings_snapshot(tmp_path)
    snapshot["settings"]["agents_concurrency"].update(shared=True, saved="2", effective="2", source="共有")
    snapshot["shared_identity"] = "same"
    peer = copy.deepcopy(snapshot)
    peer["shared_identity"] = "other"

    async def settings(route: playwright.async_api.Route) -> None:
        data = {**peer, "settings_state": "ready"} if "host=remote" in route.request.url else snapshot
        await route.fulfill(json={**data, "hosts": ["remote"]})

    page = screen_harness.page
    await page.clock.install()
    await page.route("**/api/settings**", settings)
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_role("button", name="環境", exact=True).click()
    editor = page.locator('[data-setting="agents_concurrency"]')
    await _open_setting(editor)
    expect = playwright.async_api.expect
    other = editor.get_by_label("remote（共有外）")
    await other.focus()
    peer["shared_identity"] = "same"
    await page.clock.fast_forward(30_000)
    await expect(other).to_have_count(0)
    await expect(editor.get_by_label("共通")).to_be_focused()


@pytest.mark.asyncio(loop_scope="session")
async def test_merged_host_caption_wraps_between_host_names(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width in [1280, 320]:
        async with _at_viewport(page, width, 800):
            await page.goto(screen_harness.base_url + "/settings")
            await page.locator("#settings-content details.settings-row").first.wait_for(state="visible")
            names = ["browser-test", "helios-workstation", "euryale"]
            clipped = await page.evaluate(
                """async names => {
                  const base = document.querySelector('script[type="module"]').src.replace(/[^/]+$/, '');
                  const {setHostCaption} = await import(base + 'settings_parts.js');
                  const rows = document.createElement('div');
                  rows.className = 'ui-fields';
                  rows.innerHTML = '<div class="ui-field"><label></label>'
                    + '<div class="settings-host-value"><input></div></div>';
                  document.querySelector('#settings-content > section').append(rows);
                  const label = rows.querySelector('label');
                  setHostCaption(label, names);
                  const parts = [...label.querySelectorAll('.settings-host-name')];
                  const clipped = parts.filter(part => part.scrollWidth > part.clientWidth).length;
                  const result = [label.title, parts.map(part => part.textContent), clipped];
                  rows.remove();
                  return result;
                }""",
                names,
            )
            assert clipped == ["・".join(names), names, 0]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("failed", [(), (1,), (1, 2)])
async def test_consecutive_temporary_removals_show_each_result(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, failed: tuple[int, ...]
) -> None:
    values = {"claude_code_mode": config_settings.MUTABLE_KEY_DEFAULTS["claude_code_mode"], "codex_payg_weekly_budget_usd": "5"}
    for key, value in values.items():
        config_usage.update_temporary(key, value, None)
    page = screen_harness.page
    expect = playwright.async_api.expect
    release = asyncio.Event()
    sent: list[str] = []

    async def save(route: playwright.async_api.Route) -> None:
        if route.request.method != "POST":
            await route.continue_()
            return
        payload = route.request.post_data_json
        assert isinstance(payload, dict)
        sent.append(payload["key"])
        number = len(sent)
        await release.wait()
        if number in failed:
            await route.fulfill(status=400, json={"error": f"合成の失敗{number}。"})
        else:
            await route.continue_()

    await page.route("**/api/settings", save)
    await page.clock.install()
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    for key in values:
        remove = item.get_by_role("button", name=f"{key}を解除", exact=True)
        await remove.press("Enter")
        await expect(remove).to_have_attribute("aria-busy", "true")
        await remove.press("Enter")
    release.set()
    left = len(failed)
    await expect(item.locator("summary")).to_contain_text(f"{left}件" if left else "なし")
    for number, key in enumerate(values, 1):
        if number not in failed:
            await expect(item.locator(f'[data-temporary-key="{key}"]')).to_have_count(0)
            continue
        alert = item.locator(f'[data-temporary-key="{key}"]').get_by_role("alert")
        await expect(alert).to_have_text(f"解除できませんでした: 合成の失敗{number}。")
    if 2 not in failed:
        done = item.get_by_text("codex_payg_weekly_budget_usdを解除しました。", exact=True)
        await expect(done).to_be_visible()
        await expect(done).to_have_attribute("role", "status")
    assert sent == list(values)
    assert len(config_screen.settings_snapshot(tmp_path)["temporary"]["values"]) == left
    if len(failed) == 2:
        await page.unroute("**/api/settings", save)
        await page.route(
            "**/api/settings", lambda route: route.abort() if route.request.method == "POST" else route.continue_()
        )
        row = item.locator('[data-temporary-key="claude_code_mode"]')
        await row.get_by_role("button", name="claude_code_modeを解除", exact=True).click()
        await expect(row).to_contain_text("自動で送り直しています")
        await wait_out_resends(page, row, "もう一度解除してください。")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_value_and_deadline_added_together_are_saved_in_one_request(screen_harness: _ScreenHarness) -> None:
    key = "codex_payg_weekly_budget_usd"
    page = screen_harness.page
    expect = playwright.async_api.expect
    sent: list[typing.Any] = []

    def record(request: playwright.async_api.Request) -> None:
        if request.method == "POST" and request.url.endswith("/api/settings"):
            sent.append(request.post_data_json)

    page.on("request", record)
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    until, save = item.get_by_label("until", exact=True), item.get_by_role("button", name="一時指定を保存")
    await until.fill("2099-01-02T03:04")
    await save.click()
    await expect(item.get_by_role("alert")).to_contain_text("「追加」で項目を選んでください")
    assert not sent
    await add_temporary(item, key)
    await item.get_by_label(key, exact=True).fill("7")
    await save.click()
    await expect(item.get_by_text("保存しました。", exact=True)).to_be_visible()
    await expect(item.get_by_role("alert")).to_have_count(0)
    await expect(item.locator(".settings-draft-state")).to_be_hidden()
    assert [(payload["action"], payload["key"], payload["value"]) for payload in sent] == [("temporary", key, "7")]
    assert config_usage.read_settings()["until"]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_typed_temporary_value_survives_changes_made_elsewhere(screen_harness: _ScreenHarness) -> None:
    key = "codex_payg_weekly_budget_usd"
    config_usage.update_temporary(key, "5", "2099-01-02T03:04:05+00:00")
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    value, until = item.get_by_label(key, exact=True), item.get_by_label("until", exact=True)
    await value.fill("7")
    before = await until.input_value()
    config_usage.update_temporary(key, "5", "2099-02-03T04:05:06+00:00")
    await page.evaluate(_READ_AGAIN)
    await expect(until).not_to_have_value(before)
    await expect(value).to_have_value("7")
    await expect(value).to_be_focused()
    config_usage.update_temporary(None, None, None)
    await page.evaluate(_READ_AGAIN)
    await expect(item.locator("summary")).to_contain_text("なし")
    await expect(value).to_have_value("7")
    await expect(value).to_be_focused()
    await value.press("Enter")
    await expect(item.locator("summary")).to_contain_text("1件")
    assert config_usage.temporary_settings() == {key: "7"}


@routed_responses
@pytest.mark.parametrize("change", ["value", "removed"])
@pytest.mark.asyncio(loop_scope="session")
async def test_saving_only_the_deadline_never_restores_a_value_changed_elsewhere(
    screen_harness: _ScreenHarness, change: str
) -> None:
    key = "codex_payg_weekly_budget_usd"
    config_usage.update_temporary(key, "5", None)
    page = screen_harness.page
    expect = playwright.async_api.expect
    refused, reads = asyncio.Event(), asyncio.Event()
    reads.set()

    async def settings(route: playwright.async_api.Route) -> None:
        if route.request.method == "GET":
            response = await route.fetch()
            await reads.wait()
            await route.fulfill(response=response)
            return
        response = await route.fetch()
        refused.set()
        await route.fulfill(response=response)

    await page.route("**/api/settings", settings)
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    value, until = item.get_by_label(key, exact=True), item.get_by_label("until", exact=True)
    await expect(value).to_have_value("5")
    await until.fill("2099-01-02T03:04:05")
    reads.clear()
    config_usage.update_temporary(key, "0" if change == "value" else None, None)
    try:
        await item.get_by_role("button", name="一時指定を保存").click()
        await refused.wait()
        assert config_usage.temporary_settings() == ({key: "0"} if change == "value" else {})
    finally:
        reads.set()
    await expect(item.get_by_role("alert")).to_contain_text("変更されました" if change == "value" else "解除されました")
    await expect(until).to_have_value("2099-01-02T03:04:05")
    if change == "removed":
        await expect(value).to_have_count(0)
        return
    await expect(value).to_have_value("0")
    await item.get_by_role("button", name="一時指定を保存").click()
    await expect(item.get_by_text("保存しました。", exact=True)).to_be_visible()
    assert config_usage.temporary_settings() == {key: "0"}
    assert config_usage.read_settings()["until"]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_deadline_changed_while_saving_keeps_its_own_result(screen_harness: _ScreenHarness) -> None:
    key = "codex_payg_weekly_budget_usd"
    config_usage.update_temporary(key, "5", None)
    page = screen_harness.page
    expect = playwright.async_api.expect
    started, allowed = (asyncio.Event(), asyncio.Event()), (asyncio.Event(), asyncio.Event())
    sent = 0

    async def save(route: playwright.async_api.Route) -> None:
        nonlocal sent
        if route.request.method != "POST":
            await route.continue_()
            return
        number, sent = sent, sent + 1
        started[number].set()
        await allowed[number].wait()
        if number:
            await route.fulfill(status=400, json={"error": "合成の拒否。"})
        else:
            await route.continue_()

    await page.route("**/api/settings", save)
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    value, until = item.get_by_label(key, exact=True), item.get_by_label("until", exact=True)
    submit = item.get_by_role("button", name="一時指定を保存")
    done = item.get_by_text("保存しました。", exact=True)
    try:
        await value.fill("7")
        await until.fill("2099-01-02T03:04:05")
        await submit.click()
        await started[0].wait()
        await until.fill("2099-02-03T04:05:06")
        await submit.click()
        allowed[0].set()
        await started[1].wait()
        await expect(done).to_have_count(0)
        await expect(item.get_by_text("保存中", exact=True)).to_be_visible()
    finally:
        for event in allowed:
            event.set()
    await expect(item.get_by_role("alert")).to_contain_text("合成の拒否")
    await expect(done).to_have_count(0)
    await expect(until).to_have_value("2099-02-03T04:05:06")
    assert config_usage.temporary_settings() == {key: "7"}


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_cancelling_an_addition_whose_save_is_refused_removes_the_row(screen_harness: _ScreenHarness) -> None:
    key = "codex_payg_weekly_budget_usd"
    page = screen_harness.page
    expect = playwright.async_api.expect
    started, allowed = asyncio.Event(), asyncio.Event()

    async def save(route: playwright.async_api.Route) -> None:
        if route.request.method == "POST" and not started.is_set():
            started.set()
            await allowed.wait()
            await route.fulfill(status=400, json={"error": "合成の拒否。"})
        else:
            await route.continue_()

    await page.route("**/api/settings", save)
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    await add_temporary(item, key)
    await item.get_by_label(key, exact=True).fill("7")
    await item.get_by_role("button", name="一時指定を保存").click()
    try:
        await started.wait()
        await item.get_by_role("button", name=f"{key}の取消").click()
    finally:
        allowed.set()
    await expect(item.get_by_text(f"{key}を解除しました。", exact=True)).to_be_visible()
    await expect(item.locator(f'[data-temporary-key="{key}"]')).to_have_count(0)
    await expect(item.locator(".settings-draft-state")).to_be_hidden()
    assert not config_usage.temporary_settings()


@routed_responses
@pytest.mark.parametrize("order", ["refused", "saved", "cancelled"])
@pytest.mark.asyncio(loop_scope="session")
async def test_saving_while_a_removal_is_answered_keeps_the_row_and_its_result(
    screen_harness: _ScreenHarness, order: str
) -> None:
    key = "codex_payg_weekly_budget_usd"
    config_usage.update_temporary(key, "5", None)
    page = screen_harness.page
    expect = playwright.async_api.expect
    started, allowed = (asyncio.Event(), asyncio.Event()), (asyncio.Event(), asyncio.Event())
    sent = 0

    async def save(route: playwright.async_api.Route) -> None:
        nonlocal sent
        if route.request.method != "POST" or sent == len(started):
            await route.continue_()
            return
        number, sent = sent, sent + 1
        started[number].set()
        await allowed[number].wait()
        if number and order != "saved":
            await route.fulfill(status=400, json={"error": "合成の拒否。"})
        else:
            await route.continue_()

    await page.route("**/api/settings", save)
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    value, row = item.get_by_label(key, exact=True), item.locator(f'[data-temporary-key="{key}"]')
    cancel = row.get_by_role("button", name=f"{key}の取消")
    saving = item.get_by_text("保存中", exact=True)
    try:
        await item.get_by_role("button", name=f"{key}を解除").click()
        await started[0].wait()
        await value.fill("9")
        await value.press("Enter")
        allowed[0].set()
        await started[1].wait()
        await expect(item.get_by_text(f"{key}を解除しました。", exact=True)).to_be_visible()
        await expect(value).to_have_value("9")
        await expect(saving).to_be_visible()
        if order == "cancelled":
            await cancel.click()
    finally:
        for event in allowed:
            event.set()
    if order == "saved":
        await expect(item.get_by_text("保存しました。", exact=True)).to_be_visible()
        await expect(row.get_by_role("button", name=f"{key}を解除")).to_be_visible()
    elif order == "refused":
        await expect(row.get_by_role("alert")).to_contain_text("合成の拒否")
        await expect(cancel).to_be_visible()
    else:
        await expect(row).to_have_count(0)
        await expect(item.locator(".settings-draft-state")).to_be_hidden()
    await expect(saving).to_have_count(0)
    if order != "cancelled":
        await expect(row).to_have_count(1)
        await expect(value).to_have_value("9")
    assert config_usage.temporary_settings() == ({key: "9"} if order == "saved" else {})


@routed_responses
@pytest.mark.parametrize("wide_font", [False, True])
@pytest.mark.parametrize("width", [1280, 320])
@pytest.mark.asyncio(loop_scope="session")
async def test_each_temporary_failure_stays_nearer_to_its_own_row(
    screen_harness: _ScreenHarness, width: int, wide_font: bool
) -> None:
    saved, removed = "claude_payg_weekly_budget_usd", "codex_payg_weekly_budget_usd"
    for key in (saved, removed):
        config_usage.update_temporary(key, "5", None)
    page = screen_harness.page
    expect = playwright.async_api.expect

    async def refuse(route: playwright.async_api.Route) -> None:
        if route.request.method == "POST":
            await route.fulfill(status=400, json={"error": "合成の拒否。"})
        else:
            await route.continue_()

    await page.route("**/api/settings", refuse)
    async with _at_viewport(page, width, 800):
        await page.goto(screen_harness.base_url + "/settings?group=temporary")
        if wide_font:
            # 項目名が折り返すと、欄と結果の文が離れる。 pyfltr: allow-comment(判断の理由)
            await page.add_style_tag(content=':root { --font-family-base: "Liberation Mono", "DejaVu Sans Mono", monospace; }')
        item = page.locator('[data-temporary-host=""]')
        await _open_setting(item)
        alerts = item.get_by_role("alert")
        save = item.get_by_role("button", name="一時指定を保存")

        async def check(count: int) -> None:
            await expect(alerts).to_have_count(count)
            assert await page.evaluate(serve_layout_guard.GROUP_GAPS_SCRIPT) == []
            measured = await measure(page.locator("#settings-group-temporary"), serve_layout_guard.FIELD_GRID_SCRIPT)
            assert measured["inside"] == [4] and not measured["awayFromControl"], measured

        await item.get_by_role("button", name=f"{removed}を解除").click()
        await check(1)
        await item.get_by_label("until", exact=True).fill("2099-01-02T03:04:05")
        await save.click()
        await check(2)
        await item.get_by_label(saved, exact=True).fill("7")
        await save.click()
        await check(3)
        await item.get_by_role("button", name="一時指定を全解除").click()
        await page.get_by_role("button", name="全解除する").click()
        await check(4)


@pytest.mark.parametrize("group", ["temporary", "models"])
@pytest.mark.asyncio(loop_scope="session")
async def test_line_breaks_in_model_candidates_are_not_sent(screen_harness: _ScreenHarness, group: str) -> None:
    key, first, second = "write_models", "claude:opus/high", "codex:sol/medium"
    page = screen_harness.page
    expect = playwright.async_api.expect
    if group == "temporary":
        config_usage.update_temporary(key, first, None)
    await page.goto(f"{screen_harness.base_url}/settings?group={group}")
    item = page.locator('[data-temporary-host=""]' if group == "temporary" else f'[data-setting="{key}"]')
    await _open_setting(item)
    field = item.locator("textarea")
    await field.fill("")
    await field.press_sequentially(f"{first},")
    await field.press("Enter")
    await field.press_sequentially(second)
    await field.press("Enter")
    await item.get_by_role("button", name="一時指定を保存" if group == "temporary" else "保存", exact=True).click()
    await expect(item.get_by_text("保存しました。", exact=True)).to_be_visible()
    await expect(item.get_by_role("alert")).to_have_count(0)
    await expect(field).to_have_value(f"{first},{second}")
    saved = config_usage.temporary_settings().get(key) if group == "temporary" else config_screen.saved_setting_value(key)
    assert saved == f"{first},{second}"


@pytest.mark.asyncio(loop_scope="session")
async def test_choosing_an_item_with_arrow_keys_adds_only_the_chosen_one(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    picker, rows = item.get_by_label("追加", exact=True), item.locator("[data-temporary-key]")
    await picker.focus()
    for _ in range(2):
        await page.keyboard.press("ArrowDown")
    await expect(rows).to_have_count(0)
    await expect(picker).to_be_focused()
    chosen = await picker.input_value()
    assert chosen
    await page.keyboard.press("Tab")
    await page.keyboard.press("Enter")
    await expect(rows).to_have_count(1)
    await expect(item.get_by_label(chosen, exact=True)).to_be_focused()


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="長い値の行を3つの大きさの実ブラウザーで描き、解除の結果の位置を確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_long_model_candidates_and_a_failure_stay_readable(screen_harness: _ScreenHarness) -> None:
    key, long = "review_models", "claude:opus[1m]/high,codex:sol/medium,claude:sonnet/medium"
    settings_path = usage_settings.settings_path()
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    values = {key: long, "codex_payg_weekly_budget_usd": "5", "claude_payg_weekly_budget_usd": "7", "claude_code_mode": "true"}
    settings_path.write_text(json.dumps({"values": values}), encoding="utf-8")
    page = screen_harness.page
    expect = playwright.async_api.expect

    async def save(route: playwright.async_api.Route) -> None:
        payload = route.request.post_data_json if route.request.method == "POST" else {}
        if payload and payload["key"] == "codex_payg_weekly_budget_usd":
            await route.fulfill(status=400, json={"error": "合成の失敗。"})
        else:
            await route.continue_()

    await page.route("**/api/settings", save)
    item = page.locator('[data-temporary-host=""]')
    for width, height in ((1280, 800), (390, 844), (320, 640)):
        async with _at_viewport(page, width, height):
            await page.goto(screen_harness.base_url + "/settings?group=temporary")
            await _open_setting(item)
            field = item.get_by_label(key, exact=True)
            await expect(field).to_have_value(long)
            assert await measure(
                field, "node => node.scrollWidth <= node.clientWidth && node.scrollHeight <= node.clientHeight"
            )
    async with _at_viewport(page, 320, 640):
        await item.get_by_role("button", name="codex_payg_weekly_budget_usdを解除").press("Enter")
        await item.get_by_role("button", name="claude_payg_weekly_budget_usdを解除").press("Enter")
        await expect(item.get_by_text("claude_payg_weekly_budget_usdを解除しました。")).to_be_in_viewport(ratio=1)
        await expect(item.get_by_role("alert")).to_be_in_viewport(ratio=1)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_saving_again_clears_the_previous_failure(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    again = asyncio.Event()
    sent = 0

    async def save(route: playwright.async_api.Route) -> None:
        nonlocal sent
        if route.request.method != "POST":
            await route.continue_()
            return
        sent += 1
        if sent > 1:
            await again.wait()
            await route.continue_()
        else:
            await route.fulfill(status=400, json={"error": "合成の拒否。"})

    await page.route("**/api/settings", save)
    await page.goto(screen_harness.base_url + "/settings?group=serve")
    row = page.locator('[data-setting="serve_port"]')
    await _open_setting(row)
    await row.locator("input").first.fill("54003")
    submit = row.get_by_role("button", name="保存", exact=True)
    await submit.click()
    await expect(row.get_by_role("alert")).to_have_text("合成の拒否。")
    try:
        await submit.click()
        await expect(row.get_by_text("保存中", exact=True)).to_be_visible()
        await expect(row.get_by_role("alert")).to_have_count(0)
    finally:
        again.set()
    await expect(row.get_by_text("保存しました。", exact=True)).to_be_visible()
