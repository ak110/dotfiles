import datetime
import pathlib
import re

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _observe_screen_requests,
    _wait_wi_initial_load,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [
    pytest.mark.browser,
]

_LONG_HOST = "build-runner-with-a-very-long-hostname-0123456789.example.internal"


def _processing(name: str, title: str, holder: str) -> str:
    return f"---\ntype: awi\nstate: processing\ntarget_repo: example/repo\n{holder}---\n\n# {title}\n"


def _owner(host: str, acquired: datetime.datetime) -> str:
    return (
        "owner:\n"
        "  id: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
        f"  host: {host}\n"
        "  kind: conversation\n"
        "  session: s-1\n"
        f"  acquired: '{acquired.isoformat(timespec='seconds')}'\n"
    )


# pyfltr: allow-comment ラベル列のチップの種類。ユーザーの要件で列を狭く保つため、
# pyfltr: allow-comment wi_list_render.jsの定義と一緒にここも直さない限り種類を増やせない。
_STATUS_CHIP_CLASSES = {
    "state-badge",
    "merge-pending-badge",
    "blocked-badge",
    "branch-badge",
    "when-idle-badge",
    "plan-badge",
    "unanswered-badge",
}
# pyfltr: allow-comment 全種類のチップを持つ行のチップの文言。所有者のチップは含めず、
# pyfltr: allow-comment セルの幅はこの文言のチップを1行に並べた幅（チップの内容で決まる幅）を超えない。
# pyfltr: allow-comment 幅をpxの定数で固定すると描画環境のフォントで変わる（手元586px、CIのUbuntu 648px）ため、
# pyfltr: allow-comment 同じ描画の中で比べる。
_STATUS_CHIP_TEXTS = ["processing", "取り込み待ち", "blocked", "release-candidate-branch", "後回し", "plan", "unanswered"]


async def _render_all_chips(harness: _BrowserHarness) -> playwright.async_api.Locator:
    page = harness.page
    acquired = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=12, hours=23)
    holder = _owner(_LONG_HOST, acquired) + "target_branch: release-candidate-branch\nplan_file: plan.md\nwhen_idle: true\n"
    _entry_path(harness.root, "all-chips.md").write_text(
        _processing("all-chips.md", "全種類のチップを持つ処理中の項目の題名", holder), encoding="utf-8"
    )

    async def with_all_flags(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        payload = await response.json()
        for entry in payload["entries"]:
            if entry["filename"] == "all-chips.md":
                entry.update(
                    kind="uwi",
                    answered=False,
                    plan=True,
                    when_idle=True,
                    merge_pending=True,
                    blocked_reason="dependency-unmet-internal",
                    target_branch="release-candidate-branch",
                )
        await route.fulfill(response=response, json=payload)

    await page.route("**/api/entries?*", with_all_flags)
    await page.set_viewport_size({"width": 1280, "height": 840})
    await _observe_screen_requests(page)
    await page.goto(harness.base_url + "/")
    # pyfltr: allow-comment 経路の差し替えが応答を待つ間に試験が終わらないよう、初期読み込みの取得を終えてから測る。
    await _wait_wi_initial_load(page)
    row = page.locator(".entry-row").filter(has=page.locator('.entry-select[data-key="all-chips.md"]'))
    await playwright.async_api.expect(row.locator(".status-cell > .unanswered-badge")).to_be_visible()
    return row


@pytest.mark.asyncio(loop_scope="session")
async def test_status_cell_keeps_defined_chip_kinds_and_base_width(browser_harness: _BrowserHarness) -> None:
    row = await _render_all_chips(browser_harness)
    measured = await row.locator(".status-cell").evaluate(
        """cell => {
          const style = getComputedStyle(cell);
          const chips = [...cell.children].map(chip => chip.getBoundingClientRect());
          return {
            classes: [...cell.children].map(chip => [...chip.classList]),
            texts: [...cell.children].map(chip => chip.textContent),
            tops: chips.map(chip => chip.top),
            content: chips.reduce((sum, chip) => sum + chip.width, 0)
              + parseFloat(style.columnGap) * (chips.length - 1)
              + parseFloat(style.paddingLeft) + parseFloat(style.paddingRight),
            width: cell.getBoundingClientRect().width,
          };
        }"""
    )
    undefined_kinds = [classes for classes in measured["classes"] if not _STATUS_CHIP_CLASSES.intersection(classes)]
    assert not undefined_kinds
    assert {
        kind for classes in measured["classes"] for kind in _STATUS_CHIP_CLASSES.intersection(classes)
    } == _STATUS_CHIP_CLASSES
    assert measured["texts"] == _STATUS_CHIP_TEXTS
    # pyfltr: allow-comment 行のリンクの読み上げは、表示するチップと同じ文字を同じ順で並べる。
    label = await row.locator(".entry-select").get_attribute("aria-label")
    assert label is not None
    assert label.split("、")[1 : 1 + len(_STATUS_CHIP_TEXTS)] == _STATUS_CHIP_TEXTS
    assert len(set(measured["tops"])) == 1
    assert measured["width"] <= measured["content"] + 1
    source = (pathlib.Path(__file__).parent / "static" / "wi_list_render.js").read_text(encoding="utf-8")
    definition = re.search(r"STATUS_CHIP_KINDS = Object\.freeze\(\{(.*?)\}\);", source, re.DOTALL)
    assert definition is not None
    defined = {name.split()[-1] for name in re.findall(r"'([^']+)'", definition.group(1))}
    assert defined == _STATUS_CHIP_CLASSES


@pytest.mark.asyncio(loop_scope="session")
async def test_owner_is_shown_only_once_in_detail_not_in_list(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    acquired = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=2, hours=3, minutes=5)
    _entry_path(browser_harness.root, "owned.md").write_text(
        _processing("owned.md", "所有者のいる処理中", _owner(_LONG_HOST, acquired)), encoding="utf-8"
    )
    await page.goto(browser_harness.base_url + "/")
    select = page.locator('.entry-select[data-key="owned.md"]')
    row = page.locator(".entry-row").filter(has=select)
    await playwright.async_api.expect(row.locator(".state-badge")).to_have_text("processing")
    await playwright.async_api.expect(row).not_to_contain_text(_LONG_HOST)
    assert _LONG_HOST not in (await select.get_attribute("aria-label") or "")
    await select.click()
    metadata = page.locator("#detail-dialog #detail-metadata")
    await playwright.async_api.expect(metadata.locator("dt").filter(has_text="owner")).to_have_count(1)
    await playwright.async_api.expect(metadata).to_contain_text(
        f"conversation@{_LONG_HOST} owner_status=other_host elapsed=2d3h"
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_legacy_lease_detail_shows_the_owner_summary_once(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    acquired = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=2)
    lease = (
        "lease:\n"
        "  id: bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n"
        "  host: elsewhere\n"
        "  session: s-legacy\n"
        "  delegated: 'false'\n"
        "  process_loop: 'false'\n"
        f"  acquired: '{acquired.isoformat(timespec='seconds')}'\n"
        "  expires: '2099-01-01T00:00:00+00:00'\n"
    )
    _entry_path(browser_harness.root, "legacy.md").write_text(_processing("legacy.md", "旧形式の所有", lease), encoding="utf-8")
    await page.goto(browser_harness.base_url + "/")
    await page.locator('.entry-select[data-key="legacy.md"]').click()
    metadata = page.locator("#detail-dialog #detail-metadata")
    await playwright.async_api.expect(metadata.locator("dt").filter(has_text="owner")).to_have_count(1)
    await playwright.async_api.expect(metadata).to_contain_text("legacy@elsewhere owner_status=other_host elapsed=2h")
    await playwright.async_api.expect(metadata.locator("dt").filter(has_text="lease")).to_have_count(0)
    await playwright.async_api.expect(metadata).not_to_contain_text("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")


@pytest.mark.asyncio(loop_scope="session")
async def test_processing_item_returns_to_inbox_from_detail(browser_harness: _BrowserHarness) -> None:
    """続けないと決めた処理中の項目を、詳細の「inboxへ戻す」から直接戻し、保存でも所有が外れる。  pyfltr: allow-comment"""
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "stuck.md")
    path.write_text(
        _processing("stuck.md", "止まった処理中", _owner("elsewhere", datetime.datetime.now(datetime.UTC))), encoding="utf-8"
    )
    await page.goto(browser_harness.base_url + "/")
    detail = page.locator("#detail-dialog")
    await page.locator('.entry-select[data-key="stuck.md"]').click()
    async with page.expect_request("**/api/entries/return-to-inbox") as request_info:
        await detail.get_by_role("button", name="inboxへ戻す", exact=True).click()
    assert (await request_info.value).post_data_json == {"filenames": ["stuck.md"]}
    await playwright.async_api.expect(detail).to_be_hidden()
    row = page.locator(".entry-row").filter(has=page.locator('.entry-select[data-key="stuck.md"]'))
    await playwright.async_api.expect(row.locator(".state-badge")).to_have_text("inbox")
    await playwright.async_api.expect(row.locator(".owner-badge")).to_have_count(0)
    saved = path.read_text(encoding="utf-8")
    assert "state: inbox" in saved and "owner:" not in saved
