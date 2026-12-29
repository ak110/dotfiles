import asyncio
import pathlib
import subprocess
import threading
from typing import Any

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import runtime, state, wi_operations
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.screen_order import counted_reads
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _browser_fixture,
    _BrowserHarness,
    _BrowserOperations,
    _CountedRoute,
    _observe_screen_requests,
    _open_filters,
    _pause_clock,
    _serve,
    _step_read_retry,
    _wait_read_retry,
    _wait_screen_requests_consumed,
    _wait_wi_initial_load,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import (
    _entry_path,
    _open_detail_more_if_needed,
)
from agent_toolkit._testing.wi_sync_workers import _sync_workers as _sync_workers

pytestmark = [
    pytest.mark.browser,
]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_notice_closed_during_sync_does_not_lose_focus(
    browser_harness: _BrowserHarness,
) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    refresh_button = page.locator("#refresh-button")
    close_button = page.get_by_role("button", name="操作通知を閉じる")

    sync_started = asyncio.Event()
    release_sync = asyncio.Event()

    async def delay_sync(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        sync_started.set()
        await release_sync.wait()
        await route.fulfill(response=response)

    await page.route("**/api/sync", delay_sync)
    await refresh_button.click()
    try:
        await sync_started.wait()
        await playwright.async_api.expect(refresh_button).to_be_disabled()

        await page.locator('.entry-select[data-key="awi.md"]').click()
        await _open_detail_more_if_needed(page, "#delete-button")
        await page.locator("#detail-dialog").get_by_role("button", name="削除", exact=True).click()
        await page.locator("#delete-submit-button").click()
        await playwright.async_api.expect(page.locator("#operation-notice")).to_contain_text("削除しました。")
        await playwright.async_api.expect(page.locator('.entry-select[data-key="awi.md"]')).to_have_count(0)

        await close_button.focus()
        await close_button.click()
        await playwright.async_api.expect(page.locator("#operation-notice")).to_be_hidden()
        await playwright.async_api.expect(refresh_button).to_be_disabled()
        await playwright.async_api.expect(page.locator("main :focus")).to_have_count(1)
    finally:
        release_sync.set()
    await playwright.async_api.expect(refresh_button).to_be_enabled()
    await playwright.async_api.expect(page.locator("main :focus")).to_have_count(1)
    await page.unroute("**/api/sync", delay_sync)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_sync_failure_is_reported_after_the_list_conditions_changed(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    rows = page.locator("#entry-list .entry-select")
    await rows.first.wait_for(state="visible")
    started, release = asyncio.Event(), asyncio.Event()

    async def fail_sync(route: playwright.async_api.Route) -> None:
        started.set()
        await release.wait()
        await route.fulfill(status=500, json={"error": "同期先の失敗"})

    await page.route("**/api/sync", fail_sync)
    await page.locator("#refresh-button").click()
    try:
        await started.wait()
        await page.locator("#search-input").fill("編集対象")
        await playwright.async_api.expect(rows).to_have_count(1)
    finally:
        release.set()
    await playwright.async_api.expect(page.locator("#operation-notice")).to_contain_text("同期先の失敗")


@pytest.mark.asyncio(loop_scope="session")
async def test_manual_sync_git_failure_shows_check_and_retry_actions(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = browser_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator('.entry-select[data-key="awi.md"]').wait_for(state="visible")

    def fail_sync() -> bool:
        raise subprocess.CalledProcessError(1, ["git", "pull"])

    monkeypatch.setattr(harness.operations, "sync", fail_sync)
    await page.get_by_role("button", name="今すぐ同期", exact=True).click()

    message = page.get_by_role("alert").filter(has_text="Git同期に失敗しました")
    await playwright.async_api.expect(message).to_be_visible()
    await playwright.async_api.expect(message).to_have_text(
        f"Git同期に失敗しました。次の操作: browser-testで`git -C {harness.root.resolve()} status`を実行して原因を直し、"
        "WI画面の「今すぐ同期」を押す"
    )
    await playwright.async_api.expect(page.locator('.entry-select[data-key="awi.md"]')).to_be_visible()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_sync_failure_is_recognized_whatever_its_text(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page

    async def fail(route: playwright.async_api.Route) -> None:
        await route.fulfill(status=500, json={"error": "保存先とやり取りできません", "code": "git_sync_failed"})

    await page.route("**/api/sync", fail)
    await page.goto(browser_harness.base_url + "/")
    await page.locator('.entry-select[data-key="awi.md"]').wait_for(state="visible")
    await page.get_by_role("button", name="今すぐ同期", exact=True).click()
    message = page.get_by_role("alert").filter(has_text="保存先とやり取りできません")
    await playwright.async_api.expect(message).to_be_visible()
    await playwright.async_api.expect(message).not_to_contain_text("Git同期に失敗しました。")


@pytest.mark.asyncio(loop_scope="session")
async def test_invalid_state_warning_shows_saved_path_and_fix_action(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    path = _entry_path(harness.root, "bad-state.md")
    path.write_text("---\nstate: bogus\ntype: awi\ntarget_repo: example/repo\n---\n\n本文\n", encoding="utf-8")
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")

    summary = page.get_by_role("alert").locator("summary")
    await playwright.async_api.expect(summary).to_contain_text("一覧から除外したファイルの警告: 2件")
    warning = page.locator("#list-warning > div").filter(has_text="bad-state.md")
    await playwright.async_api.expect(warning).to_be_hidden()
    await summary.click()
    await playwright.async_api.expect(warning).to_be_visible()
    details = await page.locator("#list-warning").inner_text()
    assert details.count(str(path)) == 1
    assert details.count(str(_entry_path(harness.root, "invalid.md"))) == 1
    assert "一覧から除外したファイル" not in details
    await playwright.async_api.expect(warning).to_contain_text("stateが不正", use_inner_text=True)
    await playwright.async_api.expect(warning).to_contain_text("次の操作: ", use_inner_text=True)
    await playwright.async_api.expect(warning).to_contain_text("のいずれかへ修正する", use_inner_text=True)
    await playwright.async_api.expect(page.locator('.entry-select[data-key="bad-state.md"]')).to_have_count(0)

    async with page.expect_response(lambda response: "/api/entries?" in response.url):
        harness.current_state.publish()
    await playwright.async_api.expect(page.locator("#list-warning-details")).to_have_attribute("open", "")
    await playwright.async_api.expect(warning).to_be_visible()
    await summary.click()
    await playwright.async_api.expect(warning).to_be_hidden()
    async with page.expect_response(lambda response: "/api/entries?" in response.url):
        harness.current_state.publish()
    await playwright.async_api.expect(page.locator("#list-warning-details")).not_to_have_attribute("open", "")
    await playwright.async_api.expect(summary).to_contain_text("2件")
    await playwright.async_api.expect(summary).to_be_focused()
    path.unlink()
    _entry_path(harness.root, "invalid.md").unlink()
    harness.current_state.publish()
    await playwright.async_api.expect(page.locator("#list-warning-box")).to_be_hidden()
    await playwright.async_api.expect(page.locator("#entry-list .entry-select").first).to_be_focused()


@pytest.mark.asyncio(loop_scope="session")
async def test_background_sync_failure_recovers_the_list_in_browser(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    entry = page.locator('.entry-select[data-key="awi.md"]')
    await entry.wait_for(state="visible")
    harness.current_state.publish("sync-error")
    status = page.locator("#update-status")
    await playwright.async_api.expect(status).to_contain_text("WIを同期できません。")
    await playwright.async_api.expect(status).to_be_visible()
    await playwright.async_api.expect(entry).to_be_visible()
    await entry.click()
    detail = page.locator("#detail-content")
    await playwright.async_api.expect(detail).to_be_visible()
    source = _entry_path(harness.root, "awi.md")
    next_entry = _entry_path(harness.root, "after-outage.md")
    original = source.read_text(encoding="utf-8")
    source.write_text(original + "\n回線復旧後の本文\n", encoding="utf-8")
    next_entry.write_text(original, encoding="utf-8")
    harness.current_state.publish("sync-ok")
    await playwright.async_api.expect(status).to_be_hidden()
    harness.current_state.publish()
    await playwright.async_api.expect(detail).to_contain_text("回線復旧後の本文")
    await playwright.async_api.expect(page.locator('.entry-select[data-key="after-outage.md"]')).to_have_count(1)


class _GitSyncOperations(_BrowserOperations):
    def background_sync(self, stop: threading.Event, *, archive: bool = False) -> bool | None:
        return wi_operations.Operations.background_sync(self, stop, archive=archive)


@pytest.mark.usefixtures("own_process_tree", "sync_workers")
@pytest.mark.asyncio(loop_scope="session")
async def test_git_sync_recovers_open_wi_without_manual_refresh(
    browser: playwright.async_api.Browser,
    tmp_path: pathlib.Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    git_area = tmp_path_factory.mktemp("wi-sync-peer")
    remote = git_repository.init_bare_repository(git_area / "remote.git")
    git_repository.init_repository(tmp_path, initial_branch="main", origin=str(remote))
    first, second = "20261001-100000-001.md", "20261001-100000-002.md"
    initial = "---\nstate: inbox\ntype: awi\ntarget_repo: example/repo\n---\n\n同期前の本文\n"
    _entry_path(tmp_path, first).write_text(initial, encoding="utf-8")
    git_repository.run_git(tmp_path, "add", "--", "2026/10")
    git_repository.run_git(tmp_path, "commit", "-m", "同期前")
    git_repository.run_git(tmp_path, "push", "-u", "origin", "main")
    peer = git_area / "peer"
    git_repository.run_git(git_area, "clone", str(remote), str(peer))
    _entry_path(peer, first).write_text(initial.replace("同期前の本文", "回線復旧後の本文"), encoding="utf-8")
    _entry_path(peer, second).write_text(initial.replace("同期前の本文", "回線復旧後に追加した本文"), encoding="utf-8")
    changed = git_repository.commit_all(peer, "回線復旧後に取得する差分")
    git_repository.run_git(peer, "push")

    page_ready, link_restored, ending, stopped = (threading.Event() for _ in range(4))
    syncing_at_the_end = git_area / "syncing-at-the-end"
    failures: list[int] = []
    git_run = background_sync.git.run

    def intermittent_query(args: list[str], *positional: Any, **kwargs: Any) -> Any:
        if args[0] == "ls-remote":
            assert page_ready.wait()
            if len(failures) < 2:
                failures.append(128)
                raise subprocess.CalledProcessError(128, args, stderr="Connection reset by peer")
            assert link_restored.wait()
        if args[0] == "ls-remote" and ending.is_set():
            held = ["-c", f"alias.hold=!touch '{syncing_at_the_end}'; exec sleep 60", "hold"]
            try:
                return git_run(held, *positional, **kwargs)
            finally:
                stopped.set()
        return git_run(args, *positional, **kwargs)

    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path))
    monkeypatch.setattr(background_sync.git, "run", intermittent_query)
    monkeypatch.setattr(runtime, "_BACKGROUND_SYNC_INTERVAL_SECONDS", 0.5)
    monkeypatch.setattr(runtime, "_SYNC_RETRY_INTERVAL_SECONDS", 0.1)
    async with state.ServeState(tmp_path) as current_state:
        app = _browser_app(tmp_path, tmp_path / "plans", current_state=current_state, operations=_GitSyncOperations(tmp_path))
        async with _serve(app, browser) as (_context, page, port):
            try:
                await page.goto(f"http://127.0.0.1:{port}/")
                await page.locator(f'.entry-select[data-key="{first}"]').click()
                await playwright.async_api.expect(page.locator("#detail-content")).to_contain_text("同期前の本文")
                page_ready.set()
                await playwright.async_api.expect(page.locator("#update-status")).to_contain_text("WIを同期できません。")
                assert failures
                assert git_repository.git_output(tmp_path, "rev-parse", "HEAD") != changed
                link_restored.set()
                await playwright.async_api.expect(page.locator("#update-status")).to_be_hidden()
                await playwright.async_api.expect(page.locator("#detail-content")).to_contain_text("回線復旧後の本文")
                await playwright.async_api.expect(page.locator(f'.entry-select[data-key="{second}"]')).to_be_visible()
                assert git_repository.git_output(tmp_path, "rev-parse", "HEAD") == changed
                ending.set()
                async with asyncio.timeout(30):
                    while not syncing_at_the_end.exists():
                        await asyncio.sleep(0.05)
            finally:
                page_ready.set()
                link_restored.set()
    # サービスの終わりは同期のスレッドを待たない。残したスレッドは、次の試験の隔離で失敗する。 pyfltr: allow-comment(判断の理由)
    assert await asyncio.to_thread(stopped.wait, 30)


@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_warnings_identify_storage_state_and_file(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    page = harness.page
    notes_root = harness.root.parent
    (_entry_path(notes_root, "invalid-additional.md")).write_bytes(b"\xff")
    await page.goto(harness.base_url + "/?status=all")
    await _open_filters(page)
    await page.locator("#state-filter").select_option("all")
    warnings = page.locator("#list-warning")
    await playwright.async_api.expect(warnings).to_contain_text("invalid.md")
    await playwright.async_api.expect(warnings).to_contain_text("invalid-additional.md")
    await playwright.async_api.expect(warnings).to_contain_text(f"WI / browser-test / {notes_root}")


@routed_responses
@pytest.mark.cpu_limit(
    1.5,
    reason=(
        "API取得失敗の理由を保ち、通知自身が保存先と一覧操作を示す。実ブラウザーの観測とトレース回収が必要（CPU最大実測0.553秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_list_failure_names_server_and_operation(screen_harness: _ScreenHarness) -> None:
    harness = screen_harness
    page = harness.page
    failing = _CountedRoute(lambda route: route.fulfill(status=503, json={"error": "同じ取得失敗"}))
    await page.route("**/api/entries?*", failing)
    await page.goto(harness.base_url + "/")
    await _wait_read_retry(lambda: failing.count)
    notice = page.locator("#update-status")
    await playwright.async_api.expect(notice).to_contain_text("WI一覧を取得できません。")
    await playwright.async_api.expect(notice).to_contain_text("browser-testで「atk serve」が動いているか確かめてください。")


@counted_reads
@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_detail_retry_preserves_unsaved_input(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await _observe_screen_requests(page)
    await page.goto(browser_harness.base_url + "/")
    await _wait_wi_initial_load(page)
    await page.locator('.entry-select[data-key="awi.md"]').click()
    detail = page.locator("#detail-dialog")
    await detail.get_by_role("button", name="編集", exact=True).click()
    field = detail.locator("#edit-content")
    await field.fill("編集途中の本文")
    await page.evaluate("""() => {
        const alert = document.getElementById("detail-alert");
        alert.hidden = false;
        alert.textContent = "既存の保存結果";
    }""")
    attempts = 0

    async def fail_twice(route: playwright.async_api.Route) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            await route.fulfill(status=503, json={"error": "一時失敗"})
        else:
            await route.continue_()

    await page.route("**/api/entries/awi.md", fail_twice)
    await _pause_clock(page)
    browser_harness.current_state.publish()
    notice = detail.locator("#update-status")
    expect = playwright.async_api.expect
    await expect(notice).to_be_hidden()
    await _step_read_retry(page, lambda: attempts)
    await expect(notice).to_contain_text("WIの詳細を取得できません。")
    assert attempts == 2
    await expect(field).to_have_value("編集途中の本文")
    await notice.get_by_role("button", name="再取得").press("Enter")
    await page.clock.run_for(100)
    await expect(notice).to_be_hidden()
    await expect(field).to_be_focused()
    await expect(detail.locator("#detail-alert")).to_have_text("既存の保存結果")
    assert attempts == 3
    await expect(field).to_have_value("編集途中の本文")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_shared_failure_notice_has_one_sentence_and_one_action(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    failing = [_CountedRoute(lambda route: route.fulfill(status=503)) for _ in range(2)]
    for endpoint, route in zip(("entries?*", "branches"), failing, strict=True):
        await page.route(f"**/api/{endpoint}", route)
    await page.goto(screen_harness.base_url + "/")
    await _wait_read_retry(*(lambda route=route: route.count for route in failing))
    notice = page.locator("#update-status")
    await playwright.async_api.expect(notice.get_by_role("status")).to_have_text("一部の情報を更新できません。")
    await playwright.async_api.expect(notice.get_by_role("button", name="再取得")).to_have_count(1)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_normal_detail_deleted_after_retry_clears_common_notice(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await _observe_screen_requests(page)
    await page.goto(browser_harness.base_url + "/")
    # 遅れた購読の読み直しが重なると、再取得がその完了を待つ。 pyfltr: allow-comment(判断の理由)
    await _wait_wi_initial_load(page)
    await page.locator('.entry-select[data-key="awi.md"]').click()
    attempts = 0

    async def fail_then_missing(route: playwright.async_api.Route) -> None:
        nonlocal attempts
        attempts += 1
        await route.fulfill(status=503 if attempts <= 2 else 404)

    await page.route("**/api/entries/awi.md", fail_then_missing)
    await _pause_clock(page)
    browser_harness.current_state.publish()
    notice = page.locator("#update-status")
    expect = playwright.async_api.expect
    await _step_read_retry(page, lambda: attempts)
    await expect(notice).to_contain_text("WIの詳細を取得できません。")
    await notice.get_by_role("button", name="再取得").click()
    await page.clock.run_for(100)
    await expect(notice).to_be_hidden()
    await expect(page.locator("#detail-dialog")).to_be_hidden()
    await expect(page.locator("#operation-notice")).to_contain_text("削除されたため")
    assert attempts == 3


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_finished_sync_leaves_focus_where_the_user_moved_it(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    await page.goto(browser_harness.base_url + "/")
    row = page.locator('.entry-select[data-key="awi.md"]')
    await row.wait_for(state="visible")
    refresh, notice = page.locator("#refresh-button"), page.locator("#operation-notice")
    close = page.get_by_role("button", name="操作通知を閉じる")
    started: asyncio.Queue[None] = asyncio.Queue()
    release = asyncio.Event()
    syncs = 0

    async def hold_sync(route: playwright.async_api.Route) -> None:
        nonlocal syncs
        syncs += 1
        started.put_nowait(None)
        await release.wait()
        await route.continue_()

    async def show_failure() -> None:
        await row.click()
        await expect(notice).to_contain_text("本文を読めません")

    await page.route("**/api/sync", hold_sync)
    await page.route("**/api/entries/awi.md", lambda route: route.fulfill(status=403, json={"error": "本文を読めません"}))
    try:
        await refresh.click()
        await started.get()
        await refresh.press("Enter")
        await show_failure()
        await close.click()
        await expect(notice).to_be_hidden()
        await expect(row).to_be_focused()
        await show_failure()
        await close.focus()
        release.set()
        await expect(refresh).to_be_enabled()
        await expect(close).to_be_focused()
        await expect(notice).to_contain_text("本文を読めません")
        assert syncs == 1

        release.clear()
        await close.click()
        await refresh.click()
        await started.get()
        await show_failure()
        await close.click()
        await page.locator("#search-input").focus()
        release.set()
        await expect(refresh).to_be_enabled()
        await expect(page.locator("#search-input")).to_be_focused()
        await expect(notice).to_be_hidden()
    finally:
        release.set()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_refused_notice_lookup_is_reported_only_while_opening(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    expect = playwright.async_api.expect
    refused = _CountedRoute(lambda route: route.fulfill(status=403, json={"error": "通知の対象を読めません"}))
    await page.route("**/api/uwi-notices", refused)
    await _observe_screen_requests(page, "/api/uwi-notices")
    await page.goto(harness.base_url + "/")
    notice = page.locator("#operation-notice")
    await expect(notice).to_contain_text("通知の対象を読めません")
    await page.get_by_role("button", name="操作通知を閉じる").click()
    await expect(notice).to_be_hidden()
    before = refused.count
    _entry_path(harness.root, "added.md").write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n外部で追加した項目\n", encoding="utf-8"
    )
    harness.current_state.publish()
    await page.locator('.entry-select[data-key="added.md"]').wait_for(state="visible")
    await _wait_read_retry(lambda: refused.count, count=before + 1)
    await _wait_screen_requests_consumed(page, ("wi",))
    await expect(notice).to_be_hidden()
