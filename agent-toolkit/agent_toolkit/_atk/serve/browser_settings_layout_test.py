import asyncio
import pathlib
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen, config_settings, config_usage, usage_refresh
from agent_toolkit._atk.serve.browser_settings_test import _open_setting, _remotes
from agent_toolkit._common import usage_settings
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import (
    assert_aligned,
    assert_unmoved,
    element_boxes,
    measure,
    measure_all,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_layout_guard import GROUP_GAPS_SCRIPT

pytestmark = [pytest.mark.browser]

_REPO = "github.com/example/layout"
_GROUPS = {
    "connections": "接続・資格情報",
    "usage": "利用枠",
    "automation": "週次・自動実行",
    "repos": "リポジトリ",
    "temporary": "一時指定",
}
_CONTROLS = ":is(.settings-host-value, .settings-field) > :is(input, select, textarea)"
_LABELS = ":is(.settings-host-row, .settings-field) > label"
_LABEL_LINES_SCRIPT = """labels => labels.filter(label => label.getClientRects().length).map(label => {
  const walker = document.createTreeWalker(label, NodeFilter.SHOW_TEXT);
  const rects = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const range = document.createRange();
    range.selectNodeContents(node);
    rects.push(...range.getClientRects());
  }
  const tops = new Set(rects.filter(rect => rect.width > 0).map(rect => Math.round(rect.top)));
  return {text: label.textContent, lines: tops.size, clipped: label.scrollWidth > label.clientWidth + 1};
})"""
_WATCHED = ":is(summary, input, select, textarea)"
_LOADING_WATCHED = ":is(summary, legend, label, button, .settings-host-value)"


@pytest.fixture(autouse=True)
def isolate_observation_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: usage_refresh.RefreshResult([]))


async def _show_group(page: playwright.async_api.Page, group: str) -> playwright.async_api.Locator:
    categories = page.get_by_role("navigation", name="設定の分類")
    picker = categories.get_by_label("分類", exact=True)
    await playwright.async_api.expect(categories).to_be_visible()
    if await picker.is_visible():
        await picker.select_option(group)
    else:
        await categories.get_by_role("button", name=_GROUPS[group], exact=True).click()
    section = page.locator(f"#settings-group-{group}")
    await playwright.async_api.expect(section).to_be_visible()
    await playwright.async_api.expect(section.get_by_role("heading", name=_GROUPS[group], exact=True)).to_be_visible()
    return section


async def _prepare(screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int) -> None:
    _remotes(tmp_path, monkeypatch, ("alpha", "beta"))
    config_screen.update_settings({"action": "repo", "operation": "add", "repo": _REPO, "edit": "awi"})
    await screen_harness.page.set_viewport_size({"width": width, "height": 900})
    await screen_harness.prepare_values()
    await screen_harness.page.goto(screen_harness.base_url + "/settings")


@pytest.mark.cpu_limit(2.0, reason="設定画面の5分類を開き、同じ分類の入力欄の左端と幅を実ブラウザーで比べる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_inputs_in_each_settings_group_share_left_edge_and_width(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for width in (1280, 390):
        async with _at_viewport(screen_harness.page, width, 900):
            await _prepare(screen_harness, tmp_path, monkeypatch, width)
            page = screen_harness.page
            for group in _GROUPS:
                section = await _show_group(page, group)
                await section.evaluate("section => section.querySelectorAll('details').forEach(row => { row.open = true; })")
                if group in ("connections", "usage"):
                    await playwright.async_api.expect(
                        section.locator('[data-host="beta"] .settings-host-value > input').first
                    ).to_be_visible()
                controls = section.locator(_CONTROLS)
                if width > 768 and group == "repos":
                    controls = section.locator(".settings-repository-shared").locator(_CONTROLS)
                await playwright.async_api.expect(controls.first).to_be_visible()
                assert_aligned(await element_boxes(controls), context=f"{group}（幅{width}）")
                labels = await measure_all(section.locator(_LABELS), _LABEL_LINES_SCRIPT)
                assert labels, f"{group}（幅{width}）: ラベルがありません"
                broken = [label for label in labels if label["lines"] != 1 or label["clipped"]]
                assert not broken, f"{group}（幅{width}）: ラベルが折り返すか省略された: {broken}"
                assert not await page.evaluate(GROUP_GAPS_SCRIPT), f"{group}（幅{width}）"
                if group == "repos":
                    added = await element_boxes(section.locator(".settings-add-repository").locator(_CONTROLS))
                    assert len({round(box["left"] + box["width"]) for box in added.values()}) == 1, f"幅{width}: {added}"


async def _relative_boxes(
    section: playwright.async_api.Locator, locator: playwright.async_api.Locator
) -> dict[str, dict[str, typing.Any]]:
    origin = next(iter((await element_boxes(section)).values()))
    return {
        f"{index}:{key.split('#', 1)[0]}": box | {"left": box["left"] - origin["left"], "top": box["top"] - origin["top"]}
        for index, (key, box) in enumerate((await element_boxes(locator)).items())
    }


async def _fill(control: playwright.async_api.Locator, value: str) -> None:
    if await control.evaluate("node => node.tagName") == "SELECT":
        await control.select_option(value)
    else:
        await control.fill(value)


@routed_responses
@pytest.mark.cpu_limit(1.5, reason="別ホストの設定の取得を止め、取得中と取得後の行の位置と高さを実ブラウザーで比べる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_loading_remote_host_keeps_rows_in_place(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    held = asyncio.Event()
    release = asyncio.Event()

    async def hold_alpha(route: playwright.async_api.Route) -> None:
        if route.request.method != "GET" or "host=alpha" not in route.request.url:
            await route.fallback()
            return
        held.set()
        await release.wait()
        await route.continue_()

    await page.route("**/api/settings?*", hold_alpha)
    for width in (1280, 390):
        async with _at_viewport(page, width, 900):
            held.clear()
            release.clear()
            await _prepare(screen_harness, tmp_path, monkeypatch, width)
            await held.wait()
            rows = [
                ("repos", f'[data-repository="{_REPO}"]'),
                ("usage", '[data-setting="claude_payg_account"]'),
                ("automation", '[data-setting="session_review_auto_start"]'),
            ]
            before = {}
            for group, row in rows:
                section = await _show_group(page, group)
                item = section.locator(row)
                await _open_setting(item)
                await playwright.async_api.expect(item.locator(".inline-loading").first).to_be_visible()
                before[row] = await _relative_boxes(item, item.locator(_LOADING_WATCHED))
            release.set()
            for group, row in rows:
                section = await _show_group(page, group)
                await playwright.async_api.expect(section.locator(f"{row} .inline-loading")).to_have_count(0)
                item = section.locator(row)
                after = await _relative_boxes(item, item.locator(_LOADING_WATCHED))
                assert_unmoved(before[row], after, context=f"{row}の別ホストの取得の前後（幅{width}）")


@pytest.mark.parametrize("width", (1280, 390))
@pytest.mark.parametrize(
    ("group", "row", "label", "value"),
    [
        ("usage", '[data-setting="claude_payg_account"]', "browser-test", "layout-account"),
        ("automation", '[data-setting="session_review_auto_start"]', "browser-test", "false"),
        ("repos", f'[data-repository="{_REPO}"]', "short_name", "layout-name"),
        ("temporary", '[data-temporary-host=""]', "value", "5"),
    ],
)
@pytest.mark.cpu_limit(2.0, reason="設定画面の入力と保存の前後で、操作していない行と保存ボタンの位置を実ブラウザーで比べる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_typing_and_saving_do_not_move_other_settings(
    screen_harness: _ScreenHarness,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    width: int,
    group: str,
    row: str,
    label: str,
    value: str,
) -> None:
    await _prepare(screen_harness, tmp_path, monkeypatch, width)
    page = screen_harness.page
    expect = playwright.async_api.expect
    section = await _show_group(page, group)
    item = section.locator(row)
    await _open_setting(item)
    following = item.locator("xpath=following-sibling::details[1]")
    if await following.count():
        await _open_setting(following)
    control = item.get_by_label(label, exact=True)
    await expect(control).to_be_visible()
    save = item.locator(".settings-form-actions button[type=submit]")
    watched = section.locator(_WATCHED)
    if group != "temporary":
        await expect(save).to_be_disabled()
    before = await _relative_boxes(section, watched)
    save_before = await _relative_boxes(section, save)
    await _fill(control, value)
    await expect(save).to_be_enabled()
    assert_unmoved(before, await _relative_boxes(section, watched), context=f"{group}の入力（幅{width}）")
    await save.click()
    await expect(item.locator(".settings-item-result")).to_have_text("保存しました。")
    item = section.locator(row)
    save = item.locator(".settings-form-actions button[type=submit]")
    if group != "temporary":
        await expect(save).to_be_disabled()
    assert_unmoved(before, await _relative_boxes(section, watched), context=f"{group}の保存（幅{width}）")
    save_after = await _relative_boxes(section, save)
    (before_box,), (after_box,) = save_before.values(), save_after.values()
    assert_unmoved({"保存ボタン": before_box}, {"保存ボタン": after_box}, context=f"{group}の保存ボタン（幅{width}）")


@pytest.mark.asyncio(loop_scope="session")
async def test_save_is_enabled_only_while_the_input_differs_from_the_saved_value(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _prepare(screen_harness, tmp_path, monkeypatch, 1280)
    section = await _show_group(screen_harness.page, "usage")
    item = section.locator('[data-setting="claude_payg_account"]')
    await _open_setting(item)
    control = item.get_by_label("browser-test", exact=True)
    save = item.get_by_role("button", name="保存", exact=True)
    expect = playwright.async_api.expect
    original = await control.input_value()
    await expect(save).to_be_disabled()
    await control.fill("layout-account")
    await expect(save).to_be_enabled()
    await control.fill(original)
    await expect(save).to_be_disabled()


@pytest.mark.cpu_limit(
    2.0, reason="一時指定の保存と全解除の前後で、全解除の出入りと入力欄・保存ボタンの位置を実ブラウザーで比べる。"
)
@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_clear_all_temporary_appears_only_while_overrides_exist(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for width in (1280, 390):
        async with _at_viewport(screen_harness.page, width, 900):
            await _prepare(screen_harness, tmp_path, monkeypatch, width)
            expect = playwright.async_api.expect
            section = await _show_group(screen_harness.page, "temporary")
            row = '[data-temporary-host=""]'
            await _open_setting(section.locator(row))
            clear = section.locator(row).get_by_text("一時指定を全解除", exact=True)
            await expect(clear).to_be_hidden()
            await expect(section.locator(row).get_by_role("button", name="一時指定を全解除")).to_have_count(0)
            value, remove, until = [
                await measure(part, "part => { const box = part.getBoundingClientRect(); return [box.top, box.bottom]; }")
                for part in (
                    section.locator(row).get_by_label("value", exact=True),
                    section.locator(row).get_by_text("選択した1件を解除", exact=True),
                    section.locator(row).get_by_label("until", exact=True),
                )
            ]
            assert remove[0] - value[1] < until[0] - remove[1]
            watched = section.locator(row).locator(_WATCHED)
            save = section.locator(f"{row} .settings-form-actions button[type=submit]")
            before = await _relative_boxes(section, watched)
            save_before = await _relative_boxes(section, save)
            await _fill(section.locator(row).get_by_label("value", exact=True), "5")
            result = section.locator(f"{row} .settings-item-result")
            await save.click()
            await expect(clear).to_be_visible()
            await expect(result).to_have_text("保存しました。")
            assert_unmoved(before, await _relative_boxes(section, watched), context=f"一時指定の保存（幅{width}）")
            assert_unmoved(save_before, await _relative_boxes(section, save), context=f"一時指定の保存ボタン（幅{width}）")
            answer_allowed = asyncio.Event()

            async def hold(route: playwright.async_api.Route, *, allowed: asyncio.Event = answer_allowed) -> None:
                if route.request.method == "POST":
                    await allowed.wait()
                await route.continue_()

            await section.page.route("**/api/settings", hold)
            await clear.press("Enter")
            await section.page.locator("#confirm-dialog").get_by_role("button", name="全解除する").press("Enter")
            try:
                await expect(result).to_have_text("解除中")
            finally:
                answer_allowed.set()
            await expect(clear).to_be_hidden()
            await expect(result).to_have_text("解除しました。")
            await expect(section.locator(f"{row} > summary")).to_be_focused()
            assert_unmoved(before, await _relative_boxes(section, watched), context=f"一時指定の全解除（幅{width}）")
            assert_unmoved(save_before, await _relative_boxes(section, save), context=f"全解除の後の保存ボタン（幅{width}）")
            await section.page.unroute("**/api/settings", hold)


@pytest.mark.parametrize("width", [390, 320])
@pytest.mark.cpu_limit(2.0, reason="実ブラウザーでEnterによる追加・更新と個別解除の前後の表示と位置を比べる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_temporary_enter_updates_focused_row_without_moving_next_host(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    await _prepare(screen_harness, tmp_path, monkeypatch, width)
    config_usage.update_temporary("codex_payg_weekly_budget_usd", "5", None)
    page = screen_harness.page
    await page.reload()
    section = await _show_group(page, "temporary")
    row = section.locator('[data-temporary-host=""]')
    await _open_setting(row)
    key = row.get_by_label("key", exact=True)
    value = row.get_by_label("value", exact=True)
    remove = row.get_by_role("button", name="選択した1件を解除")
    following = section.locator('[data-temporary-host="alpha"]')
    expect = playwright.async_api.expect
    choice = "claude_payg_weekly_budget_usd"
    await key.select_option(choice)
    await expect(remove).to_be_hidden()
    before = await _relative_boxes(section, following)
    for amount in ("12", "29"):
        await value.fill(amount)
        await value.press("Enter")
        await expect(key.locator("option:checked")).to_have_text(f"{choice}: {amount}")
        count = row.locator("summary .settings-current-values")
        await expect(count).to_be_visible()
        await expect(count).to_have_text("2件")
        await expect(remove).to_be_visible()
        await expect(value).to_be_focused()
        assert_unmoved(before, await _relative_boxes(section, following), context=f"Enterで保存（幅{width}）")
    await row.get_by_label("until", exact=True).fill("2099-01-01T12:00")
    warning = row.get_by_text("このホストの一時指定すべての期限を変更します。")
    await expect(warning).to_be_visible()
    before = await _relative_boxes(section, following)
    await value.press("Enter")
    await expect(warning).to_be_hidden()
    await expect(value).to_be_focused()
    assert_unmoved(before, await _relative_boxes(section, following), context=f"期限を保存（幅{width}）")
    await remove.click()
    await expect(row.locator("summary")).to_contain_text("1件")
    assert_unmoved(before, await _relative_boxes(section, following), context=f"選択した1件を解除（幅{width}）")


@pytest.mark.parametrize(
    ("width", "deadline", "choice"),
    [
        (1280, "2099-01-01T00:00:23+09:00", "claude_code_mode"),
        (390, None, "claude_code_mode"),
        *(
            (390, "2099-01-01T00:00:23+09:00", name)
            for name in config_settings.ACCOUNT_SETTING_ENGINE
            if config_usage.allowed_temporary_key(name) and name != "codex_fast_mode"
        ),
    ],
)
@pytest.mark.cpu_limit(2.0, reason="実ブラウザーで追加、編集、再読込、個別解除、期限の変更と解除を順番に検査する。")
@pytest.mark.asyncio(loop_scope="session")
async def test_temporary_edit_preserves_other_values_and_shared_deadline(
    screen_harness: _ScreenHarness,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    width: int,
    deadline: str | None,
    choice: str,
) -> None:
    await _prepare(screen_harness, tmp_path, monkeypatch, width)
    config_usage.update_temporary("codex_payg_weekly_budget_usd", "5", deadline)
    page = screen_harness.page
    await page.reload()
    section = await _show_group(page, "temporary")
    row = section.locator('[data-temporary-host=""]')
    await _open_setting(row)
    expect = playwright.async_api.expect
    key = row.get_by_label("key", exact=True)
    value = row.get_by_label("value", exact=True)
    until = row.get_by_label("until", exact=True)
    save = row.get_by_role("button", name="一時指定を保存")
    remove = row.get_by_role("button", name="選択した1件を解除")
    warning = row.get_by_text("このホストの一時指定すべての期限を", exact=False)
    await expect(key.locator('option[value="codex_fast_mode"]')).to_have_count(0)
    available = {name for name in config_settings.MUTABLE_KEY_DEFAULTS if config_usage.allowed_temporary_key(name)}
    assert set(await key.locator("option").evaluate_all("items => items.map(item => item.value)")) == available - {
        "codex_fast_mode"
    }
    await key.select_option(choice)
    await expect(remove).to_be_hidden()
    first, second = config_settings.SETTING_CHOICES[choice][:2]
    await value.select_option(first)
    await save.click()
    await expect(row.locator("summary")).to_contain_text("2件")
    assert config_usage.read_settings().get("until") == deadline
    await key.select_option(choice)
    await expect(value).to_have_value(first)
    await value.select_option(second)
    await expect(row.locator(".settings-item-result")).to_be_empty()
    await expect(warning).to_have_count(0)
    await save.click()
    await expect(key.locator(f'option[value="{choice}"]')).to_have_text(f"{choice}: {second}")
    assert config_usage.read_settings().get("until") == deadline
    await page.reload()
    await _show_group(page, "temporary")
    await _open_setting(row)
    await key.select_option(choice)
    await expect(value).to_have_value(second)
    await remove.click()
    await expect(row.locator("summary")).to_contain_text("1件")
    await expect(value).to_have_value("5")
    await expect(until).to_have_value("2099-01-01T00:00:23" if deadline else "")
    await expect(section.locator('[data-temporary-host="alpha"] summary')).to_contain_text("なし")
    assert config_usage.temporary_settings() == {"codex_payg_weekly_budget_usd": "5"}
    assert config_usage.read_settings().get("until") == deadline
    await until.fill("2099-03-01T12:00")
    await expect(warning).to_contain_text("変更")
    await until.focus()
    for _ in range(10):
        await page.keyboard.press("Tab")
        if not await until.evaluate("node => node === document.activeElement"):
            break
    await expect(save).to_be_focused()
    await save.click()
    await expect(warning).to_have_count(0)
    assert config_usage.read_settings()["until"] not in (deadline, None)
    await until.fill("")
    await expect(warning).to_contain_text("解除")
    await save.click()
    await expect(warning).to_have_count(0)
    assert config_usage.read_settings()["until"] is None


@pytest.mark.parametrize("width", (1280, 390))
@pytest.mark.cpu_limit(2.0, reason="取り置きの解除だけの行と、他の一時指定を足した行の期限の表示を実ブラウザーで比べる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_claude_reserve_release_shows_its_own_deadline(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    await _prepare(screen_harness, tmp_path, monkeypatch, width)
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    config_usage.update_temporary("claude_weekly_reserve", "off", "2099-01-01T00:00:23+09:00")
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.reload()
    section = await _show_group(page, "temporary")
    row = section.locator('[data-temporary-host=""]')
    await _open_setting(row)
    note = row.get_by_text("claude_weekly_reserve: off（until: 2099-01-01T00:00:23+09:00）", exact=True)
    until = row.get_by_label("until", exact=True)
    await expect(row.locator("summary")).to_contain_text("1件")
    await expect(note).to_be_visible()
    await expect(until).to_have_value("")
    following = section.locator('[data-temporary-host="alpha"]')
    before = await _relative_boxes(section, following)
    await row.get_by_text("一時指定を全解除", exact=True).click()
    await section.page.locator("#confirm-dialog").get_by_role("button", name="全解除する").click()
    await expect(row.locator("summary")).to_contain_text("なし")
    await expect(note).to_be_hidden()
    assert_unmoved(before, await _relative_boxes(section, following), context=f"取り置きの解除の全解除（幅{width}）")
    config_usage.update_temporary("claude_weekly_reserve", "off", "2099-01-01T00:00:23+09:00")
    await page.reload()
    await _show_group(page, "temporary")
    await _open_setting(row)
    await expect(note).to_be_visible()
    await row.get_by_label("key", exact=True).select_option("codex_payg_weekly_budget_usd")
    await _fill(row.get_by_label("value", exact=True), "5")
    await until.fill("2098-03-01T12:00:05")
    await row.get_by_role("button", name="一時指定を保存").click()
    await expect(row.locator("summary")).to_contain_text("2件")
    await expect(note).to_be_visible()
    await expect(until).to_have_value("2098-03-01T12:00:05")
    await until.fill("")
    await expect(
        row.get_by_text("このホストの一時指定すべて（claude_weekly_reserveを除く）の期限を解除します。")
    ).to_be_visible()
    assert usage_settings.temporary_settings() == {"claude_weekly_reserve": "off", "codex_payg_weekly_budget_usd": "5"}
