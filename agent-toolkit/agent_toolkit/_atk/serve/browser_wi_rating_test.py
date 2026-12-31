import playwright.async_api
import pytest

from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import _at_viewport, _BrowserHarness, _wait_connected
from agent_toolkit._testing.serve_browser_wi_support import _AGENT_AWI, _FREE_FORM_UWI, _entry_path, _open, _state_text, _write

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect
_LEGACY_UWI = _FREE_FORM_UWI.replace("question_type", "source: agent\nquestion_type", 1)
_THREAD_UWI = (
    "---\ntype: uwi\nstate: inbox\ntarget_repo: example/repo\nsource: agent\nquestion_type: free-form\n---\n\n"
    + uwi_thread.new_question_thread(uwi_thread.QuestionInput("並び順はどうしますか", (), "説明")).render()
)


@pytest.mark.parametrize(
    ("content", "state", "draft"),
    [
        (_AGENT_AWI, "adopted", False),
        (_AGENT_AWI, "processing", False),
        (_LEGACY_UWI, "inbox", True),
        (_THREAD_UWI, "inbox", True),
    ],
    ids=["finished", "processing", "legacy-uwi", "thread-uwi"],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_rating_is_saved_replaced_and_cancelled(
    browser_harness: _BrowserHarness, content: str, state: str, draft: bool
) -> None:
    page = browser_harness.page
    path = _write(browser_harness, "rated.md", content, state)
    await page.goto(f"{browser_harness.base_url}/?filename=rated.md")
    await _wait_connected(page)
    good, bad = (page.get_by_role("button", name=name, exact=True) for name in ("good", "bad"))
    answer = page.locator("#answer-input")
    if draft:
        await answer.fill("書きかけ")

    await good.focus()
    await page.keyboard.press("Enter")
    await _expect(good).to_have_attribute("aria-pressed", "true")
    await _expect(good).to_be_focused()
    assert "user_rating: good " in path.read_text(encoding="utf-8")
    await bad.click()
    await _expect(bad).to_have_attribute("aria-pressed", "true")
    await _expect(good).to_have_attribute("aria-pressed", "false")
    assert "user_rating: bad " in path.read_text(encoding="utf-8")
    if draft:
        await _expect(answer).to_have_value("書きかけ")
        await _expect(page.locator("#save-answer-button")).to_be_enabled()
        await _expect(page.locator("#detail-alert")).to_be_hidden()

    await _expect(page.locator("#detail-metadata")).not_to_contain_text("user_rating")

    for width in (320, 360):
        async with _at_viewport(page, width, 640):
            chip = page.locator("#detail-state")
            assert await measure(chip, "node => node.scrollWidth <= node.clientWidth"), f"幅{width}で状態が欠けている"
            for button in (good, bad):
                await button.click(trial=True)

    await bad.click()
    await _expect(bad).to_have_attribute("aria-pressed", "false")
    assert "user_rating" not in path.read_text(encoding="utf-8")


@pytest.mark.asyncio(loop_scope="session")
async def test_rating_is_offered_only_on_what_agents_wrote(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    _write(browser_harness, "mine.md", _AGENT_AWI.replace("source: session-review\n", ""))
    _write(browser_harness, "agent.md", _AGENT_AWI)
    await page.goto(browser_harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open(page, "mine.md")
    await _expect(detail.get_by_role("group", name="評価")).to_be_hidden()
    await page.locator("#detail-close-button").click()
    await _open(page, "agent.md")
    await _expect(detail.get_by_role("group", name="評価")).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_next_waiting_item_opens_right_after_rating(browser_harness: _BrowserHarness) -> None:
    page, root = browser_harness.page, browser_harness.root
    _entry_path(root, "question.md").unlink()
    names = ["20200101-000000-001.md", "20200101-000000-002.md"]
    for name in names:
        _entry_path(root, name).write_text(_state_text(_THREAD_UWI, "inbox"), encoding="utf-8")
    await page.goto(browser_harness.base_url + "/")
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    detail = await _open(page, names[0])
    bad = detail.get_by_role("button", name="bad", exact=True)
    async with page.expect_response("**/api/entries/rate"):
        await bad.click()
        await detail.locator("#waiting-next-button").click()
    await _expect(detail.locator("#detail-filename")).to_have_text(names[1])
    await _expect(bad).to_have_attribute("aria-pressed", "false")
    assert "user_rating: bad " in _entry_path(root, names[0]).read_text(encoding="utf-8")
    assert "user_rating" not in _entry_path(root, names[1]).read_text(encoding="utf-8")
