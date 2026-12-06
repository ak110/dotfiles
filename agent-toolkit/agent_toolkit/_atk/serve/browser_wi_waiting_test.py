import asyncio
import json
import pathlib
from urllib.parse import parse_qs, urlsplit

import playwright.async_api
import pytest

# pytestの引数で参照する共有fixtureを登録する。
from agent_toolkit._atk import config_settings
from agent_toolkit._atk.serve.browser_support_test import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _browser_harness_fixture,
    _BrowserHarness,
    _open_filters,
)
from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_browser_wi_support import _wait_for_detail_reload_deferred

pytestmark = [pytest.mark.browser]


def _question(root: pathlib.Path, filename: str, *, important: bool = False, repo: str = "a") -> pathlib.Path:
    path = wi_entry_files.entry_path(root, filename)
    path.write_text(
        f"---\ntype: uwi\nstate: hold\ntarget_repo: github.com/example/{repo}\n"
        f"important: {str(important).lower()}\nquestion_type: yes-no\n---\n\n"
        "## 質問\n\nこの方針で進めてよいか？\n\n## 回答\n\n"
        "<!-- ユーザーはこの行以降に回答を追記する -->\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("clear", [True, False])
@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_candidates_use_latest_short_names(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch, clear: bool
) -> None:
    page = browser_harness.page
    filename = "20200101-010000-001.md"
    tail = "unique-long-repo"
    repo = f"github.com/example/{tail}"
    _question(browser_harness.root, filename, repo=tail)
    key = config_settings.config_env_name("repositories")
    named = json.dumps({repo: {"edit": "awi", "short_name": "明示名"}})
    unnamed = json.dumps({repo: {"edit": "awi"}})
    monkeypatch.setenv(key, named if clear else unnamed)
    await page.goto(browser_harness.base_url + "/")
    expect = playwright.async_api.expect
    await expect(page.locator(f'#target-filter option[value="{repo}"]')).to_have_text("明示名" if clear else tail)
    snapshots = []

    async def change_during_read(route: playwright.async_api.Route) -> None:
        status = parse_qs(urlsplit(route.request.url).query)["status"][0]
        response = await route.fetch()
        snapshots.append((status, (await response.json()).get("repo_names", {}).get(repo)))
        if status == "all":
            monkeypatch.setenv(key, unnamed if clear else named)
        await route.fulfill(response=response)

    await page.route("**/api/repos?status=*", change_during_read)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    text = tail if clear else "明示名"
    target = page.locator("#waiting-target-filter")
    await expect(target.locator(f'option[value="{repo}"]')).to_have_text(text)
    assert snapshots[:2] == [("all", "明示名" if clear else None), ("active", None if clear else "明示名")]
    await target.select_option(repo)
    await expect(page.locator(f'.entry-row:has([data-key="{filename}"]) .target-repo-cell')).to_have_text(text)
    await expect(page.locator("#wi-effective-conditions")).to_contain_text(f"対象リポジトリ: {text}")
    await expect(target).to_have_value(repo)
    await expect(page.locator("#wi-state-counts")).to_be_hidden()
    copy = page.get_by_role("button", name="フィルターに一致する全ページをコピー")
    await expect(copy).to_have_text("全ページをコピー")
    await browser_harness.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=browser_harness.base_url)
    await copy.click()
    await expect(page.locator("#copy-all-announcement")).to_have_text("1件をコピーしました。")
    assert (await page.evaluate("navigator.clipboard.readText()")).split()[0] == filename


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "重要順の確認からページ横断・明示保存・最後の見送りまで標準キーで操作できる。実ブラウザーの観測と"
        "trace回収が必要（CPU最大実測0.797秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_keyboard_save_skip_page_boundary_and_last_item(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    names = [f"20200101-000000-{index:03d}.md" for index in range(301)]
    for index, name in enumerate(names):
        _question(harness.root, name, repo="a" if index % 2 == 0 else "b")
    important = _question(harness.root, "20210101-000000-001.md", important=True, repo="b")
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await playwright.async_api.expect(page.locator(".entry-select").first).to_have_attribute("data-key", important.name)
    await page.locator(".entry-select").first.focus()
    await page.keyboard.press("Enter")
    await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(important.name)
    await page.get_by_role("button", name="はい", exact=True).click()
    assert harness.operations.answer_calls == 0
    await page.get_by_role("button", name="保存して次へ", exact=True).focus()
    await page.keyboard.press("Enter")
    await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(names[0])
    assert harness.operations.answer_calls == 1
    assert important.read_text(encoding="utf-8").endswith("はい\n")
    await page.keyboard.press("Escape")
    await page.locator(f'.entry-select[data-key="{important.name}"]').click()
    await playwright.async_api.expect(page.locator("#answer-input")).to_have_value("はい")
    await playwright.async_api.expect(page.get_by_role("button", name="保存して次へ")).to_be_disabled()
    await page.keyboard.press("Escape")
    await page.locator(".entry-select").last.click()
    await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(names[298])
    await page.get_by_role("button", name="保存せず次へ", exact=True).click()
    await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(names[299])
    await page.get_by_role("button", name="保存せず次へ", exact=True).click()
    await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(names[300])
    await playwright.async_api.expect(page.locator("#waiting-progress")).to_contain_text("302 / 303")

    await page.keyboard.press("Escape")
    await page.get_by_label("判断待ちの対象リポジトリ", exact=True).select_option("github.com/example/b")
    await playwright.async_api.expect(page.locator(".entry-select")).to_have_count(151)
    await page.locator(".entry-select").last.click()
    await page.get_by_role("button", name="保存せず次へ", exact=True).focus()
    await page.keyboard.press("Enter")
    await playwright.async_api.expect(page.locator("#detail-dialog")).not_to_be_visible()
    assert harness.operations.answer_calls == 1
    await page.get_by_role("radio", name="通常表示", exact=True).check()
    await playwright.async_api.expect(page.locator("#wi-effective-conditions")).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_edit_answered_question_saves_and_advances(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    answered = _question(harness.root, "20200101-000000-001.md", important=True)
    answered.write_text(answered.read_text(encoding="utf-8") + "はい\n", encoding="utf-8")
    second = _question(harness.root, "20200101-000000-002.md")
    page = harness.page
    expect = playwright.async_api.expect
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{answered.name}"]').click()
    answer = page.locator("#answer-input")
    save_next = page.get_by_role("button", name="保存して次へ", exact=True)
    await expect(answer).to_have_value("はい")
    await expect(save_next).to_be_disabled()
    await page.get_by_role("button", name="いいえ", exact=True).click()
    await expect(save_next).to_be_enabled()
    await answer.fill("はい")
    await expect(save_next).to_be_disabled()
    await answer.fill("")
    await expect(save_next).to_be_enabled()
    await answer.fill("いいえ")
    await expect(save_next).to_be_enabled()

    started, release = asyncio.Event(), asyncio.Event()

    async def hold_answer(route: playwright.async_api.Route) -> None:
        started.set()
        await release.wait()
        await route.continue_()

    await page.route("**/api/entries/answer", hold_answer)
    await save_next.click()
    await started.wait()
    await expect(save_next).to_be_disabled()
    await page.evaluate("document.getElementById('save-next-answer-button').click()")
    release.set()
    await expect(page.locator("#detail-filename")).to_have_text(second.name)
    await page.unroute("**/api/entries/answer", hold_answer)
    assert harness.operations.answer_calls == 1
    assert answered.read_text(encoding="utf-8").endswith("いいえ\n")
    await expect(answer).to_have_value("")


@pytest.mark.parametrize("advance_fails", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_reopened_after_save_accepts_new_edit(browser_harness: _BrowserHarness, advance_fails: bool) -> None:
    harness = browser_harness
    uwi = _question(harness.root, "20200101-000000-001.md")
    page = harness.page
    expect = playwright.async_api.expect
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.get_by_label("判断待ちの対象リポジトリ", exact=True).select_option("github.com/example/a")
    row = page.locator(f'.entry-select[data-key="{uwi.name}"]')
    await row.click()
    answer = page.locator("#answer-input")
    save_next = page.get_by_role("button", name="保存して次へ", exact=True)
    await answer.fill("はい")

    async def fail_list(route: playwright.async_api.Route) -> None:
        await route.fulfill(status=500, json={"error": "一覧の取得に失敗"})

    if advance_fails:
        await page.route("**/api/entries?*", fail_list)
    await save_next.click()
    if advance_fails:
        await expect(page.locator("#detail-alert")).to_contain_text("次の項目を取得できませんでした")
        await expect(save_next).to_be_disabled()
        await page.unroute("**/api/entries?*", fail_list)
        page.once("dialog", lambda dialog: dialog.accept())
        await page.keyboard.press("Escape")
    await expect(page.locator("#detail-dialog")).to_be_hidden()
    assert uwi.read_text(encoding="utf-8").endswith("はい\n")
    await row.click()
    await expect(answer).to_have_value("はい")
    await expect(save_next).to_be_disabled()
    await answer.fill("いいえ")
    await expect(save_next).to_be_enabled()
    await save_next.click()
    await expect(page.locator("#detail-dialog")).to_be_hidden()
    assert uwi.read_text(encoding="utf-8").endswith("いいえ\n")
    assert harness.operations.answer_calls == 2


@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_save_failure_and_external_change_keep_current_input(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    first = _question(harness.root, "20200101-000000-001.md", important=True)
    second = _question(harness.root, "20200101-000000-002.md")
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(".entry-select").first.click()
    await page.get_by_label("質問への回答（必須）", exact=True).fill("入力中の回答")

    async def fail_save(route: playwright.async_api.Route) -> None:
        await route.fulfill(status=409, json={"code": "edit_conflict", "error": "外部更新"})

    await page.route("**/api/entries/answer", fail_save)
    await page.get_by_role("button", name="保存して次へ", exact=True).click()
    await playwright.async_api.expect(page.locator("#detail-alert")).to_contain_text("外部で更新")
    await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(first.name)
    await playwright.async_api.expect(page.locator("#answer-input")).to_have_value("入力中の回答")
    await page.unroute("**/api/entries/answer", fail_save)
    first.unlink()
    harness.current_state.publish("changed")
    await playwright.async_api.expect(page.locator("#detail-alert")).to_contain_text("削除されました")
    await playwright.async_api.expect(page.locator("#answer-input")).to_have_value("入力中の回答")
    page.once("dialog", lambda dialog: dialog.accept())
    await page.get_by_role("button", name="保存せず次へ", exact=True).click()
    await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(second.name)
    await playwright.async_api.expect(page.locator("#answer-input")).to_have_value("")
    assert harness.operations.answer_calls == 0


@pytest.mark.asyncio(loop_scope="session")
async def test_initial_loading_finishing_during_answer_keeps_waiting_navigation(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    first = _question(harness.root, "20200101-000000-001.md", important=True)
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

    await page.route("**/api/entries?type=all&status=active&answered=all", hold_initial)
    await page.route("**/api/entries/answer", hold_answer)
    try:
        await page.goto(harness.base_url + "/")
        await asyncio.wait_for(initial_started.wait(), timeout=10)
        await page.get_by_role("radio", name="判断待ち", exact=True).check()
        await page.locator(".entry-select").first.click()
        await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(first.name)
        await page.get_by_role("button", name="はい", exact=True).click()
        await page.get_by_role("button", name="保存して次へ", exact=True).click()
        await asyncio.wait_for(answer_started.wait(), timeout=10)
        initial_release.set()
        await playwright.async_api.expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
        answer_release.set()
        await playwright.async_api.expect(page.locator("#detail-filename")).to_have_text(second.name)
        assert harness.operations.answer_calls == 1
        assert first.read_text(encoding="utf-8").endswith("はい\n")
    finally:
        initial_release.set()
        answer_release.set()


@pytest.mark.asyncio(loop_scope="session")
async def test_waiting_deleted_after_retry_clears_common_notice(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    first = _question(harness.root, "20200101-000000-001.md", important=True)
    _question(harness.root, "20200101-000000-002.md")
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(".entry-select").first.click()
    await page.locator("#answer-input").fill("入力中の回答")
    attempts = 0

    async def fail_then_missing(route: playwright.async_api.Route) -> None:
        nonlocal attempts
        attempts += 1
        await route.fulfill(status=503 if attempts <= 2 else 404)

    await page.route(f"**/api/entries/{first.name}", fail_then_missing)
    harness.current_state.publish("changed")
    notice = page.locator("#update-status")
    expect = playwright.async_api.expect
    await expect(notice).to_contain_text("WIの詳細を取得できません。")
    await notice.get_by_role("button", name="再取得").click()
    await expect(page.locator("#detail-alert")).to_contain_text("削除されました")
    await expect(notice).to_be_hidden()
    await expect(page.locator("#answer-input")).to_have_value("入力中の回答")
    await expect(page.get_by_role("button", name="保存せず次へ")).to_be_enabled()
    assert attempts == 3


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("lookup_without_retry", [False, True], ids=["recent-retry", "old-reference"])
async def test_waiting_save_response_lost_keeps_confirmation_in_reach(
    browser_harness: _BrowserHarness, lookup_without_retry: bool
) -> None:
    harness = browser_harness
    name = "20200101-010000-001.md" if lookup_without_retry else "20261128-010000-001.md"
    path = _question(harness.root, name, important=True)
    page = harness.page
    await page.goto(harness.base_url + "/")
    if lookup_without_retry:
        await page.get_by_role("radio", name="条件検索", exact=True).check()
        await _open_filters(page)
        await page.locator("#period-filter").select_option("2w")
        await page.locator("#answer-filter").select_option("no")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{name}"]').click()
    await page.get_by_role("button", name="はい", exact=True).click()
    result_codes: list[int] = []

    async def lose_first_success(route: playwright.async_api.Route) -> None:
        if result_codes:
            await route.continue_()
            return
        reply = await route.fetch()
        result_codes.append(reply.status)
        await route.abort("connectionreset")

    await page.route("**/api/entries/answer", lose_first_success)
    submit = page.get_by_role("button", name="保存して次へ", exact=True)
    await submit.click()
    alert = page.locator("#detail-alert")
    expect = playwright.async_api.expect
    await expect(alert).to_contain_text("同じ入力のまま「保存して次へ」")
    await expect(page.locator("#answer-input")).to_have_value("はい")
    assert result_codes == [200]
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
        page.once("dialog", lambda dialog: dialog.accept())
        await page.keyboard.press("Escape")
        await expect(page.locator("#detail-dialog")).to_be_hidden()
        await page.get_by_role("radio", name="条件検索", exact=True).check()
        await expect(page.locator("#period-filter")).to_have_value("2w")
        await expect(page.locator("#answer-filter")).to_have_value("no")
    else:
        await submit.click()
        await page.wait_for_function(
            "name => !document.querySelector('#detail-dialog').open || "
            "document.querySelector('#detail-filename').textContent !== name",
            arg=name,
        )
        if await page.locator("#detail-dialog").is_visible():
            await page.keyboard.press("Escape")

    assert path.read_text(encoding="utf-8") == saved


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("watch_before_loss", [False, True], ids=["watch-after", "watch-during"])
async def test_waiting_lost_response_preserves_external_conflict(
    browser_harness: _BrowserHarness, watch_before_loss: bool
) -> None:
    harness = browser_harness
    path = _question(harness.root, "20200101-010000-001.md", important=True)
    _question(harness.root, "20200101-010000-002.md")
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{path.name}"]').click()
    expect = playwright.async_api.expect
    await expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
    await page.get_by_role("button", name="はい", exact=True).click()
    route = "**/api/entries/answer"
    received: asyncio.Queue[playwright.async_api.Route] = asyncio.Queue()
    await page.route(route, received.put)
    submit = page.get_by_role("button", name="保存して次へ", exact=True)
    await submit.click()
    pending = await asyncio.wait_for(received.get(), timeout=10)
    url = pending.request.url
    submitted = pending.request.post_data_json
    assert isinstance(submitted, dict)
    other_answer = {**submitted, "answer": "いいえ"}
    alert = page.locator("#detail-alert")
    if not watch_before_loss:
        await pending.abort("connectionreset")
        await expect(alert).to_contain_text("保存結果は未確認です")
    reply = await page.request.post(url, data=other_answer)
    assert reply.status == 200
    harness.current_state.publish()
    if watch_before_loss:
        await _wait_for_detail_reload_deferred(page)
        await pending.abort("connectionreset")
    await expect(submit).to_be_disabled()
    await expect(alert).to_contain_text("外部で項目が更新されました")
    await expect(page.locator("#answer-input")).to_have_value("はい")
    await expect(page.locator("#detail-filename")).to_have_text(path.name)
    assert path.read_text(encoding="utf-8").endswith("いいえ\n")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    "observation", ["watch-after", "watch-during", "reference-next", "reference-linked-next", "reference-last"]
)
async def test_waiting_save_response_lost_then_watch_advances(browser_harness: _BrowserHarness, observation: str) -> None:
    harness = browser_harness
    repo = "reference-focus-test"
    first = _question(harness.root, "20200101-010000-001.md", important=True, repo=repo)
    second = (
        None
        if observation == "reference-last"
        else _question(harness.root, "20200101-010000-002.md", important=True, repo=repo)
    )
    if observation == "reference-linked-next":
        assert second is not None
        question = "\n\n".join([*(f"次の問いの段落 {index}" for index in range(40)), first.name])
        second.write_text(second.read_text(encoding="utf-8").replace("この方針で進めてよいか？", question), encoding="utf-8")
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator("#waiting-target-filter").select_option(f"github.com/example/{repo}")
    await page.locator(f'.entry-select[data-key="{first.name}"]').click()
    await playwright.async_api.expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
    await page.get_by_role("button", name="はい", exact=True).click()
    codes: list[int] = []

    async def lose_answer(route: playwright.async_api.Route) -> None:
        reply = await route.fetch()
        codes.append(reply.status)
        if observation == "watch-during":
            harness.current_state.publish()
            await _wait_for_detail_reload_deferred(page)
        await route.abort("connectionreset")

    await page.route("**/api/entries/answer", lose_answer)
    await page.get_by_role("button", name="保存して次へ", exact=True).click()
    expect = playwright.async_api.expect
    alert = page.locator("#detail-alert")
    reference = page.locator(".wi-reference-dialog[open]")
    if observation != "watch-during":
        await expect(alert).to_contain_text("保存結果は未確認")
        if observation.startswith("reference-"):
            await alert.get_by_role("link", name=first.name, exact=True).press("Enter")
            await expect(reference.get_by_text("はい", exact=True)).to_be_visible()
        harness.current_state.publish()
    if second is None:
        await expect(page.locator("#detail-dialog")).to_be_hidden()
        await expect(reference).to_have_count(0)
        await expect(page.locator("#operation-notice-message")).to_contain_text("判断待ちは1件です")
        await expect(page.locator(f'.entry-select[data-key="{first.name}"]')).to_be_focused()
    else:
        await expect(page.locator("#detail-filename")).to_have_text(second.name)
        if observation in {"reference-next", "reference-linked-next"}:
            await expect(reference).to_be_visible()
            if observation == "reference-linked-next":
                link = page.locator(f'#detail-content a[data-wi-reference-name="{first.name}"]')
                await expect(link).to_be_attached()
                await reference.get_by_role("button", name="閉じる", exact=True).click()
            else:
                await page.keyboard.press("Escape")
            await expect(reference).to_have_count(0)
            await expect(page.locator("#detail-dialog-body")).to_be_focused()
        await expect(page.locator("#detail-status")).to_have_text(f"{first.name}の入力は保存済みです。")
        await expect(page.locator("#answer-input")).to_have_value("")
        assert not second.read_text(encoding="utf-8").endswith("はい\n")
    assert codes == [200]
    assert first.read_text(encoding="utf-8").endswith("はい\n")
