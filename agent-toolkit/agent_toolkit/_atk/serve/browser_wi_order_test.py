"""応答を待たずに次へ進んだ時と、別の更新が重なった時に、入力と失敗の知らせが残るかを確かめる。  pyfltr: allow-comment"""

import asyncio
import pathlib
import typing

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture, _BrowserHarness, _wait_connected  # noqa: F401
from agent_toolkit._testing.serve_browser_wi_support import (
    _AGENT_AWI,
    _DETAIL_MUTATION_CASES,
    _FREE_FORM_UWI,
    _entry_path,
    _open_detail_more_if_needed,
    _state_text,
)

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect


class _Held:
    """指定したメソッドの最初の要求を止める。`respond`を省くと、サーバーの応答を得てから止める。  pyfltr: allow-comment"""

    def __init__(self, method: str, respond: dict[str, typing.Any] | None = None) -> None:
        self.method = method
        self.respond = respond
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, route: playwright.async_api.Route) -> None:
        if route.request.method != self.method or self.started.is_set():
            await route.fallback()
            return
        response = None if self.respond is not None else await route.fetch()
        self.started.set()
        await self.release.wait()
        if response is not None:
            await route.fulfill(response=response)
        elif self.respond:
            await route.fulfill(**self.respond)
        else:
            await route.abort("connectionreset")


def _write(harness: _BrowserHarness, filename: str, content: str, state: str = "inbox") -> pathlib.Path:
    path = _entry_path(harness.root, filename)
    path.write_text(_state_text(content, state), encoding="utf-8")
    return path


async def _open(page: playwright.async_api.Page, filename: str) -> playwright.async_api.Locator:
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    detail = page.locator("#detail-dialog")
    await _expect(detail.locator("#detail-filename")).to_have_text(filename)
    return detail


async def _submit(page: playwright.async_api.Page, operation: str) -> str:
    """詳細を開いた項目へ操作を送り、入力した文を返す。  pyfltr: allow-comment"""
    if operation == "priority":
        await _open_detail_more_if_needed(page, "#priority-select")
        await page.locator("#priority-select").select_option("high")
        await page.locator("#priority-button").click()
        return ""
    if operation == "confirm":
        await page.locator("#confirm-report-button").click()
        return ""
    case = _DETAIL_MUTATION_CASES[operation]
    if case.mode_button is not None:
        await _open_detail_more_if_needed(page, case.mode_button)
        await page.locator(case.mode_button).click()
    if case.field is not None:
        await page.locator(case.field[0]).fill(case.field[1])
    await _open_detail_more_if_needed(page, case.submit)
    await page.locator(case.submit).click()
    return case.field[1] if case.field is not None else ""


@pytest.mark.asyncio(loop_scope="session")
async def test_list_reload_after_a_change_does_not_reuse_an_earlier_read(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    _write(harness, "target.md", _FREE_FORM_UWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    await _open(page, "target.md")
    held = _Held("GET")
    await page.route("**/api/entries?*", held)
    # 回答の保存が一覧を読み始めた後に、別の担当が項目を足す。  pyfltr: allow-comment
    await _submit(page, "answer")
    await held.started.wait()
    _write(harness, "added.md", _FREE_FORM_UWI)
    async with page.expect_response("**/api/repos?*") as repositories:
        harness.current_state.publish()
    await (await repositories.value).finished()
    held.release.set()
    await _expect(page.locator('.entry-select[data-key="added.md"]')).to_have_count(1)


@pytest.mark.asyncio(loop_scope="session")
async def test_notice_reload_after_a_change_does_not_reuse_an_earlier_read(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    held = _Held("GET")
    await page.route("**/api/uwi-notices", held)
    _write(harness, "first.md", _FREE_FORM_UWI)
    harness.current_state.publish()
    await held.started.wait()
    await _expect(page.locator('.entry-select[data-key="first.md"]')).to_have_count(1)
    _write(harness, "added.md", _FREE_FORM_UWI)
    harness.current_state.publish()
    await _expect(page.locator('.entry-select[data-key="added.md"]')).to_have_count(1)
    held.release.set()
    await page.evaluate("async () => { window.__wiState = (await import('/static/wi_state.js')).wiState; }")
    await page.wait_for_function("window.__wiState.knownEntryFilenames.has('added.md')", timeout=5000)


@pytest.mark.asyncio(loop_scope="session")
async def test_change_during_opening_is_shown_in_the_detail(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness, "target.md", _AGENT_AWI)
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    held = _Held("GET")
    await page.route("**/api/entries/target.md", held)
    await page.locator('.entry-select[data-key="target.md"]').click()
    await held.started.wait()
    path.write_text(path.read_text(encoding="utf-8").replace("変更操作の対象", "書き換えた題名"), encoding="utf-8")
    harness.current_state.publish()
    await _expect(page.locator(".entry-row").filter(has_text="書き換えた題名")).to_have_count(1)
    held.release.set()
    await _expect(page.locator("#detail-content")).to_contain_text("書き換えた題名")
