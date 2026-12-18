import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _open_filters,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [pytest.mark.browser]


@pytest.mark.asyncio(loop_scope="session")
async def test_browser_marks_filters_and_restores_when_idle(browser_harness: _BrowserHarness) -> None:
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
    mark = detail.locator("#when-idle-button")
    await expect(mark).to_have_text("後回しにする")
    await mark.click()
    await expect(detail).to_be_hidden()
    assert "when_idle: true" in minor.read_text(encoding="utf-8")
    await expect(page.get_by_text("後回し（このページ 1件）")).to_be_visible()
    loaded = await page.locator("#entry-list .entry-select").evaluate_all(
        "elements => elements.map(element => element.dataset.key)"
    )
    assert loaded.index("a-normal.md") < loaded.index("z-minor.md")
    await _open_filters(page)
    await page.locator("#when-idle-filter").select_option("yes")
    await expect(normal_row).to_have_count(0)
    await minor_row.click()
    if await actions.get_attribute("open") is None:
        await actions.locator("summary").click()
    await expect(mark).to_have_text("後回しを解除")
    await mark.click()
    await expect(detail).to_be_hidden()
    await expect(minor_row).to_have_count(0)
    assert "when_idle:" not in minor.read_text(encoding="utf-8")
    await _open_filters(page)
    await page.locator("#when-idle-filter").select_option("all")
    await minor_row.click()
    if await actions.get_attribute("open") is None:
        await actions.locator("summary").click()
    await expect(mark).to_have_text("後回しにする")


@pytest.mark.asyncio(loop_scope="session")
async def test_browser_recovers_after_when_idle_conflict(browser_harness: _BrowserHarness) -> None:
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

    await page.route("**/minor-conflict.md/when-idle", edit_before_request)
    await page.goto(harness.base_url + "/")
    expect = playwright.async_api.expect
    row = page.locator('.entry-select[data-key="minor-conflict.md"]')
    await row.click()
    detail = page.locator("#detail-dialog")
    actions = detail.locator("#detail-more")
    if await actions.get_attribute("open") is None:
        await actions.locator("summary").click()
    mark = detail.locator("#when-idle-button")
    await mark.click()
    await expect(mark).to_be_disabled()
    await expect(detail.locator("#detail-alert")).to_contain_text("開き直")
    assert target.read_text(encoding="utf-8") == changed
    await detail.locator("#detail-close-button").click()
    await row.click()
    if await actions.get_attribute("open") is None:
        await actions.locator("summary").click()
    await expect(detail.locator("#detail-content")).to_contain_text("別の担当が追記")
    await mark.click()
    await expect(detail).to_be_hidden()
    assert "when_idle: true" in target.read_text(encoding="utf-8")
    assert "別の担当が追記した本文。" in target.read_text(encoding="utf-8")
