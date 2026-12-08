import datetime

import playwright.async_api
import pytest

# pytestがテストの引数名で参照するfixtureを、このモジュールへ登録する。
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _BrowserHarness,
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


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("width", [390, 1280])
async def test_owner_chip_shows_status_and_elapsed_and_truncates_only_the_host(
    browser_harness: _BrowserHarness, width: int
) -> None:
    """所有者のチップは判定と経過を表示テキストに出し、長いホスト名だけを省略して他の行の題名の列を圧迫しない。

    pyfltr: allow-comment
    """
    page = browser_harness.page
    acquired = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=2, hours=3, minutes=5)
    _entry_path(browser_harness.root, "owned-long.md").write_text(
        _processing("owned-long.md", "長いホストの所有", _owner(_LONG_HOST, acquired)), encoding="utf-8"
    )
    _entry_path(browser_harness.root, "owned-short.md").write_text(
        _processing("owned-short.md", "短いホストの所有", _owner("circe", acquired)), encoding="utf-8"
    )
    await page.set_viewport_size({"width": width, "height": 840})
    await page.goto(browser_harness.base_url + "/")
    chips = {}
    for name in ("owned-long.md", "owned-short.md"):
        row = page.locator(".entry-row").filter(has=page.locator(f'.entry-select[data-key="{name}"]'))
        chips[name] = row.locator(".owner-badge")
        await playwright.async_api.expect(chips[name]).to_contain_text("・他ホストが判定・2日3時間")
    await playwright.async_api.expect(chips["owned-short.md"]).to_have_text("会話@circe・他ホストが判定・2日3時間")
    await playwright.async_api.expect(chips["owned-long.md"]).to_have_attribute(
        "title", f"所有者: 会話@{_LONG_HOST}・所有者のホストが判定・着手から2日3時間"
    )
    who = chips["owned-long.md"].locator(".owner-who")
    measured = await who.evaluate(
        "element => ({scroll: element.scrollWidth, client: element.clientWidth, "
        "limit: parseFloat(getComputedStyle(element).maxInlineSize)})"
    )
    assert measured["scroll"] > measured["client"]
    assert measured["client"] <= measured["limit"] + 1
    long_width, short_width = [await chips[name].evaluate("element => element.getBoundingClientRect().width") for name in chips]
    assert long_width - short_width <= measured["limit"]
    assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.asyncio(loop_scope="session")
async def test_status_chips_wrap_instead_of_narrowing_the_title_column(browser_harness: _BrowserHarness) -> None:
    """状態の列のチップが増えても、1280pxで状態の列は上限の幅で折り返し、題名の列の幅を保つ。

    pyfltr: allow-comment
    """
    page = browser_harness.page
    acquired = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=12, hours=23)
    holder = (
        _owner(_LONG_HOST, acquired).replace("kind: conversation", "kind: user")
        + "target_branch: release-candidate-branch\ndepends_on:\n  - missing-prerequisite.md\n"
    )
    _entry_path(browser_harness.root, "owned-many.md").write_text(
        _processing("owned-many.md", "状態のチップが多い処理中の項目の題名", holder), encoding="utf-8"
    )
    await page.set_viewport_size({"width": 1280, "height": 840})
    await page.goto(browser_harness.base_url + "/")
    row = page.locator(".entry-row").filter(has=page.locator('.entry-select[data-key="owned-many.md"]'))
    await playwright.async_api.expect(row.locator(".owner-badge")).to_be_visible()
    measured = await row.evaluate(
        "row => { const status = row.querySelector('.status-cell'); const chips = [...status.children]; "
        "return {title: row.querySelector('.summary-cell').getBoundingClientRect().width, "
        "status: status.getBoundingClientRect().width, limit: parseFloat(getComputedStyle(status).maxInlineSize), "
        "overflow: chips.some(chip => chip.getBoundingClientRect().right > status.getBoundingClientRect().right + 1), "
        "clipped: chips.some(chip => chip.scrollWidth > chip.clientWidth + 1)}; }"
    )
    assert measured["status"] <= measured["limit"] + 1
    assert not measured["overflow"]
    assert not measured["clipped"]
    assert measured["title"] >= 300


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
    await playwright.async_api.expect(metadata).to_contain_text("旧版の着手@elsewhere・所有者のホストが判定・着手から2時間")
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
