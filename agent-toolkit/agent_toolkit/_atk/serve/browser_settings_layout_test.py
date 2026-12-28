import asyncio
import pathlib
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen, config_settings, config_usage, usage_refresh
from agent_toolkit._atk.serve.browser_settings_test import (
    _observe_settings_reads,
    _open_setting,
    _remotes,
    _wait_settings_read,
    add_temporary,
)
from agent_toolkit._common import usage_settings
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import (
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
from agent_toolkit._testing.serve_layout_guard import FIELD_GRID_SCRIPT, GROUP_GAPS_SCRIPT

pytestmark = [pytest.mark.browser]

_REPO = "github.com/example/layout"
_CODEX_BUDGET = "codex_payg_weekly_budget_usd"
_CLAUDE_BUDGET = "claude_payg_weekly_budget_usd"
_GROUPS = {
    "connections": "接続・資格情報",
    "usage": "利用枠",
    "models": "工程別モデル",
    "automation": "週次・自動実行",
    "repos": "リポジトリ",
    "serve": "atk serve",
    "other": "環境",
    "temporary": "一時指定",
}
_LABELS = ".ui-field > :first-child"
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
_LOADING_WATCHED = ":is(summary, legend, label, [role=group] > span, button, .settings-host-value)"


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


async def _prepare(
    screen_harness: _ScreenHarness,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    width: int,
    *,
    temporary: tuple[str, str, str | None] | None = None,
) -> None:
    _remotes(tmp_path, monkeypatch, ("alpha", "beta"))
    config_screen.update_settings({"action": "repo", "operation": "add", "repo": _REPO, "edit": "awi"})
    if temporary:
        config_usage.update_temporary(*temporary)
    await screen_harness.page.set_viewport_size({"width": width, "height": 900})
    await screen_harness.prepare_values()
    await screen_harness.page.goto(screen_harness.base_url + "/settings")


@pytest.mark.cpu_limit(3.0, reason="設定画面の8分類を5つの幅で開き、欄の端と組の間隔を実ブラウザーで測る。")
@pytest.mark.asyncio(loop_scope="session")
async def test_every_settings_group_uses_one_field_grid(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    await _prepare(screen_harness, tmp_path, monkeypatch, 1280, temporary=(_CODEX_BUDGET, "5", None))
    edges: dict[int, tuple[list[float], list[float]]] = {}
    for group in _GROUPS:
        section = await _show_group(page, group)
        await section.evaluate("section => section.querySelectorAll('details').forEach(row => { row.open = true; })")
        await playwright.async_api.expect(section.locator(".ui-fields .inline-loading")).to_have_count(0)
        for width in (1280, 800, 768, 390, 320):
            async with _at_viewport(page, width, 900):
                context = f"{group}（幅{width}）"
                measured = await measure(section, FIELD_GRID_SCRIPT)
                assert len(measured["lefts"]) == len(measured["rights"]) == 1, (
                    f"{context}: 欄の端が分類の中でそろわない: {measured}"
                )
                shared = edges.setdefault(width, (measured["lefts"], measured["rights"]))
                assert (measured["lefts"], measured["rights"]) == shared, (
                    f"{context}: 欄の端がほかの分類とそろわない: {measured}"
                )
                assert measured["between"] == [16], f"{context}: 組の間の間隔が1通りでない: {measured}"
                assert set(measured["inside"]) <= {4}, f"{context}: 組の中の間隔が1通りでない: {measured}"
                assert not measured["awayFromControl"], f"{context}: 文が自分の欄の直後にない: {measured}"
                if group == "repos":
                    # 広い幅では1台を1行に並べ、狭い幅では端末どうしを端末の中の組より離す。 pyfltr: allow-comment(判断の理由)
                    assert measured["betweenNested"] == [16 if width > 768 else 24], f"{context}: {measured}"
                    # 場所が読めるかは文字の幅で変わるため、ユーザーの画面に近い字幅のフォントにそろえて測る。
                    # CIの既定のフォントは字幅が広く、27字が260pxの欄に入らない。 pyfltr: allow-comment(判断の理由)
                    set_font = "font => document.documentElement.style.setProperty('--font-family-base', font)"
                    await page.evaluate(set_font, '"Liberation Sans", "DejaVu Sans", sans-serif')
                    paths = section.locator("[role=group][data-host] .settings-field:first-child input")
                    for value in ("/home/aki/projects/pytilpack", r"C:\Users\ms\dotfiles"):
                        await paths.evaluate_all("(items, value) => items.forEach(item => { item.value = value; })", value)
                        clipped = await measure_all(
                            paths,
                            "items => items.filter(item => item.scrollWidth > item.clientWidth).map(item => item.clientWidth)",
                        )
                        assert await paths.count() == 3 and not clipped, f"{context}: pathの欄で{value}が切れる: {clipped}"
                    await page.evaluate(set_font, "")
                assert not await page.evaluate(GROUP_GAPS_SCRIPT), context
                labels = await measure_all(section.locator(_LABELS), _LABEL_LINES_SCRIPT)
                # 幅320では、字幅の広いフォント（CIの既定）で29字の項目名が1行に入らない。欄の上に積むため、欠けなければ折り返してよい。
                # pyfltr: allow-comment(判断の理由)
                broken = [label for label in labels if (width > 320 and label["lines"] != 1) or label["clipped"]]
                assert labels, f"{context}: ラベルがありません"
                assert not broken, f"{context}: ラベルが折り返すか省略された: {broken}"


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
    page = screen_harness.page
    await _observe_settings_reads(page)
    await _prepare(screen_harness, tmp_path, monkeypatch, width)
    await _wait_settings_read(page)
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
    await expect(save).to_be_disabled()
    before = await _relative_boxes(section, watched)
    save_before = await _relative_boxes(section, save)
    original = await control.input_value()
    await _fill(control, value)
    await expect(save).to_be_enabled()
    await _fill(control, original)
    await expect(save).to_be_disabled()
    await _fill(control, value)
    await expect(save).to_be_enabled()
    assert_unmoved(before, await _relative_boxes(section, watched), context=f"{group}の入力（幅{width}）")
    await save.click()
    await expect(item.locator(".settings-item-result")).to_have_text("保存しました。")
    item = section.locator(row)
    save = item.locator(".settings-form-actions button[type=submit]")
    await expect(save).to_be_disabled()
    assert_unmoved(before, await _relative_boxes(section, watched), context=f"{group}の保存（幅{width}）")
    save_after = await _relative_boxes(section, save)
    (before_box,), (after_box,) = save_before.values(), save_after.values()
    assert_unmoved({"保存ボタン": before_box}, {"保存ボタン": after_box}, context=f"{group}の保存ボタン（幅{width}）")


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
            await add_temporary(section.locator(row), _CODEX_BUDGET)
            save = section.locator(row).get_by_role("button", name="一時指定を保存")
            value = section.locator(row).get_by_label(_CODEX_BUDGET, exact=True)
            await _fill(value, "5")
            await expect(save).to_be_enabled()
            watched = section.locator(f"{_WATCHED}, {row} .settings-form-actions button")
            added = await _relative_boxes(section, watched)
            result = section.locator(f"{row} .settings-form-actions .settings-item-result")
            await save.click()
            await expect(clear).to_be_visible()
            await expect(result).to_have_text("保存しました。")
            assert_unmoved(added, await _relative_boxes(section, watched), context=f"一時指定の保存（幅{width}）")
            answer_allowed = asyncio.Event()

            async def hold(route: playwright.async_api.Route, *, allowed: asyncio.Event = answer_allowed) -> None:
                if route.request.method == "POST":
                    await allowed.wait()
                await route.continue_()

            await section.page.route("**/api/settings", hold)
            await clear.press("Enter")
            await section.page.locator("#confirm-dialog").get_by_role("button", name="全解除する").press("Enter")
            try:
                await expect(clear).to_have_attribute("aria-busy", "true")
            finally:
                answer_allowed.set()
            await expect(clear).to_be_hidden()
            await expect(section.locator(row).get_by_text("解除しました。", exact=True)).to_be_visible()
            await expect(value).to_have_count(0)
            await expect(section.locator(f"{row} > summary")).to_be_focused()
            await section.page.unroute("**/api/settings", hold)


@pytest.mark.parametrize("width", [390, 320])
@pytest.mark.cpu_limit(2.0, reason="実ブラウザーでEnterによる追加・更新と個別解除の前後の表示と位置を比べる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_temporary_enter_updates_focused_row_without_moving_next_host(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    await _prepare(screen_harness, tmp_path, monkeypatch, width, temporary=("codex_payg_weekly_budget_usd", "5", None))
    page = screen_harness.page
    section = await _show_group(page, "temporary")
    row = section.locator('[data-temporary-host=""]')
    await _open_setting(row)
    value = row.get_by_label(_CLAUDE_BUDGET, exact=True)
    following = section.locator('[data-temporary-host="alpha"]')
    expect = playwright.async_api.expect
    await expect(following).to_be_visible()
    await add_temporary(row, _CLAUDE_BUDGET)
    await expect(value).to_be_focused()
    before = await _relative_boxes(section, following)
    count = row.locator("summary .settings-current-values")
    for amount in ("12", "29"):
        await value.fill(amount)
        await value.press("Enter")
        await expect(row.get_by_text("保存しました。", exact=True)).to_be_visible()
        assert config_usage.temporary_settings()[_CLAUDE_BUDGET] == amount
        await expect(count).to_have_text("2件")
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
    await row.get_by_role("button", name=f"{_CLAUDE_BUDGET}を解除").press("Enter")
    await expect(count).to_have_text("1件")
    await expect(value).to_have_count(0)
    await expect(row.get_by_text(f"{_CLAUDE_BUDGET}を解除しました。", exact=True)).to_be_visible()
    await expect(row.get_by_label(_CODEX_BUDGET, exact=True)).to_be_focused()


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
    await _prepare(screen_harness, tmp_path, monkeypatch, width, temporary=("codex_payg_weekly_budget_usd", "5", deadline))
    page = screen_harness.page
    section = await _show_group(page, "temporary")
    row = section.locator('[data-temporary-host=""]')
    await _open_setting(row)
    expect = playwright.async_api.expect
    picker = row.get_by_label("追加", exact=True)
    value = row.get_by_label(choice, exact=True)
    until = row.get_by_label("until", exact=True)
    save = row.get_by_role("button", name="一時指定を保存")
    warning = row.get_by_text("このホストの一時指定すべての期限を", exact=False)
    await expect(row.get_by_label(_CODEX_BUDGET, exact=True)).to_have_value("5")
    available = {name for name in config_settings.MUTABLE_KEY_DEFAULTS if config_usage.allowed_temporary_key(name)}
    options = await picker.locator("option").evaluate_all("items => items.map(item => item.value).filter(Boolean)")
    assert set(options) == available - {"codex_fast_mode", _CODEX_BUDGET}
    first, second = config_settings.SETTING_CHOICES[choice][:2]
    await add_temporary(row, choice)
    await value.select_option(first)
    await save.click()
    await expect(row.locator("summary")).to_contain_text("2件")
    assert config_usage.read_settings().get("until") == deadline
    await expect(value).to_have_value(first)
    await value.select_option(second)
    await expect(row.get_by_text("保存しました。", exact=True)).to_have_count(0)
    await expect(warning).to_have_count(0)
    await save.click()
    await expect(row.get_by_text("保存しました。", exact=True)).to_be_visible()
    assert config_usage.read_settings().get("until") == deadline
    await page.reload()
    await _show_group(page, "temporary")
    await _open_setting(row)
    await expect(value).to_have_value(second)
    await row.get_by_role("button", name=f"{choice}を解除").click()
    await expect(row.locator("summary")).to_contain_text("1件")
    await expect(row.get_by_label(_CODEX_BUDGET, exact=True)).to_have_value("5")
    await expect(until).to_have_value("2099-01-01T00:00:23" if deadline else "")
    await expect(section.locator('[data-temporary-host="alpha"] summary')).to_contain_text("なし")
    assert config_usage.temporary_settings() == {_CODEX_BUDGET: "5"}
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
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    release = ("claude_weekly_reserve", "off", "2099-01-01T00:00:23+09:00")
    await _prepare(screen_harness, tmp_path, monkeypatch, width, temporary=release)
    page = screen_harness.page
    expect = playwright.async_api.expect
    section = await _show_group(page, "temporary")
    row = section.locator('[data-temporary-host=""]')
    await _open_setting(row)
    note = row.get_by_text("off（until: 2099-01-01T00:00:23+09:00）", exact=True)
    until = row.get_by_label("until", exact=True)
    await expect(row.locator("summary")).to_contain_text("1件")
    await expect(note).to_be_visible()
    await expect(until).to_have_value("")
    following = section.locator('[data-temporary-host="alpha"]')
    await expect(following).to_be_visible()
    await row.get_by_text("一時指定を全解除", exact=True).click()
    await section.page.locator("#confirm-dialog").get_by_role("button", name="全解除する").click()
    await expect(row.locator("summary")).to_contain_text("なし")
    await expect(note).to_be_hidden()
    config_usage.update_temporary(*release)
    await page.reload()
    await _show_group(page, "temporary")
    await _open_setting(row)
    await expect(note).to_be_visible()
    await add_temporary(row, _CODEX_BUDGET)
    await _fill(row.get_by_label(_CODEX_BUDGET, exact=True), "5")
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
