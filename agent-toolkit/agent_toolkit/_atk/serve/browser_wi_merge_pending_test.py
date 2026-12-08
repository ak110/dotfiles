import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _BrowserHarness,
    _open_filters,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [
    pytest.mark.browser,
]

_ENTRIES = {
    "pending.md": ("inbox", "source: add-awi-by-user\nmerge_branch: feat/pending\n"),
    "implemented.md": ("inbox", "source: implement\nmerge_branch: feat/implemented\n"),
    "adopted.md": ("adopted", "source: implement\nmerge_branch: feat/adopted\n"),
    "rejected.md": ("rejected", "merge_branch: feat/rejected\n"),
    "plain.md": ("inbox", "source: implement\n"),
}


@pytest.mark.asyncio(loop_scope="session")
async def test_merge_pending_filter_lists_only_unfinished_merge_awi(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    for filename, (state, extra) in _ENTRIES.items():
        _entry_path(harness.root, filename).write_text(
            f"---\ntype: awi\nstate: {state}\ntarget_repo: github.com/example/repo\n{extra}---\n\n{filename}の本文\n",
            encoding="utf-8",
        )
    await page.goto(harness.base_url + "/")
    rows = page.locator("#entry-list .entry-row")
    await rows.filter(has_text="plain.md").wait_for(state="visible")
    await _open_filters(page)
    await playwright.async_api.expect(page.locator("#state-filter")).to_have_value("all")
    await playwright.async_api.expect(page.locator("#merge-pending-filter option")).to_have_text(
        ["すべて", "取り込み待ち", "取り込み待ち以外"]
    )

    async with page.expect_response(lambda response: "merge_pending=yes" in response.url):
        await page.locator("#merge-pending-filter").select_option("yes")
    await playwright.async_api.expect(rows).to_have_count(2)
    for filename, branch in (("pending.md", "feat/pending"), ("implemented.md", "feat/implemented")):
        row = rows.filter(has_text=filename)
        await playwright.async_api.expect(row.locator(".merge-pending-badge")).to_have_text("取り込み待ち")
        await playwright.async_api.expect(row).not_to_contain_text(branch)
    await playwright.async_api.expect(page.locator("#wi-effective-conditions")).to_contain_text("取り込み: 取り込み待ち")

    await page.locator("#clear-filters-button").click()
    await playwright.async_api.expect(page.locator("#merge-pending-filter")).to_have_value("all")
    for filename in _ENTRIES:
        await playwright.async_api.expect(rows.filter(has_text=filename)).to_have_count(1)
    for filename, branch in (("adopted.md", "feat/adopted"), ("rejected.md", "feat/rejected")):
        row = rows.filter(has_text=filename)
        await playwright.async_api.expect(row).not_to_contain_text(branch)
        await playwright.async_api.expect(row.locator(".merge-pending-badge")).to_have_count(0)
    plain = rows.filter(has_text="plain.md")
    await playwright.async_api.expect(plain.locator(".merge-pending-badge")).to_have_count(0)
