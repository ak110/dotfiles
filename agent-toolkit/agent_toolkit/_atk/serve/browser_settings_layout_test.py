"""設定画面の配置の不変条件（同じ節の入力欄の整列、入力と保存の前後の不動）を実ブラウザーで確かめる。  pyfltr: allow-comment"""

import pathlib
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen, usage_refresh
from agent_toolkit._atk.serve.browser_settings_test import _open_setting, _remotes
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import assert_aligned, assert_unmoved, element_boxes
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401  # pylint: disable=unused-import

pytestmark = [pytest.mark.browser]

_REPO = "github.com/example/layout"
_GROUPS = {
    "models": "工程別モデル",
    "connections": "接続・資格情報",
    "usage": "利用枠",
    "automation": "週次・自動実行",
    "repos": "リポジトリ",
    "temporary": "一時指定",
}
_CONTROLS = ":is(.settings-host-value, .settings-field) > :is(input, select, textarea)"
# pyfltr: allow-comment 位置を比べる要素。ボタンは表示の有無で並びが変わるため、保存ボタンは個別に比べる。
_WATCHED = ":is(summary, input, select, textarea)"


@pytest.fixture(autouse=True)
def isolate_observation_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: [])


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
    await screen_harness.page.goto(screen_harness.base_url + "/settings")


@pytest.mark.parametrize("width", (1280, 390))
@pytest.mark.cpu_limit(2.0, reason="設定画面の6分類を開き、同じ分類の入力欄の左端と幅を実ブラウザーで比べる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_inputs_in_each_settings_group_share_left_edge_and_width(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    await _prepare(screen_harness, tmp_path, monkeypatch, width)
    page = screen_harness.page
    for group in _GROUPS:
        section = await _show_group(page, group)
        await section.evaluate("section => section.querySelectorAll('details').forEach(row => { row.open = true; })")
        if group in ("connections", "usage"):
            # pyfltr: allow-comment ホストごとの行が全ホスト分そろってから比べる。
            await playwright.async_api.expect(
                section.locator('[data-host="beta"] .settings-host-value > input').first
            ).to_be_visible()
        controls = section.locator(_CONTROLS)
        await playwright.async_api.expect(controls.first).to_be_visible()
        assert_aligned(await element_boxes(controls), context=f"{group}（幅{width}）")


async def _relative_boxes(
    section: playwright.async_api.Locator, locator: playwright.async_api.Locator
) -> dict[str, dict[str, typing.Any]]:
    # pyfltr: allow-comment 入力欄へのフォーカスで本文の枠がスクロールしても差にならないよう、節の左上からの位置で比べる。
    origin = next(iter((await element_boxes(section)).values()))
    return {
        key: box | {"left": box["left"] - origin["left"], "top": box["top"] - origin["top"]}
        for key, box in (await element_boxes(locator)).items()
    }


async def _fill(control: playwright.async_api.Locator, value: str) -> None:
    if await control.evaluate("node => node.tagName") == "SELECT":
        await control.select_option(value)
    else:
        await control.fill(value)


@pytest.mark.parametrize("width", (1280, 390))
@pytest.mark.parametrize(
    ("group", "row", "label", "value"),
    [
        ("models", '[data-setting="orchestrate_model"]', "browser-test", "codex:sol/high"),
        ("usage", '[data-setting="claude_payg_account"]', "browser-test", "layout-account"),
        ("automation", '[data-setting="session_review_auto_start"]', "browser-test", "false"),
        ("repos", f'[data-repository="{_REPO}"]', "短縮名", "layout-name"),
        ("temporary", '[data-temporary-host=""]', "値", "codex:luna/low"),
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
    # pyfltr: allow-comment 後続の行も開き、結果の表示で押し出されないかを比べられるようにする。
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
    # pyfltr: allow-comment 一時指定は保存後に行を作り直すため、作り直した後の要素で比べる。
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
    section = await _show_group(screen_harness.page, "models")
    item = section.locator('[data-setting="orchestrate_model"]')
    await _open_setting(item)
    control = item.get_by_label("browser-test", exact=True)
    save = item.get_by_role("button", name="保存", exact=True)
    expect = playwright.async_api.expect
    original = await control.input_value()
    await expect(save).to_be_disabled()
    await control.fill("codex:sol/high")
    await expect(save).to_be_enabled()
    await control.fill(original)
    await expect(save).to_be_disabled()
