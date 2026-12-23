import datetime
import functools
import re

import playwright.async_api
import pytest

from agent_toolkit._atk.wi import readiness
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_fixture,
    _BrowserHarness,
    _open_filters,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path, _state_text
from agent_toolkit._testing.wi_entry_files import with_observation

pytestmark = [
    pytest.mark.browser,
]


@pytest.mark.asyncio(loop_scope="session")
async def test_blocked_badge_tracks_unanswered_uwi_dependency(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    marker = "<!-- ユーザーはこの行以降に回答を追記する -->"
    uwi_path = _entry_path(harness.root, "wait-question.md")
    unanswered = f"---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\n---\n\n## 質問\n\n確認\n\n## 回答\n\n{marker}\n"
    uwi_path.write_text(unanswered, encoding="utf-8")
    _entry_path(harness.root, "waiting-awi.md").write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\ndepends_on:\n  - wait-question.md\n---\n\n# 回答待ち\n",
        encoding="utf-8",
    )
    _entry_path(harness.root, "wait-prerequisite.md").write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n# 前提\n", encoding="utf-8"
    )
    _entry_path(harness.root, "wait-another-awi.md").write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\ndepends_on: [wait-prerequisite.md]\n---\n\n# 依存あり\n",
        encoding="utf-8",
    )
    _entry_path(harness.root, "wait-started.md").write_text(
        "---\ntype: awi\nstate: processing\ntarget_repo: example/repo\n---\n\n# 処理中の前提\n", encoding="utf-8"
    )
    _entry_path(harness.root, "wait-behind-awi.md").write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\ndepends_on: [wait-started.md]\n---\n\n# 処理中の依存あり\n",
        encoding="utf-8",
    )
    await page.goto(harness.base_url + "/")
    await playwright.async_api.expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
    behind = page.locator('.entry-row:has(.entry-select[data-key="wait-behind-awi.md"]) .blocked-badge')
    row = page.locator('.entry-select[data-key="waiting-awi.md"]')
    awi_row = page.locator('.entry-select[data-key="wait-another-awi.md"]')
    await playwright.async_api.expect(row.locator("..").locator("..").locator(".blocked-badge")).to_have_text("blocked")
    await playwright.async_api.expect(row).to_have_accessible_name(re.compile("、blocked、"))
    await playwright.async_api.expect(row).not_to_have_accessible_name(re.compile("waiting_for_answer"))
    await playwright.async_api.expect(awi_row.locator("..").locator("..").locator(".blocked-badge")).to_have_text("一括着手可")
    await playwright.async_api.expect(awi_row).to_have_accessible_name(re.compile("、一括着手可、"))
    await playwright.async_api.expect(behind).to_have_text("blocked")
    await playwright.async_api.expect(row.locator("..").locator("..").locator(".state-badge")).to_have_text("inbox")
    question_badges = page.locator('.entry-row:has(.entry-select[data-key="wait-question.md"]) .blocked-badge')
    await playwright.async_api.expect(question_badges).to_have_count(0)

    uwi_path.write_text(unanswered + "回答済み\n", encoding="utf-8")
    harness.current_state.publish()
    await playwright.async_api.expect(row.locator("..").locator("..").locator(".blocked-badge")).to_have_text("blocked")
    uwi_path.write_text(unanswered.replace("state: inbox", "state: adopted") + "回答済み\n", encoding="utf-8")
    prerequisite = _entry_path(harness.root, "wait-prerequisite.md")
    prerequisite.write_text(
        prerequisite.read_text(encoding="utf-8").replace("state: inbox", "state: adopted"), encoding="utf-8"
    )
    harness.current_state.publish()
    await playwright.async_api.expect(awi_row.locator("..").locator("..").locator(".blocked-badge")).to_have_count(0)
    await playwright.async_api.expect(row.locator("..").locator("..").locator(".blocked-badge")).to_have_count(0)
    await playwright.async_api.expect(row.locator("..").locator("..").locator(".state-badge")).to_have_text("inbox")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("split", [False, True], ids=["observation", "check-after-release"])
async def test_observation_awi_is_searchable_without_special_badge(browser_harness: _BrowserHarness, split: bool) -> None:
    harness = browser_harness
    page = harness.page
    text = "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\nsource: browser\n---\n\n観測待ちの本文\n"
    (_entry_path(harness.root, "verify.md")).write_text(
        text.replace("type: awi", "type: awi\nobserves: working.md") if split else with_observation(text), encoding="utf-8"
    )
    (_entry_path(harness.root, "working.md")).write_text(
        "---\ntype: awi\nstate: processing\ntarget_repo: example/repo\nsource: browser\n---\n\n処理中の本文\n", encoding="utf-8"
    )
    await page.goto(harness.base_url + "/")
    expect = playwright.async_api.expect
    await expect(page.locator('.entry-select[data-key="working.md"]')).to_be_visible()
    row = page.locator('.entry-select[data-key="verify.md"]')
    await expect(row).to_have_count(0)

    await _open_filters(page)
    await page.locator("#state-filter").select_option("inbox")
    await expect(row.locator("..").locator("..").locator(".state-badge")).to_have_text("inbox")
    await expect(row).not_to_have_accessible_name(re.compile("確認待ち"))
    assert await row.locator("..").locator("..").locator(".state-badge").get_attribute("data-needs-verify") is None

    await page.goto(harness.base_url + "/?filename=verify.md")
    detail = page.locator("#detail-dialog")
    await expect(detail.locator("#detail-state")).to_have_text("inbox")
    await expect(detail.locator("#detail-content")).to_contain_text("観測待ちの本文")
    more = detail.locator("#detail-more")
    if await more.get_attribute("open") is None:
        await more.locator("summary").click()
    await detail.locator("#delete-button").click()
    deletion = page.get_by_role("dialog", name="削除の確認")
    await expect(deletion.locator("#delete-state")).to_have_text("inbox")
    assert _entry_path(harness.root, "verify.md").is_file()


@pytest.mark.asyncio(loop_scope="session")
async def test_answered_badge_replaces_inbox_for_answered_uwi(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    answered_text = "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\n---\n\n## 質問\n\n確認\n\n## 回答\n\n回答済み\n"
    (_entry_path(harness.root, "answered.md")).write_text(answered_text, encoding="utf-8")
    (_entry_path(harness.root, "unanswered.md")).write_text(
        "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\n---\n\n## 質問\n\n確認\n\n## 回答\n\n<!-- 記入欄 -->\n",
        encoding="utf-8",
    )
    (_entry_path(harness.root, "taken.md")).write_text(_state_text(answered_text, "processing"), encoding="utf-8")
    await page.goto(harness.base_url + "/")
    await playwright.async_api.expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
    row = page.locator('.entry-select[data-key="answered.md"]')
    badge = row.locator("..").locator("..").locator(".state-badge")
    await playwright.async_api.expect(badge).to_have_text("answered")
    label = await row.get_attribute("aria-label")
    assert label is not None
    assert "answered" in label.split("、")
    assert "inbox" not in label.split("、")
    unanswered_badge = page.locator('.entry-row:has(.entry-select[data-key="unanswered.md"]) .state-badge')
    await playwright.async_api.expect(unanswered_badge).to_have_text("inbox")
    await playwright.async_api.expect(
        page.locator('.entry-row:has(.entry-select[data-key="taken.md"]) .state-badge')
    ).to_have_text("processing")
    style = "element => [getComputedStyle(element).color, getComputedStyle(element).backgroundColor]"
    assert await badge.evaluate(style) == await unanswered_badge.evaluate(style)

    await row.click()
    detail = page.locator("#detail-dialog")
    await playwright.async_api.expect(detail.locator("#detail-state")).to_have_text("answered")
    await detail.locator("#detail-more summary").click()
    await detail.locator("#delete-button").click()
    delete_dialog = page.get_by_role("dialog", name="削除の確認")
    await playwright.async_api.expect(delete_dialog.locator("#delete-state")).to_have_text("answered")
    await delete_dialog.locator("#delete-close-button").click()
    await detail.locator("#detail-close-button").click()

    await _open_filters(page)
    await page.locator("#state-filter").select_option("inbox")
    await playwright.async_api.expect(page.locator('.entry-select[data-key="answered.md"]')).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_cooldown_expiry_updates_visible_states(browser_harness: _BrowserHarness) -> None:
    """AWIは期限だけの経過で一覧・読み上げ・開いた詳細と削除確認の表示を戻し、UWIは期限によらず保存状態を示す。

    冷却期限を適用するのはAWIだけである。UWIを冷却中と示すと、ユーザーの判断を待つ項目を時間経過で解消する待機として案内する。
    """
    harness = browser_harness
    page = harness.page
    await page.clock.install(time=datetime.datetime(2099, 1, 2, tzinfo=datetime.UTC))
    deadline = "2099-01-02T00:00:10+00:00"
    for filename, kind, observing in [("verify.md", "awi", True), ("plain.md", "awi", False), ("question.md", "uwi", False)]:
        text = f"---\ntype: {kind}\nstate: inbox\ncooldown_until: '{deadline}'\n---\n\n# 冷却\n"
        _entry_path(harness.root, filename).write_text(with_observation(text) if observing else text, encoding="utf-8")
    (_entry_path(harness.root, "normal.md")).write_text("---\ntype: awi\nstate: inbox\n---\n\n通常\n", encoding="utf-8")
    (_entry_path(harness.root, "unreadable.md")).write_bytes(b"\xff")
    await page.goto(harness.base_url + "/")
    await playwright.async_api.expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
    warning = page.locator("#list-warning")
    await playwright.async_api.expect(warning).to_contain_text("unreadable.md")
    warning_text = await warning.text_content()
    assert warning_text is not None
    await _open_filters(page)
    await page.locator("#state-filter").select_option("inbox")
    style = "element => [getComputedStyle(element).color, getComputedStyle(element).backgroundColor]"
    normal = page.locator('.entry-row:has(.entry-select[data-key="normal.md"]) .state-badge')
    for filename in ["verify.md", "plain.md"]:
        row = page.locator(f'.entry-select[data-key="{filename}"]')
        badge = row.locator("..").locator("..").locator(".state-badge")
        await playwright.async_api.expect(badge).to_have_text("cooldown")
        assert await badge.count() == 1
        assert await badge.evaluate(style) == await normal.evaluate(style)
        assert await badge.get_attribute("title") is None
        entry = page.locator(".entry-row").filter(has=row)
        await playwright.async_api.expect(entry.locator("time")).to_have_count(0)
        await playwright.async_api.expect(entry).not_to_contain_text("2099-01-02 09:00")
        assert "cooldown" in (await row.get_attribute("aria-label") or "").split("、")
        await playwright.async_api.expect(row).not_to_have_accessible_name(re.compile("2099-01-02 09:00"))
    question = page.locator('.entry-select[data-key="question.md"]')
    await playwright.async_api.expect(question.locator("..").locator("..").locator(".state-badge")).to_have_text("inbox")
    assert await question.locator("..").locator("..").locator(".state-badge").get_attribute("title") is None
    question_label = await question.get_attribute("aria-label") or ""
    assert "cooldown" not in question_label.split("、")
    assert "解除日時:" not in question_label
    await page.set_viewport_size({"width": 320, "height": 720})

    assert (
        await question.locator("..")
        .locator("..")
        .locator(".status-cell")
        .evaluate("""status => {
        const row = status.closest('.entry-row').getBoundingClientRect();
        return [...status.children].filter(child => !child.hidden).every(child => {
            const bounds = child.getBoundingClientRect();
            return bounds.left >= row.left && bounds.right <= row.right &&
                child.scrollWidth <= child.clientWidth;
        });
    }""")
    )
    await question.focus()
    await page.keyboard.press("Enter")
    detail = page.locator("#detail-dialog")
    await playwright.async_api.expect(detail.locator("#detail-state")).to_have_text("inbox")
    # pyfltr: allow-comment 保存済みの期限は`atk wi show`と同じ保存値でcooldown_untilに残り、解除日時としては示さない。
    await playwright.async_api.expect(detail.locator("#detail-metadata")).to_contain_text(
        "cooldown_until2099-01-02T00:00:10+00:00"
    )
    await playwright.async_api.expect(detail.locator("#detail-metadata")).not_to_contain_text("解除日時")
    await detail.locator("#detail-more > summary").click()
    await detail.locator("#delete-button").click()
    deletion = page.get_by_role("dialog", name="削除の確認")
    await playwright.async_api.expect(deletion.locator("#delete-state")).to_have_text("inbox")
    await deletion.locator("#delete-close-button").click()
    await detail.locator("#detail-close-button").click()
    await page.locator('.entry-select[data-key="verify.md"]').click()
    detail = page.locator("#detail-dialog")
    await playwright.async_api.expect(detail.locator("#detail-state")).to_have_text("cooldown")
    await playwright.async_api.expect(detail.locator("#detail-metadata")).to_contain_text(
        "cooldown_until2099-01-02T00:00:10+00:00"
    )
    await detail.locator("#detail-more > summary").click()
    await detail.locator("#delete-button").click()
    deletion = page.get_by_role("dialog", name="削除の確認")
    await playwright.async_api.expect(deletion.locator("#delete-state")).to_have_text("cooldown")
    await page.clock.run_for(11000)
    await playwright.async_api.expect(warning).to_have_text(warning_text)
    await playwright.async_api.expect(detail.locator("#detail-state")).to_have_text("inbox")
    await playwright.async_api.expect(deletion.locator("#delete-state")).to_have_text("inbox")
    for filename, expected in [("verify.md", "inbox"), ("plain.md", "inbox"), ("question.md", "inbox")]:
        row = page.locator(f'.entry-select[data-key="{filename}"]')
        await playwright.async_api.expect(row.locator("..").locator("..").locator(".state-badge")).to_have_text(expected)
        assert "cooldown" not in (await row.get_attribute("aria-label") or "").split("、")
        assert await row.locator("..").locator("..").locator(".state-badge").get_attribute("title") is None
        assert "解除日時:" not in (await row.get_attribute("aria-label") or "")


@pytest.mark.asyncio(loop_scope="session")
async def test_cooldown_expiry_updates_remaining_blocked_reasons(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = browser_harness
    page = harness.page
    now = datetime.datetime(2099, 1, 2, tzinfo=datetime.UTC)
    until = now + datetime.timedelta(seconds=20)
    calculate = readiness.calculate_readiness
    await page.clock.install(time=now)
    monkeypatch.setattr(readiness, "calculate_readiness", functools.partial(calculate, now=now))
    prefix = "---\nstate: inbox\ntarget_repo: github.com/example/repo\n"
    _entry_path(harness.root, "prerequisite.md").write_text(prefix + "type: awi\n---\n\n前提\n", encoding="utf-8")
    _entry_path(harness.root, "question.md").write_text(prefix + "type: uwi\n---\n\n## 回答\n", encoding="utf-8")
    _entry_path(harness.root, "upstream.md").write_text(
        prefix.replace("example/repo", "example/upstream") + "type: awi\n---\n\n上流\n", encoding="utf-8"
    )
    examples = {
        "free.md": ("", ""),
        "awi.md": ("depends_on: [prerequisite.md]\n", "一括着手可"),
        "external.md": ("depends_on: [upstream.md]\n", "blocked"),
        "uwi.md": ("depends_on: [question.md]\n", "blocked"),
        "invalid.md": ("depends_on: invalid\n", "invalid-dependency"),
    }
    for name, (dependency, _) in examples.items():
        _entry_path(harness.root, name).write_text(
            prefix + f"type: awi\ncooldown_until: '{until.isoformat()}'\n" + dependency + "---\n\n# 再開待ち\n",
            encoding="utf-8",
        )
    await page.goto(harness.base_url + "/")
    focused = page.locator('.entry-select[data-key="awi.md"]')
    await playwright.async_api.expect(focused.locator("..").locator("..").locator(".state-badge")).to_have_text("cooldown")
    await focused.focus()
    monkeypatch.setattr(readiness, "calculate_readiness", functools.partial(calculate, now=until))
    await page.clock.run_for(21000)
    for name, (_, reason) in examples.items():
        row = page.locator(f'.entry-select[data-key="{name}"]')
        blocked = row.locator("..").locator("..").locator(".blocked-badge")
        await playwright.async_api.expect(row.locator("..").locator("..").locator(".state-badge")).to_have_text(
            "inbox", timeout=10000
        )
        if reason:
            await playwright.async_api.expect(blocked).to_have_text(reason)
            await playwright.async_api.expect(row).to_have_accessible_name(re.compile(f"、{reason}、"))
            await playwright.async_api.expect(row).not_to_have_accessible_name(re.compile("dependency-unmet"))
        else:
            await playwright.async_api.expect(blocked).to_have_count(0)
    await playwright.async_api.expect(focused).to_be_focused()


@pytest.mark.asyncio(loop_scope="session")
async def test_cooldown_resyncs_after_changes_and_visibility(browser_harness: _BrowserHarness) -> None:
    """期限変更・解除・復帰時の再取得でも保存状態によるフィルターと表示を保つ。"""
    harness = browser_harness
    page = harness.page
    await page.clock.install(time=datetime.datetime(2099, 1, 2, tzinfo=datetime.UTC))
    future = "2099-01-03T00:00:00+00:00"
    for state_name in ["inbox", "hold", "processing", "adopted", "rejected"]:
        (_entry_path(harness.root, f"{state_name}.md")).write_text(
            f"---\ntype: awi\nstate: {state_name}\ncooldown_until: '{future}'\n---\n\n# 件名\n", encoding="utf-8"
        )
    for name, deadline in [
        ("now", "2099-01-02T00:00:00Z"),
        ("past", "2020-01-02T00:00:00Z"),
        ("naive", "2099-01-03T00:00:00"),
        ("invalid", "bad"),
        ("empty", ""),
    ]:
        (_entry_path(harness.root, f"{name}.md")).write_text(
            f"---\ntype: awi\nstate: inbox\ncooldown_until: '{deadline}'\n---\n\n# 件名\n", encoding="utf-8"
        )
    await page.goto(harness.base_url + "/")
    await playwright.async_api.expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
    await _open_filters(page)
    await page.locator("#state-filter").select_option("all")
    for state_name in ["hold", "processing", "adopted", "rejected"]:
        await playwright.async_api.expect(
            page.locator(f'.entry-row:has(.entry-select[data-key="{state_name}.md"]) .state-badge')
        ).to_have_text({"hold": "hold", "processing": "processing", "adopted": "adopted", "rejected": "rejected"}[state_name])
    for name in ["now", "past", "naive", "invalid", "empty"]:
        await playwright.async_api.expect(
            page.locator(f'.entry-row:has(.entry-select[data-key="{name}.md"]) .state-badge')
        ).to_have_text("inbox")
    await page.locator("#state-filter").select_option("inbox")
    badge = page.locator('.entry-row:has(.entry-select[data-key="inbox.md"]) .state-badge')
    await playwright.async_api.expect(badge).to_have_text("cooldown")
    target = _entry_path(harness.root, "inbox.md")
    target.write_text("---\ntype: awi\nstate: inbox\n---\n\n# 件名\n", encoding="utf-8")
    await page.evaluate("window.dispatchEvent(new Event('focus'))")
    await playwright.async_api.expect(badge).to_have_text("inbox")
    target.write_text(f"---\ntype: awi\nstate: inbox\ncooldown_until: '{future}'\n---\n\n# 件名\n", encoding="utf-8")
    await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    await playwright.async_api.expect(badge).to_have_text("cooldown")
    row_count = await page.locator("#entry-list .entry-select").count()
    # 非表示中のタイマー停止を再現し、時刻だけを期限後へ進めて復帰する。
    await page.evaluate("Object.defineProperty(document, 'visibilityState', {value: 'hidden', configurable: true})")
    await page.clock.set_system_time(datetime.datetime(2099, 1, 4, tzinfo=datetime.UTC))
    await page.evaluate("""() => {
        Object.defineProperty(document, 'visibilityState', {value: 'visible', configurable: true});
        document.dispatchEvent(new Event('visibilitychange'));
    }""")
    await playwright.async_api.expect(badge).to_have_text("inbox")
    await playwright.async_api.expect(page.locator("#entry-list .entry-select")).to_have_count(row_count)
    assert target.is_file()
