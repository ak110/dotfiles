"""process-loop画面の「伝言を送る」を実ブラウザーで確かめる。  pyfltr: allow-comment

共有の受付は`FakeBox`へ置き換え、実際のprivate-notesと稼働中のprocess-loopへは送らない。
"""

import asyncio
import os
import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk.loop import message_box
from agent_toolkit._atk.serve.browser_process_loop_intervene_test import _steady_status
from agent_toolkit._atk.serve.browser_process_loop_test import _app, _write_orchestrators
from agent_toolkit._atk.serve.process_loop_intervene_test import _Launches, _repos
from agent_toolkit._testing.message_box_support import FakeBox
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _serve,
)

pytestmark = [pytest.mark.browser]


def _prepare(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, box: FakeBox) -> _Launches:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    _steady_status(monkeypatch)
    repos, _first, _second = _repos(tmp_path)
    launches = _Launches(repos)
    launches.install(monkeypatch)
    box.install(monkeypatch)
    return launches


async def _open(page: playwright.async_api.Page, port: int) -> None:
    await page.set_viewport_size({"width": 390, "height": 844})
    await page.goto(f"http://127.0.0.1:{port}/process-loop")
    await page.locator("#process-loop-intervene > summary").click()
    await playwright.async_api.expect(page.locator("#process-loop-intervene-submit")).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_tell_sends_the_request_as_is_and_shows_the_delivery_without_launching(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """「伝言を送る」は会話を起動せず、依頼文をそのまま伝言にし、IDと配達の状態を示して確かめ直せる。  pyfltr: allow-comment"""
    box = FakeBox()
    launches = _prepare(tmp_path, monkeypatch, box)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await _open(page, port)
        # pyfltr: allow-comment 対象リポジトリの選択を「起動」だけが使うことと、2つの操作の違いを押す前に読める。
        await expect(page.locator("#process-loop-intervene-repo-label")).to_have_text("対象リポジトリ（「起動」だけで使う）")
        await expect(page.locator("#process-loop-intervene-modes")).to_have_text(
            "「起動」は介入の会話が記録を調べてから伝えます。「伝言を送る」は会話を起動せず、依頼文をそのまま届けます。"
        )
        await page.locator("#process-loop-intervene-text").fill("PR #365を確認してマージして")
        await page.locator("#process-loop-tell-keep").check()
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-tell-390x844.png")
        await page.locator("#process-loop-tell-submit").click()
        result = page.locator("#process-loop-intervene-result")
        await expect(result).to_contain_text("伝言msg-1-browser-1を送りました。状態: 未配達")
        await expect(result).to_contain_text("解除: atk wi process-loop tell --release msg-1-browser-1")
        await expect(page.locator("#process-loop-intervene-text")).to_have_value("")
        await expect(page.locator("#process-loop-tell-keep")).not_to_be_checked()
        [record] = box.posted
        assert record["text"] == "PR #365を確認してマージして" and record["keep"] is True and "note" not in record
        assert isinstance(record["said_at"], float)
        # pyfltr: allow-comment 送信の直後は、次の操作の「配達を確認」にフォーカスがあり、Enterで照会できる。
        check = result.get_by_role("button", name="配達を確認")
        await expect(check).to_be_focused()
        box.mark = message_box.Mark(message_box.DELIVERED, "supervisor-1", host="euryale", at=1_796_562_000)
        await page.keyboard.press("Enter")
        await expect(result).to_contain_text("配達の印あり（euryaleのスーパーバイザー、")
        await expect(result).to_contain_text("処置は発話で確かめます")
        # pyfltr: allow-comment 照会の後も同じボタンにフォーカスが残り、続けて確かめ直せる。
        await expect(check).to_be_focused()
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-tell-delivered-390x844.png")
        # pyfltr: allow-comment 配達の前に解除・置き換えされた伝言は取り下げと示し、解除の案内を出さない。
        box.mark = message_box.Mark(message_box.WITHDRAWN, "supervisor-1", host="euryale", at=1_796_562_000)
        await check.click()
        await expect(result).to_contain_text("取り下げ（euryaleのスーパーバイザー、")
        await expect(result).not_to_contain_text("解除:")
    assert launches.started == [], "伝言を送る操作は介入の会話を起動しない"


@pytest.mark.asyncio(loop_scope="session")
async def test_a_late_delivery_check_does_not_overwrite_a_newer_result(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1通目の照会の応答が遅れても、後から送った2通目の結果と、その後の起動の結果を書き換えない。  pyfltr: allow-comment"""
    box = FakeBox()
    _prepare(tmp_path, monkeypatch, box)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        held: list[playwright.async_api.Route] = []
        arrived = asyncio.Event()

        async def hold(route: playwright.async_api.Route) -> None:
            held.append(route)
            arrived.set()

        await page.route("**/api/process-loop/tell/msg-1-browser-1", hold)
        await _open(page, port)
        text = page.locator("#process-loop-intervene-text")
        result = page.locator("#process-loop-intervene-result")
        for second in ("launch", "tell"):
            held.clear()
            arrived.clear()
            box.posted.clear()
            await text.fill("1通目")
            await page.locator("#process-loop-tell-submit").click()
            await expect(result).to_contain_text("伝言msg-1-browser-1を送りました")
            await result.get_by_role("button", name="配達を確認").click()
            await asyncio.wait_for(arrived.wait(), 5)
            await text.fill("2通目")
            if second == "tell":
                await page.locator("#process-loop-tell-submit").click()
                expected = "伝言msg-2-browser-1を送りました。状態: 未配達"
            else:
                await page.locator("#process-loop-intervene-submit").click()
                expected = "起動を受け付けました。"
            await expect(result).to_contain_text(expected)
            box.mark = message_box.Mark(message_box.DELIVERED, "supervisor-1", host="euryale", at=1_796_562_000)
            await held[0].continue_()
            await page.wait_for_timeout(300)
            await expect(result).to_contain_text(expected)
            await expect(result).not_to_contain_text("msg-1-browser-1")
            box.mark = None


@pytest.mark.asyncio(loop_scope="session")
async def test_the_reach_warning_stays_after_checking_the_delivery(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """remoteが無い時の届く範囲の注意は、照会で構成が変わったと確かめられないため、照会の後も残る。  pyfltr: allow-comment"""
    box = FakeBox(pushed=False, has_remote=False)
    _prepare(tmp_path, monkeypatch, box)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await _open(page, port)
        await page.locator("#process-loop-intervene-text").fill("レーン2を止めて")
        await page.locator("#process-loop-tell-submit").click()
        result = page.locator("#process-loop-intervene-result")
        warning = "serveのホストのスーパーバイザーにしか届きません"
        await expect(result).to_contain_text(warning)
        await expect(result).to_have_class("notice notice-warning")
        box.mark = message_box.Mark(message_box.DELIVERED, "supervisor-1", host="browser-test", at=1_796_562_000)
        await result.get_by_role("button", name="配達を確認").click()
        await expect(result).to_contain_text("配達の印あり")
        await expect(result).to_contain_text(warning)
        await expect(result).to_have_class("notice notice-warning")


@pytest.mark.parametrize("sent_keep", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_changing_the_keep_box_while_sending_does_not_change_the_sent_message(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, sent_keep: bool
) -> None:
    """応答を待つ間に継続指定を切り替えても、解除の案内は送った継続指定に従い、切り替えた入力は残る。  pyfltr: allow-comment"""
    box = FakeBox()
    _prepare(tmp_path, monkeypatch, box)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        held: list[playwright.async_api.Route] = []
        arrived = asyncio.Event()

        async def hold(route: playwright.async_api.Route) -> None:
            if route.request.method != "POST":
                await route.continue_()
                return
            held.append(route)
            arrived.set()

        await page.route("**/api/process-loop/tell", hold)
        await _open(page, port)
        keep = page.locator("#process-loop-tell-keep")
        await page.locator("#process-loop-intervene-text").fill("レーン2を止めて")
        await keep.set_checked(sent_keep)
        await page.locator("#process-loop-tell-submit").click()
        await asyncio.wait_for(arrived.wait(), 5)
        await keep.set_checked(not sent_keep)
        await held[0].continue_()
        result = page.locator("#process-loop-intervene-result")
        await expect(result).to_contain_text("伝言msg-1-browser-1を送りました")
        [record] = box.posted
        assert record.get("keep", False) is sent_keep, record
        release = "解除: atk wi process-loop tell --release msg-1-browser-1"
        if sent_keep:
            await expect(result).to_contain_text(release)
        else:
            await expect(result).not_to_contain_text(release)
        await expect(keep).to_be_checked(checked=not sent_keep)
        # pyfltr: allow-comment 配達の再照会の後も、解除の案内は送った継続指定に従う。
        box.mark = message_box.Mark(message_box.DELIVERED, "supervisor-1", host="euryale", at=1_796_562_000)
        await result.get_by_role("button", name="配達を確認").click()
        await expect(result).to_contain_text("配達の印あり")
        if sent_keep:
            await expect(result).to_contain_text(release)
        else:
            await expect(result).not_to_contain_text(release)
