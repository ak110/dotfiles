import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _BrowserHarness,
    _open_filters,
    assert_screen_layout,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _entry_path, _open_detail_more_if_needed

pytestmark = [pytest.mark.browser]

_OVERLAPS_SCRIPT = """footer => {
  const edge = footer.getBoundingClientRect();
  const items = [...footer.querySelectorAll('button, select, label')].filter(item => item.checkVisibility());
  const boxes = items.map(item => [item.id || item.textContent, item.getBoundingClientRect()]);
  return boxes.flatMap(([name, a], index) => [
    ...(a.left < edge.left || a.right > edge.right ? [`${name}が枠の外`] : []),
    ...boxes.slice(index + 1).filter(([, b]) =>
      a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom).map(([other]) => `${name}と${other}`)
  ]);
}"""


@pytest.mark.asyncio(loop_scope="session")
async def test_browser_changes_and_filters_priority(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    repo = "target_repo: github.com/example/repo"
    normal = _entry_path(harness.root, "a-normal.md")
    minor = _entry_path(harness.root, "z-minor.md")
    normal.write_text(f"---\ntype: awi\nstate: inbox\n{repo}\n---\n\n# 通常の作業\n", encoding="utf-8")
    minor.write_text(
        f"---\ntype: awi\nstate: inbox\nsource: glatasks\nkind: feature\n{repo}\n---\n\n# 軽い不具合\n",
        encoding="utf-8",
    )
    await page.goto(harness.base_url + "/")
    expect = playwright.async_api.expect
    minor_row = page.locator('.entry-select[data-key="z-minor.md"]')
    normal_row = page.locator('.entry-select[data-key="a-normal.md"]')
    await minor_row.click()
    detail = page.locator("#detail-dialog")
    actions = detail.locator("#detail-more")
    if await actions.get_attribute("open") is None:
        await actions.locator("summary").click()
    choice = detail.locator("#priority-select")
    mark = detail.locator("#settings-button")
    await expect(choice).to_have_value("normal")
    await expect(mark).to_be_disabled()
    delete = detail.locator("#delete-button")
    before = await measured_box(delete)
    await choice.select_option("low")
    await expect(mark).to_be_enabled()
    assert await measured_box(delete) == before, "priorityを選ぶと、隣の「削除」が動く"
    for width in (1280, 320):
        await page.set_viewport_size({"width": width, "height": 800})
        if await actions.get_attribute("open") is None:
            await actions.locator("summary").click()
        await page.screenshot(path=str(harness.root / f"priority-{width}.png"))
        overlaps = await measure(detail.locator("#detail-footer"), _OVERLAPS_SCRIPT)
        assert not overlaps, (width, overlaps)
    await page.set_viewport_size({"width": 1280, "height": 720})
    await mark.click()
    await expect(detail).to_be_hidden()
    assert "priority: low" in minor.read_text(encoding="utf-8")
    await expect(
        minor_row.locator("xpath=ancestor::*[contains(@class,'entry-row')]").locator(".priority-badge")
    ).to_be_visible()
    loaded = await page.locator("#entry-list .entry-select").evaluate_all(
        "elements => elements.map(element => element.dataset.key)"
    )
    assert loaded.index("z-minor.md") < loaded.index("a-normal.md")
    await _open_filters(page)
    await page.locator("#priority-filter").select_option("low")
    await expect(normal_row).to_have_count(0)
    await minor_row.click()
    if await actions.get_attribute("open") is None:
        await actions.locator("summary").click()
    await expect(choice).to_have_value("low")
    await choice.select_option("high")
    await mark.click()
    await expect(detail).to_be_hidden()
    await expect(minor_row).to_have_count(0)
    await expect(page.locator("#empty-state-message")).to_have_text("条件に一致する項目はありません。")
    assert "priority: high" in minor.read_text(encoding="utf-8")
    await _open_filters(page)
    await page.locator("#priority-filter").select_option("all")
    await minor_row.click()
    if await actions.get_attribute("open") is None:
        await actions.locator("summary").click()
    await expect(choice).to_have_value("high")
    await choice.select_option("normal")
    await mark.click()
    await expect(detail).to_be_hidden()
    assert "priority:" not in minor.read_text(encoding="utf-8")


@pytest.mark.asyncio(loop_scope="session")
async def test_browser_changes_confirm_plan_after_the_item_was_added(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    target = _entry_path(browser_harness.root, "plan.md")
    original = "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/repo\n---\n\n# 方針を確かめる作業\n"
    target.write_text(original, encoding="utf-8")
    await page.goto(browser_harness.base_url + "/")
    detail = page.locator("#detail-dialog")
    choice = detail.get_by_role("checkbox", name="方針を確認してから進める")
    change = detail.get_by_role("button", name="変更", exact=True)
    for checked in (True, False):
        await page.locator('.entry-select[data-key="plan.md"]').click()
        await _open_detail_more_if_needed(page, "#settings-button")
        await expect(choice).to_be_checked(checked=not checked)
        await expect(change).to_be_disabled()
        await choice.set_checked(checked)
        await detail.locator("#priority-select").select_option("low" if checked else "normal")
        await change.click()
        await expect(detail).to_be_hidden()
        saved = target.read_text(encoding="utf-8")
        assert ("confirm_plan: true" in saved, "priority: low" in saved) == (checked, checked)
    assert target.read_text(encoding="utf-8") == original


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_browser_recovers_after_priority_conflict(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    target = _entry_path(harness.root, "minor-conflict.md")
    before = "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/repo\n---\n\n# 対象\n"
    target.write_text(before, encoding="utf-8")
    changed = before + "\n別の担当が追記した本文。\n"
    injected = False

    async def edit_before_request(route: playwright.async_api.Route) -> None:
        nonlocal injected
        if not injected:
            target.write_text(changed, encoding="utf-8")
            injected = True
        await route.continue_()

    await page.route("**/minor-conflict.md/settings", edit_before_request)
    await page.set_viewport_size({"width": 320, "height": 640})
    await page.goto(harness.base_url + "/")
    expect = playwright.async_api.expect
    row = page.locator('.entry-select[data-key="minor-conflict.md"]')
    await row.click()
    detail = page.locator("#detail-dialog")
    actions = detail.locator("#detail-more")
    if await actions.get_attribute("open") is None:
        await actions.locator("summary").click()
    choice = detail.locator("#priority-select")
    mark = detail.locator("#settings-button")
    await choice.select_option("low")
    await mark.click()
    await expect(detail.locator("#detail-alert")).to_contain_text("最新の内容を表示しました")
    await expect(detail.locator("#detail-dialog-body")).to_be_focused()
    assert await measure(detail.locator("#detail-alert"), "alert => alert.scrollHeight <= alert.clientHeight + 1")
    await expect(choice).to_have_value("low")
    await expect(mark).to_be_enabled()
    message = await measured_box(detail.locator("#detail-alert"))
    footer = await measured_box(detail.locator("#detail-footer"))
    assert message is not None and footer is not None
    assert message["y"] + message["height"] <= footer["y"], "競合の案内が下端に隠れる"
    await expect(detail.locator("#detail-alert")).not_to_contain_text("前回の書きかけ")
    assert target.read_text(encoding="utf-8") == changed
    await detail.locator("#detail-close-button").click()
    await row.click()
    if await actions.get_attribute("open") is None:
        await actions.locator("summary").click()
    await expect(detail.locator("#detail-content")).to_contain_text("別の担当が追記")
    await choice.select_option("low")
    await mark.click()
    await expect(detail).to_be_hidden()
    assert "priority: low" in target.read_text(encoding="utf-8")
    assert "別の担当が追記した本文。" in target.read_text(encoding="utf-8")
    await row.click()
    if await actions.get_attribute("open") is None:
        await actions.locator("summary").click()
    await choice.select_option("high")
    changed = target.read_text(encoding="utf-8").replace("priority: low", "priority: high")
    injected = False
    await mark.click()
    await expect(detail.locator("#detail-status")).to_have_text("minor-conflict.mdは、もう同じ設定に変わっています。")
    await page.set_viewport_size({"width": 320, "height": 500})
    if await actions.get_attribute("open") is None:
        await actions.locator("summary").click()
    await detail.locator("#delete-button").click()
    target.write_text(target.read_text(encoding="utf-8") + "\n削除の確認中の更新。\n", encoding="utf-8")
    harness.current_state.publish()
    await expect(detail.locator("#detail-alert")).to_contain_text("外部更新により削除確認を閉じました。")
    assert await measure(detail.locator("#detail-alert"), "alert => alert.scrollHeight <= alert.clientHeight + 1")


@routed_responses
@pytest.mark.cpu_limit(1.5, reason="3通りのチップ数と5通りのリポジトリ名を同じサーバーとブラウザーで順に検証する。")
@pytest.mark.asyncio(loop_scope="session")
async def test_repository_name_wraps_only_when_it_cannot_fit(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    _entry_path(browser_harness.root, "chips.md").write_text(
        "---\ntype: awi\nstate: processing\ntarget_repo: github.com/example/repo\n---\n\n# 複数のチップを持つ行\n",
        encoding="utf-8",
    )
    names = (
        ("アルファ", True),
        ("社内ポータル管理", True),
        ("recordingstudio", True),
        ("とても長い名前を付けた日本語のリポジトリの表示名とその補足", False),
        ("a" * 60, False),
    )
    current_chips = "none"

    async def with_chips(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        payload = await response.json()
        for entry in payload["entries"]:
            if entry["filename"] == "chips.md" and current_chips != "none":
                entry.update(
                    merge_pending=True,
                    blocked_reason="dependency-unmet-internal",
                    plan=True,
                    **({"priority": "low"} if current_chips == "many-and-low" else {}),
                )
        await route.fulfill(response=response, json=payload)

    await page.route("**/api/entries?*", with_chips)
    await page.set_viewport_size({"width": 320, "height": 640})
    for chips in ("none", "many", "many-and-low"):
        current_chips = chips
        await page.goto(browser_harness.base_url + "/")
        row = page.locator("#entry-list .entry-row").filter(has=page.locator('.entry-select[data-key="chips.md"]'))
        await playwright.async_api.expect(row.locator(".status-chip")).to_have_count(
            {"none": 1, "many": 4, "many-and-low": 5}[chips]
        )
        # 一覧は描き直すたびに行を作り直すため、行を探すことと測ることを画面の中で続けて行う。 pyfltr: allow-comment(判断の理由)
        for name, one_line in names:
            measured = await page.evaluate(
                """name => {
                  const row = document.querySelector('.entry-select[data-key="chips.md"]').closest('.entry-row');
                  const cell = row.querySelector('.target-repo-cell');
                  cell.textContent = name;
                  const range = document.createRange();
                  range.selectNodeContents(cell);
                  const chips = [...row.querySelectorAll('.status-chip')];
                  return {
                    lines: new Set([...range.getClientRects()].map(box => box.top)).size,
                    overflow: [document.documentElement, cell, ...chips].some(node => node.scrollWidth > node.clientWidth),
                    outside: cell.getBoundingClientRect().right - row.getBoundingClientRect().right,
                    split: chips.filter(chip => {
                      const text = document.createRange();
                      text.selectNodeContents(chip);
                      return text.getClientRects().length > 1;
                    }).map(chip => chip.textContent),
                  };
                }""",
                name,
            )
            assert (measured["lines"] == 1) is one_line, (chips, name, measured)
            assert not measured["overflow"] and measured["outside"] <= 0, (chips, name, measured)
            assert not measured["split"], (chips, name, measured)
        await assert_screen_layout(page)
