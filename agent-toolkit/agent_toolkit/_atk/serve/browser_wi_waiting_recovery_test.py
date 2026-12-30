import asyncio

import playwright.async_api
import pytest

from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.screen_order import counted_reads
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _observe_screen_requests,
    _open_filters,
    _pause_clock,
    _step_read_retry,
    _wait_connected,
    _wait_read_retry,
    _wait_wi_initial_load,
)
from agent_toolkit._testing.serve_browser_transport import (
    SEND_ATTEMPTS,
    lose_answers,
    routed_responses,
    server_started_long_ago,
    wait_for_resend,
    wait_out_resends,
)
from agent_toolkit._testing.serve_browser_wi_support import (
    _allow_asking,
    _hold_asking,
    _question,
    _wait_for_asked_answer,
)

pytestmark = [pytest.mark.browser]


@routed_responses
@pytest.mark.lasting_failures
@pytest.mark.parametrize("operation", ["sync", "search", "usage"])
@pytest.mark.asyncio(loop_scope="session")
async def test_operation_failure_does_not_wait_for_the_retried_read(browser_harness: _BrowserHarness, operation: str) -> None:
    harness, page = browser_harness, browser_harness.page
    expect = playwright.async_api.expect
    reads = 0

    async def fail(route: playwright.async_api.Route) -> None:
        nonlocal reads
        reads += route.request.method == "GET"
        await route.fulfill(status=503, json={"error": "一時的な失敗"})

    await page.goto(f"{harness.base_url}/{'usage' if operation == 'usage' else ''}")
    await _wait_connected(page)
    for url in ("**/api/entries?*", "**/api/sync", "**/api/usage", "**/api/usage/refresh"):
        await page.route(url, fail)
    await page.evaluate("document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'usage', host: ''}}))")
    harness.current_state.publish()
    await _wait_read_retry(lambda: reads)
    if operation == "sync":
        await page.get_by_role("button", name="今すぐ同期", exact=True).click()
        await expect(page.get_by_role("alert").filter(has_text="Git同期に失敗しました")).to_be_visible()
    elif operation == "search":
        await page.locator("#search-input").fill("探す語")
        await expect(page.locator("#update-status")).to_contain_text("WI一覧を取得できません")
    else:
        await page.locator("#usage-refresh").click()
        await expect(page.locator("#update-status")).to_contain_text("利用枠を取得できません")


@routed_responses
@pytest.mark.parametrize("ending", ["failed", "closed"])
@pytest.mark.asyncio(loop_scope="session")
async def test_list_failure_recovers_after_an_unfinished_move(browser_harness: _BrowserHarness, ending: str) -> None:
    harness, page = browser_harness, browser_harness.page
    first = _question(harness.root, "20200101-000000-001.md")
    second = _question(harness.root, "20200101-000000-002.md")
    expect = playwright.async_api.expect
    warning = page.locator("#update-status")
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{first.name}"]').click()
    list_reads = detail_reads = 0
    moving, release = asyncio.Event(), asyncio.Event()

    async def fail_list(route: playwright.async_api.Route) -> None:
        nonlocal list_reads
        list_reads += 1
        if moving.is_set():
            await route.continue_()
        else:
            await route.fulfill(status=503, json={"error": "一時的な失敗"})

    async def hold_detail(route: playwright.async_api.Route) -> None:
        nonlocal detail_reads
        detail_reads += 1
        if ending == "closed":
            await release.wait()
        await route.fulfill(status=503, json={"error": "一時的な失敗"})

    await page.route("**/api/entries?*", fail_list)
    await page.route(f"**/api/entries/{second.name}", hold_detail)
    third = _question(harness.root, "20200101-000000-003.md")
    harness.current_state.publish()
    await _wait_read_retry(lambda: list_reads)
    await expect(warning).to_contain_text("WI一覧を取得できません")
    moving.set()
    await page.locator("#waiting-next-button").click()
    await _wait_read_retry(lambda: detail_reads, count=1)
    if ending == "closed":
        await page.locator("#detail-close-button").click()
        release.set()
    await _wait_read_retry(lambda: detail_reads)
    if ending == "failed":
        await expect(page.locator("#detail-alert")).to_contain_text("次へ移れませんでした")
        await page.locator("#detail-close-button").click()
    await expect(page.locator(f'.entry-select[data-key="{third.name}"]')).to_be_visible()
    await expect(warning).to_be_hidden()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_save_failure_and_external_change_keep_current_input(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    first = _question(harness.root, "20200101-000000-001.md")
    second = _question(harness.root, "20200101-000000-002.md")
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await playwright.async_api.expect(page.locator(".entry-select").first).to_have_attribute("data-key", first.name)
    await page.locator(".entry-select").first.click()
    await page.get_by_role("textbox", name="質問への回答", exact=True).fill("入力中の回答")

    async def fail_save(route: playwright.async_api.Route) -> None:
        await route.fulfill(status=409, json={"code": "edit_conflict", "error": "外部更新"})

    await page.route("**/api/entries/answer", fail_save)
    await page.locator("#save-answer-button").click()
    await playwright.async_api.expect(page.locator("#detail-alert")).to_contain_text(
        "まだ処理していません。もう一度操作してください。"
    )
    await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(first.name)
    await playwright.async_api.expect(page.locator("#answer-input")).to_have_value("入力中の回答")
    await page.unroute("**/api/entries/answer", fail_save)
    first.unlink()
    harness.current_state.publish("changed")
    await playwright.async_api.expect(page.locator("#detail-alert")).to_contain_text("削除されました")
    await playwright.async_api.expect(page.locator("#answer-input")).to_have_value("入力中の回答")
    await page.locator("#waiting-next-button").click()
    await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(second.name)
    await playwright.async_api.expect(page.locator("#answer-input")).to_have_value("")
    assert harness.operations.answer_calls == 0


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_initial_loading_finishing_during_answer_keeps_waiting_navigation(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    first = _question(harness.root, "20200101-000000-001.md")
    second = _question(harness.root, "20200101-000000-002.md")
    page = harness.page
    initial_started, initial_release = asyncio.Event(), asyncio.Event()
    answer_started, answer_release = asyncio.Event(), asyncio.Event()

    async def hold_initial(route: playwright.async_api.Route) -> None:
        initial_started.set()
        await initial_release.wait()
        await route.continue_()

    async def hold_answer(route: playwright.async_api.Route) -> None:
        answer_started.set()
        await answer_release.wait()
        await route.continue_()

    await page.route("**/api/uwi-notices", hold_initial)
    await page.route("**/api/entries/answer", hold_answer)
    try:
        await page.goto(harness.base_url + "/")
        await initial_started.wait()
        await page.get_by_role("radio", name="判断待ち", exact=True).check()
        await playwright.async_api.expect(page.locator(".entry-select").first).to_have_attribute("data-key", first.name)
        await page.locator(".entry-select").first.click()
        await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(first.name)
        await page.get_by_role("button", name="はい", exact=True).click()
        await page.locator("#save-answer-button").click()
        await answer_started.wait()
        initial_release.set()
        await _wait_connected(page)
        answer_release.set()
        await playwright.async_api.expect(page.locator("#detail-announcement")).to_contain_text("回答しました")
        await page.locator("#waiting-next-button").click()
        await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(second.name)
        assert harness.operations.answer_calls == 1
        assert first.read_text(encoding="utf-8").endswith("はい\n")
    finally:
        initial_release.set()
        answer_release.set()


@counted_reads
@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_deleted_after_retry_clears_common_notice(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    first = _question(harness.root, "20200101-000000-001.md")
    _question(harness.root, "20200101-000000-002.md")
    page = harness.page
    await _observe_screen_requests(page)
    await page.goto(harness.base_url + "/")
    # 遅れた購読の読み直しが重なると、再取得がその完了を待つ。 pyfltr: allow-comment(判断の理由)
    await _wait_wi_initial_load(page)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await playwright.async_api.expect(page.locator(".entry-select").first).to_have_attribute("data-key", first.name)
    await page.locator(".entry-select").first.click()
    await page.locator("#answer-input").fill("入力中の回答")
    attempts = 0

    async def fail_then_missing(route: playwright.async_api.Route) -> None:
        nonlocal attempts
        attempts += 1
        await route.fulfill(status=503 if attempts <= 2 else 404)

    await page.route(f"**/api/entries/{first.name}", fail_then_missing)
    await _pause_clock(page)
    harness.current_state.publish("changed")
    notice = page.locator("#update-status")
    expect = playwright.async_api.expect
    await _step_read_retry(page, lambda: attempts)
    await expect(notice).to_contain_text("WIの詳細を取得できません。")
    await notice.get_by_role("button", name="再取得").click()
    await page.clock.run_for(100)
    await expect(page.locator("#detail-alert")).to_contain_text("削除されました")
    await expect(notice).to_be_hidden()
    await expect(page.locator("#answer-input")).to_have_value("入力中の回答")
    await expect(page.locator("#waiting-next-button")).to_be_enabled()
    assert attempts == 3


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("lookup_without_retry", [False, True], ids=["recent-retry", "old-reference"])
async def test_waiting_save_response_lost_keeps_confirmation_in_reach(
    browser_harness: _BrowserHarness, lookup_without_retry: bool
) -> None:
    harness = browser_harness
    name = "20200101-010000-001.md" if lookup_without_retry else "20261128-010000-001.md"
    path = _question(harness.root, name)
    page = harness.page
    await _observe_screen_requests(page)
    await page.clock.install()
    await page.goto(harness.base_url + "/")
    await _wait_wi_initial_load(page)
    if lookup_without_retry:
        await page.get_by_role("radio", name="条件検索", exact=True).check()
        await _open_filters(page)
        await page.locator("#period-filter").select_option("2w")
        await page.locator("#answer-filter").select_option("no")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{name}"]').click()
    await page.get_by_role("button", name="はい", exact=True).click()
    sent = await lose_answers(page, "**/api/entries/answer", SEND_ATTEMPTS)
    await _hold_asking(page)
    submit = page.locator("#save-answer-button")
    await submit.click()
    alert = page.locator("#detail-alert")
    expect = playwright.async_api.expect
    await wait_out_resends(page, alert, "入力は残っています。もう一度押す")
    await expect(page.locator("#answer-input")).to_have_value("はい")
    saved = path.read_text(encoding="utf-8")
    assert saved.endswith("はい\n")
    if lookup_without_retry:
        link = alert.get_by_role("link", name=name, exact=True)
        await expect(link).to_have_attribute("href", f"/?filename={name}")
        await link.press("Enter")
        reference = page.locator(".wi-reference-dialog[open]")
        await expect(reference.get_by_text("はい", exact=True)).to_be_visible()
        await reference.get_by_role("button", name="閉じる", exact=True).click()
        await expect(link).to_be_focused()
        await expect(page.locator("#answer-input")).to_have_value("はい")
        await page.keyboard.press("Escape")
        await expect(page.locator("#detail-dialog")).to_be_hidden()
        await page.get_by_role("radio", name="条件検索", exact=True).check()
        await expect(page.locator("#period-filter")).to_have_value("2w")
        await expect(page.locator("#answer-filter")).to_have_value("no")
    else:
        await submit.click()
        await expect(page.locator("#detail-announcement")).to_contain_text("回答しました")
        assert len(sent) == SEND_ATTEMPTS + 1 and len(set(sent)) == 1
        await expect(alert).to_be_hidden()
        await expect(page.locator("#detail-filename")).to_have_text(name)

    assert path.read_text(encoding="utf-8") == saved


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("gives_up", [False, True], ids=["resend", "update"])
async def test_waiting_lost_response_preserves_external_conflict(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch, gives_up: bool
) -> None:
    server_started_long_ago(monkeypatch)
    harness = browser_harness
    path = _question(harness.root, "20200101-010000-001.md")
    _question(harness.root, "20200101-010000-002.md")
    page = harness.page
    await page.clock.install()
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{path.name}"]').click()
    expect = playwright.async_api.expect
    await _wait_connected(page)
    await page.get_by_role("button", name="はい", exact=True).click()
    submit, alert = page.locator("#save-answer-button"), page.locator("#detail-alert")
    before = path.read_text(encoding="utf-8")

    async def answer_elsewhere() -> None:
        path.write_text(before + "いいえ\n", encoding="utf-8")

    count = SEND_ATTEMPTS if gives_up else 1
    sent = await lose_answers(page, "**/api/entries/answer", count, handled=False, before_loss=answer_elsewhere)
    await submit.click()
    if gives_up:
        await _wait_for_asked_answer(harness, alert, "今の内容を確かめ、反映されていなければ")
        assert len(sent) == SEND_ATTEMPTS
        await submit.click()
    else:
        await wait_for_resend(sent)
    await expect(alert).to_contain_text("他プロセスが対象を変更しました")
    await expect(page.locator("#answer-input")).to_have_value("はい")
    await expect(page.locator("#detail-filename")).to_have_text(path.name)
    assert len(set(sent)) == 1
    assert path.read_text(encoding="utf-8").endswith("いいえ\n")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_save_response_lost_keeps_the_reference_open_when_an_update_arrives(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    path = _question(harness.root, "20200101-010000-001.md")
    page = harness.page
    expect = playwright.async_api.expect
    await page.clock.install()
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{path.name}"]').click()
    await _wait_connected(page)
    await page.get_by_role("button", name="はい", exact=True).click()
    await lose_answers(page, "**/api/entries/answer", SEND_ATTEMPTS)
    await _hold_asking(page)
    await page.locator("#save-answer-button").click()
    alert = page.locator("#detail-alert")
    await wait_out_resends(page, alert, "確かめられません")
    reference = page.locator(".wi-reference-dialog[open]")
    await alert.get_by_role("link", name=path.name, exact=True).press("Enter")
    await expect(reference.get_by_text("はい", exact=True)).to_be_visible()
    await _allow_asking(page)
    harness.current_state.publish()
    await expect(reference).to_be_visible()
    await reference.get_by_role("button", name="閉じる", exact=True).click()
    await expect(reference).to_have_count(0)
    assert await page.evaluate("document.getElementById('detail-dialog').contains(document.activeElement)")
    await expect(page.locator("#detail-filename")).to_have_text(path.name)
    await expect(page.locator("#detail-announcement")).to_contain_text("回答しました")
    await expect(alert).to_be_hidden()
    assert path.read_text(encoding="utf-8").endswith("はい\n")


@pytest.mark.asyncio(loop_scope="session")
async def test_question_changed_elsewhere_keeps_the_typed_answer_until_moving_on(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    answered, closed, deleted, last = [_question(harness.root, f"20200101-000000-00{index}.md") for index in range(1, 5)]
    expect = playwright.async_api.expect
    detail, answer = page.locator("#detail-dialog"), page.locator("#answer-input")
    alert, following = page.locator("#detail-alert"), page.locator("#waiting-next-button")
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{answered.name}"]').click()
    for path, typed in ((answered, "編集中"), (closed, "編集中"), (deleted, "")):
        await expect(detail.locator("#detail-filename")).to_have_text(path.name)
        await answer.fill(typed)
        text = path.read_text(encoding="utf-8")
        if path == answered:
            path.write_text(text + "ほかの回答\n", encoding="utf-8")
        elif path == closed:
            path.write_text(text.replace("state: hold", "state: adopted"), encoding="utf-8")
        else:
            path.unlink()
        harness.current_state.publish()
        await expect(alert).to_contain_text("削除されました" if path == deleted else "外部で項目が更新されました")
        await expect(detail.locator("#detail-filename")).to_have_text(path.name)
        await expect(detail.locator("#detail-content")).to_contain_text("この方針で進めてよいか？")
        await expect(answer).to_be_visible()
        await expect(answer).to_have_value(typed)
        await expect(page.locator("#save-answer-button")).to_be_disabled()
        await expect(following).to_be_enabled()
        await following.click()
    await expect(detail.locator("#detail-filename")).to_have_text(last.name)
    await expect(answer).to_have_value("")
    assert harness.operations.answer_calls == 0


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_next_skips_a_missing_question_and_ignores_an_earlier_list(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    wi_entry_files.entry_path(harness.root, "question.md").unlink()
    first, missing, following = [_question(harness.root, f"20200101-000000-00{index}.md") for index in range(1, 4)]
    expect = playwright.async_api.expect
    detail, rows = page.locator("#detail-dialog"), page.locator(".entry-select")
    await _observe_screen_requests(page)
    await page.goto(harness.base_url + "/")
    await _wait_wi_initial_load(page)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{first.name}"]').click()
    await expect(detail.locator("#detail-filename")).to_have_text(first.name)
    started, release = asyncio.Event(), asyncio.Event()

    async def hold_first(route: playwright.async_api.Route) -> None:
        if started.is_set():
            await route.continue_()
            return
        started.set()
        response = await route.fetch()
        await release.wait()
        await route.fulfill(response=response)

    await page.route("**/api/entries?view=waiting*", hold_first)
    await page.route(f"**/api/entries/{missing.name}", lambda route: route.fulfill(status=404, json={"error": "消失"}))
    try:
        harness.current_state.publish()
        await started.wait()
        added = _question(harness.root, "20200101-000000-004.md")
        await page.locator("#waiting-next-button").click()
        await expect(detail.locator("#detail-filename")).to_have_text(following.name)
    finally:
        release.set()
    await page.wait_for_function("() => window.__screenRequests.pending === 0")
    await expect(rows).to_have_text([first.name, missing.name, following.name, added.name])
    await expect(page.locator("#waiting-progress")).to_have_text("判断待ち 3 / 4件")
    await expect(page.locator("#loading-indicator")).to_be_hidden()
