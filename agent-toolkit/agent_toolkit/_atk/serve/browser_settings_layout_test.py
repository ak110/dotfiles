"""設定画面の配置の不変条件（同じ節の入力欄の整列、入力と保存の前後の不動）を実ブラウザーで確かめる。  pyfltr: allow-comment"""

import asyncio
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
_LABELS = ":is(.settings-host-row, .settings-field) > label"
# pyfltr: allow-comment ラベルの行数と、列に収まらず省略された文字の有無を返す。行数は文字の矩形の上端の種類で数える。
# pyfltr: allow-comment 識別子の要素の枠は文字と上端が違うため、文字の節点の矩形だけを数える。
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
# pyfltr: allow-comment 位置を比べる要素。ボタンは表示の有無で並びが変わるため、保存ボタンは個別に比べる。
_WATCHED = ":is(summary, input, select, textarea)"
# pyfltr: allow-comment 取得の前後で比べる要素。取得中の印は入力欄へ替わるため、周りの見出し・ラベル・ボタンで比べる。
_LOADING_WATCHED = ":is(summary, legend, label, button, .settings-host-value)"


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
        # pyfltr: allow-comment ラベルは1行に収め、ホスト名などの識別子を途中で折り返したり省略したりしない。
        labels = await section.locator(_LABELS).evaluate_all(_LABEL_LINES_SCRIPT)
        assert labels, f"{group}（幅{width}）: ラベルがありません"
        broken = [label for label in labels if label["lines"] != 1 or label["clipped"]]
        assert not broken, f"{group}（幅{width}）: ラベルが折り返すか省略された: {broken}"


async def _relative_boxes(
    section: playwright.async_api.Locator, locator: playwright.async_api.Locator
) -> dict[str, dict[str, typing.Any]]:
    # pyfltr: allow-comment 入力欄へのフォーカスで本文の枠がスクロールしても差にならないよう、節の左上からの位置で比べる。
    # pyfltr: allow-comment 保存の後に行を作り直すと入力欄のidが変わるため、並びの順と要素の種類で対応させる。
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


@pytest.mark.parametrize("width", (1280, 390))
@pytest.mark.cpu_limit(1.5, reason="別ホストの設定の取得を止め、取得中と取得後の行の位置と高さを実ブラウザーで比べる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_loading_remote_host_keeps_rows_in_place(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    """別ホストの設定の取得中は入力欄と同じ高さを取り、取得の前後で行の高さと後続の行の位置を変えない。  pyfltr: allow-comment

    工程別モデルは短い値と、30字を超えて複数行の入力欄になる値を比べる。
    狭い幅では他の設定も開いて値の長さで伸びるため、比べる設定の枠の左上からの位置で比べる。
    """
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
    await _prepare(screen_harness, tmp_path, monkeypatch, width)
    await asyncio.wait_for(held.wait(), timeout=5)
    rows = [
        ("repos", f'[data-repository="{_REPO}"]'),
        ("models", '[data-setting="write_model"]'),
        ("models", '[data-setting="orchestrate_model"]'),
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
    await page.unroute("**/api/settings?*", hold_alpha)


@pytest.mark.parametrize("width", (1280, 390))
@pytest.mark.parametrize(
    ("group", "row", "label", "value"),
    [
        ("models", '[data-setting="orchestrate_model"]', "browser-test", "codex:sol/high"),
        ("usage", '[data-setting="claude_payg_account"]', "browser-test", "layout-account"),
        ("automation", '[data-setting="session_review_auto_start"]', "browser-test", "false"),
        ("repos", f'[data-repository="{_REPO}"]', "short_name", "layout-name"),
        ("temporary", '[data-temporary-host=""]', "value", "codex:luna/low"),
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


@pytest.mark.parametrize("width", (1280, 390))
@pytest.mark.cpu_limit(
    2.0, reason="一時指定の保存と全解除の前後で、全解除の出入りと入力欄・保存ボタンの位置を実ブラウザーで比べる。"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_clear_all_temporary_appears_only_while_overrides_exist(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    await _prepare(screen_harness, tmp_path, monkeypatch, width)
    expect = playwright.async_api.expect
    section = await _show_group(screen_harness.page, "temporary")
    row = '[data-temporary-host=""]'
    await _open_setting(section.locator(row))
    clear = section.locator(row).get_by_text("一時指定を全解除", exact=True)
    # pyfltr: allow-comment 解除する一時指定が無い間は、押せない部品を見せない（支援技術にも出さない）。
    await expect(clear).to_be_hidden()
    await expect(section.locator(row).get_by_role("button", name="一時指定を全解除")).to_have_count(0)
    watched = section.locator(row).locator(_WATCHED)
    save = section.locator(f"{row} .settings-form-actions button[type=submit]")
    before = await _relative_boxes(section, watched)
    save_before = await _relative_boxes(section, save)
    await _fill(section.locator(row).get_by_label("value", exact=True), "codex:luna/low")
    await save.click()
    await expect(clear).to_be_visible()
    assert_unmoved(before, await _relative_boxes(section, watched), context=f"一時指定の保存（幅{width}）")
    assert_unmoved(save_before, await _relative_boxes(section, save), context=f"一時指定の保存ボタン（幅{width}）")
    await clear.click()
    await expect(clear).to_be_hidden()
    assert_unmoved(before, await _relative_boxes(section, watched), context=f"一時指定の全解除（幅{width}）")
    assert_unmoved(save_before, await _relative_boxes(section, save), context=f"全解除の後の保存ボタン（幅{width}）")
