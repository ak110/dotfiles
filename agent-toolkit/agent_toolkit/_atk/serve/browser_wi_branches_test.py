import json
import pathlib
import re

import playwright.async_api
import pytest

from agent_toolkit._atk.serve.browser_kept_content_test import KEPT
from agent_toolkit._atk.serve.browser_layout_stability_test import _held
from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._testing.config_support import _isolate_platformdirs, _write_config
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _BrowserHarness,
    _observe_screen_requests,
    _wait_async_condition,
    _wait_connected,
    _wait_wi_initial_load,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _entry_path, _restore_draft, _wait_create_candidates

__all__ = ["_isolate_platformdirs"]

pytestmark = [
    pytest.mark.browser,
]

_REGISTERED = "github.com/example/branched"
_PLAIN = "github.com/example/plain"
_WITHOUT_BRANCHES = "github.com/example/without-branches"


def _write_entry(harness: _BrowserHarness, filename: str, repo: str, *, branch: str | None = None) -> None:
    branch_line = f"target_branch: {branch}\n" if branch is not None else ""
    _entry_path(harness.root, filename).write_text(
        f"---\ntype: awi\nstate: inbox\ntarget_repo: {repo}\n{branch_line}---\n\n{filename}の本文\n", encoding="utf-8"
    )


@pytest.fixture
def branched_repositories(tmp_path: pathlib.Path) -> None:
    _write_config(
        tmp_path,
        {
            "repositories": json.dumps(
                {
                    _REGISTERED: {"edit": "allow", "branches": ["maint", "develop"], "default_branch": "develop"},
                    _WITHOUT_BRANCHES: {"edit": "allow"},
                }
            )
        },
    )


@pytest.mark.usefixtures("branched_repositories")
@pytest.mark.asyncio(loop_scope="session")
async def test_registered_repository_shows_branch_filters_by_it_and_creates_with_it(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    _write_entry(harness, "stored.md", _REGISTERED, branch="maint")
    _write_entry(harness, "legacy.md", _REGISTERED)
    _write_entry(harness, "plain.md", _PLAIN)
    await page.goto(harness.base_url + "/")
    await _wait_create_candidates(page)
    rows = page.locator("#entry-list .entry-row")
    await rows.filter(has_text="plain.md").wait_for(state="visible")

    badges = page.locator("#entry-list .branch-badge")
    await playwright.async_api.expect(badges).to_have_count(2)
    await playwright.async_api.expect(rows.filter(has_text="stored.md").locator(".branch-badge")).to_have_text("maint")
    await playwright.async_api.expect(rows.filter(has_text="legacy.md").locator(".branch-badge")).to_have_text("develop")
    await playwright.async_api.expect(rows.filter(has_text="plain.md").locator(".branch-badge")).to_have_count(0)

    branch_filter = page.locator("#target-branch-filter")
    await playwright.async_api.expect(branch_filter).to_be_hidden()
    await page.get_by_label("条件検索").check()
    await playwright.async_api.expect(branch_filter).to_be_visible()
    await branch_filter.select_option("maint")
    await playwright.async_api.expect(rows).to_have_count(1)
    await playwright.async_api.expect(rows.first).to_contain_text("stored.md")

    await page.get_by_role("button", name="新規追加").click()
    create_dialog = page.get_by_role("dialog", name="新規追加")
    await create_dialog.wait_for(state="visible")
    branch_choice = create_dialog.locator("#create-branch")
    await playwright.async_api.expect(branch_choice).to_be_hidden()
    await playwright.async_api.expect(create_dialog.locator(f'#create-target option[value="{_PLAIN}"]')).to_have_count(0)
    await create_dialog.locator("#create-target").select_option(_REGISTERED)
    await playwright.async_api.expect(branch_choice).to_be_visible()
    await create_dialog.locator("#create-target").select_option(_WITHOUT_BRANCHES)
    await playwright.async_api.expect(branch_choice).to_be_hidden()
    await create_dialog.locator("#create-target").select_option(_REGISTERED)
    await playwright.async_api.expect(branch_choice).to_have_value("develop")
    await branch_choice.select_option("maint")
    await create_dialog.locator("#create-content").fill("ブランチを選んだ本文")
    async with page.expect_request(lambda request: request.url.endswith("/api/entries") and request.method == "POST") as posted:
        await create_dialog.get_by_role("button", name="追加").click()
    body = (await posted.value).post_data_json
    assert body is not None
    assert body["target_branch"] == "maint"
    await create_dialog.wait_for(state="hidden")
    created = page.locator("#entry-list .entry-row").filter(has_text="ブランチを選んだ本文")
    await created.wait_for(state="visible")
    await playwright.async_api.expect(created.locator(".branch-badge")).to_have_text("maint")


@pytest.mark.asyncio(loop_scope="session")
async def test_switching_repository_after_restoring_uses_its_default_branch(
    browser_harness: _BrowserHarness, tmp_path: pathlib.Path
) -> None:
    settings = {"edit": "allow", "branches": ["maint", "develop"], "default_branch": "develop"}
    _write_config(tmp_path, {"repositories": json.dumps({_REGISTERED: settings, _PLAIN: settings})})
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    opener = page.get_by_role("button", name="新規追加")
    await opener.click()
    dialog = page.get_by_role("dialog", name="新規追加")
    target = dialog.locator("#create-target")
    branch = dialog.locator("#create-branch")
    await target.select_option(_REGISTERED)
    await branch.select_option("maint")
    await dialog.locator("#create-content").fill("対象を切り替える")

    async def reopen(repo: str, expected: str) -> None:
        await dialog.press("Escape")
        await opener.click()
        await _restore_draft(dialog)
        await playwright.async_api.expect(target).to_have_value(repo)
        await playwright.async_api.expect(branch).to_have_value(expected)

    await reopen(_REGISTERED, "maint")
    await target.select_option(_PLAIN)
    await playwright.async_api.expect(branch).to_have_value("develop")
    await reopen(_PLAIN, "develop")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_creation_keeps_destination_across_candidate_updates(
    browser_harness: _BrowserHarness, tmp_path: pathlib.Path
) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    target = page.locator("#create-target")
    branch = page.locator("#create-branch")
    dialog = page.get_by_role("dialog", name="新規追加")
    submit = dialog.get_by_role("button", name="追加")

    def configure(*branches: str) -> None:
        repos: dict[str, dict[str, object]] = {_PLAIN: {"edit": "allow"}}
        if branches:
            repos[_REGISTERED] = {"edit": "allow", "branches": branches, "default_branch": "develop"}
        _write_config(tmp_path, {"repositories": json.dumps(repos)})

    configure("develop", "maint")
    await page.goto(browser_harness.base_url + "/")
    await _wait_connected(page)
    await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    await _wait_async_condition(page, KEPT, ["/api/repos", "/api/branches"])
    async with _held(page, "**/api/repos?*") as repos_started, _held(page, "**/api/branches") as branches_started:
        await page.reload()
        await repos_started.wait()
        await branches_started.wait()
        await page.get_by_role("button", name="新規追加").click()
        await target.select_option(_REGISTERED)
        await branch.select_option("maint")
        await dialog.get_by_label("本文").fill("候補更新後の登録")
        await submit.click()
        await expect(target).to_be_focused()
        assert not browser_harness.operations.add_calls
        configure("develop", "maint", "release")
    await _wait_connected(page)
    await expect(branch.locator("option[value=release]")).to_have_count(1)
    await expect(branch).to_have_value("maint")
    await dialog.press("Escape")
    await page.get_by_role("button", name="新規追加").click()
    await _restore_draft(dialog)
    await expect(branch).to_have_value("maint")
    refresh = "document.dispatchEvent(new Event('atk-repository-settings-change'))"
    await page.set_viewport_size({"width": 320, "height": 640})
    await target.press("Tab")
    await expect(branch).to_be_focused()
    configure("develop", "release")
    async with _held(page, "**/api/repos?*") as repos_started:
        await page.evaluate(refresh)
        await repos_started.wait()
        await expect(branch.locator("option[value=maint]:enabled")).to_have_count(0)
        await expect(branch).to_have_value("maint")
        await expect(dialog.locator("#create-branch-error")).to_be_in_viewport(ratio=1)
        await submit.click()
        await expect(target).to_be_focused()
        await expect(dialog.locator("#create-target-error")).to_contain_text("取得後にもう一度追加してください")
        assert not browser_harness.operations.add_calls
    await _wait_create_candidates(page)
    await submit.click()
    await expect(branch).to_be_focused()
    await branch.select_option("release")
    await branch.focus()
    configure()
    await page.evaluate(refresh)
    await expect(target.locator(f'option[value="{_REGISTERED}"]:enabled')).to_have_count(0)
    await expect(target).to_have_value(_REGISTERED)
    await expect(target).to_be_focused()
    await submit.click()
    await expect(target).to_be_focused()
    assert not browser_harness.operations.add_calls
    configure("develop", "release", "stable")
    await page.evaluate(refresh)
    await expect(target.locator(f'option[value="{_REGISTERED}"]:enabled')).to_have_count(1)
    await expect(branch.locator("option[value=stable]")).to_have_count(1)
    await _wait_create_candidates(page)
    await submit.click()
    created = page.locator("#entry-list .entry-row").filter(has_text="候補更新後の登録").locator(".entry-select")
    filename = await created.get_attribute("data-key")
    assert filename is not None
    saved = frontmatter.parse_frontmatter(_entry_path(browser_harness.root, filename).read_text(encoding="utf-8"))
    assert saved is not None
    assert saved[0]["target_repo"] == _REGISTERED
    assert saved[0]["target_branch"] == "release"


@pytest.fixture
def plain_repository(tmp_path: pathlib.Path) -> None:
    _write_config(tmp_path, {"repositories": json.dumps({_PLAIN: {"edit": "allow"}})})


@pytest.mark.usefixtures("plain_repository")
@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_creation_waits_for_new_branch_settings(browser_harness: _BrowserHarness, tmp_path: pathlib.Path) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    await page.goto(browser_harness.base_url + "/")
    await _wait_create_candidates(page)
    await page.get_by_role("button", name="新規追加").click()
    target = page.locator("#create-target")
    branch = page.locator("#create-branch")
    await target.select_option(_PLAIN)
    await page.locator("#create-content").fill("ブランチ設定の反映")
    refresh = "document.dispatchEvent(new Event('atk-repository-settings-change'))"
    repos = {_PLAIN: {"edit": "allow", "branches": ["maint"], "default_branch": "maint"}, _REGISTERED: {"edit": "allow"}}
    _write_config(tmp_path, {"repositories": json.dumps(repos)})
    async with _held(page, "**/api/branches") as started:
        await page.evaluate(refresh)
        await started.wait()
        await expect(target.locator(f'option[value="{_REGISTERED}"]')).to_have_count(1)
        await expect(branch).to_be_hidden()
        await page.locator("#create-attachment-input").set_input_files(
            {"name": "a.txt", "mimeType": "text/plain", "buffer": b"x"}
        )
        await page.locator("#create-submit-button").click()
        await expect(page.locator("#create-target-error")).to_contain_text("取得後にもう一度追加してください")
        await expect(target).to_be_focused()
        assert not browser_harness.operations.add_calls
    await expect(branch).to_have_value("maint")
    await branch.focus()
    _write_config(tmp_path, {"repositories": json.dumps({_PLAIN: {"edit": "allow"}})})
    await page.evaluate(refresh)
    await expect(branch).to_have_attribute("aria-invalid", "true")
    await branch.press("Home")
    await expect(branch).to_be_hidden()
    await expect(target).to_be_focused()
    await _wait_create_candidates(page)
    await expect(target).to_have_value(_PLAIN)
    await expect(page.locator("#create-content")).to_have_value("ブランチ設定の反映 attachment:a.txt")
    assert not browser_harness.operations.add_calls
    await page.locator("#create-submit-button").click()
    await expect(page.locator("#create-dialog")).to_be_hidden()
    assert [path.read_bytes() for path in browser_harness.root.glob("attachments/*/a.txt")] == [b"x"]


@pytest.mark.asyncio(loop_scope="session")
async def test_unregistered_repositories_show_no_branch_ui_and_send_no_branch(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    _write_entry(harness, "plain.md", _PLAIN)
    await page.goto(harness.base_url + "/")
    await page.locator("#entry-list .entry-row").filter(has_text="plain.md").wait_for(state="visible")

    await playwright.async_api.expect(page.locator("#entry-list .branch-badge")).to_have_count(0)
    await playwright.async_api.expect(page.locator("#target-branch-filter")).to_be_hidden()
    await page.get_by_role("button", name="新規追加").click()
    create_dialog = page.get_by_role("dialog", name="新規追加")
    await create_dialog.wait_for(state="visible")
    await playwright.async_api.expect(create_dialog.locator(f'#create-target option[value="{_PLAIN}"]')).to_have_count(0)
    await create_dialog.locator("#create-content").fill(f"---\ntarget_repo: {_PLAIN}\n---\n\nブランチの無い本文")
    await playwright.async_api.expect(create_dialog.locator("#create-branch")).to_be_hidden()
    async with page.expect_request(lambda request: request.url.endswith("/api/entries") and request.method == "POST") as posted:
        await create_dialog.get_by_role("button", name="追加").click()
    body = (await posted.value).post_data_json
    assert body is not None
    assert "target_branch" not in body
    await create_dialog.wait_for(state="hidden")


@pytest.mark.asyncio(loop_scope="session")
async def test_only_missing_registered_branch_has_reason_in_list(
    browser_harness: _BrowserHarness, tmp_path: pathlib.Path
) -> None:
    harness = browser_harness
    page = harness.page
    _write_config(
        tmp_path,
        {"repositories": json.dumps({_REGISTERED: {"edit": "allow", "branches": ["maint"], "default_branch": "maint"}})},
    )
    _write_entry(harness, "removed.md", _REGISTERED, branch="old")
    _write_entry(harness, "explicit.md", _PLAIN, branch="old")
    await _observe_screen_requests(page)
    for width in [1280, 320]:
        async with _at_viewport(page, width, 800):
            await page.goto(harness.base_url + "/")
            await _wait_wi_initial_load(page)
            rows = page.locator("#entry-list .entry-row")
            removed = rows.filter(has_text="removed.md")
            explicit = rows.filter(has_text="explicit.md")
            await playwright.async_api.expect(removed).to_contain_text("branch-unregistered")
            await playwright.async_api.expect(explicit.locator(".branch-badge")).to_have_text("old")
            await playwright.async_api.expect(explicit).not_to_contain_text("branch-unregistered")
            if width == 320:
                filename = removed.get_by_role("link", name=re.compile(r"^removed\.md"))
                reason = removed.locator(".blocked-badge")
                await playwright.async_api.expect(reason).to_have_text("branch-unregistered")
                await playwright.async_api.expect(reason).to_be_in_viewport(ratio=1)
                await playwright.async_api.expect(filename).to_be_in_viewport(ratio=1)
                await removed.locator(".target-repo-cell").scroll_into_view_if_needed()
                await playwright.async_api.expect(filename).to_be_in_viewport(ratio=1)
                await filename.click()
                await playwright.async_api.expect(page.locator("#detail-dialog")).to_be_visible()
