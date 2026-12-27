import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen, config_settings, config_usage
from agent_toolkit._atk.serve.browser_drafts_order_test import _RESYNC
from agent_toolkit._atk.serve.browser_drafts_test import _AWI, _offer, _open_target
from agent_toolkit._atk.serve.browser_settings_repositories_test import _seed_shared_repository
from agent_toolkit._atk.serve.browser_settings_test import _open_setting, _remotes, isolate_observation_refresh  # noqa: F401
from agent_toolkit._atk.serve.browser_wi_order_test import _Held
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture, _BrowserHarness  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _entry_path, _restore_draft

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect
_BUDGET = "codex_payg_weekly_budget_usd"


async def _leave_and_return(page: playwright.async_api.Page, item: playwright.async_api.Locator, way: str) -> None:
    summary = item.locator(":scope > summary")
    if way == "row":
        await summary.click()
        await _expect(item).not_to_have_attribute("open", "")
        await summary.click()
        return
    if way == "group":
        groups = page.get_by_role("navigation", name="設定の分類")
        current = groups.locator("[aria-current=page]")
        name = await current.inner_text()
        await groups.get_by_role("button", name="環境", exact=True).click()
        await _expect(item).to_be_hidden()
        await groups.get_by_role("button", name=name, exact=True).click()
        return
    navigation = page.get_by_role("navigation", name="画面")
    await navigation.get_by_role("link", name="利用枠").click()
    await _expect(item).to_be_hidden()
    await navigation.get_by_role("link", name="設定").click()


@pytest.mark.cpu_limit(4.0, reason="設定の欄を3通りの閉じ方で閉じて開き、実ブラウザーで値とフォーカスを確かめる。")
@pytest.mark.parametrize("form", ["setting", "temporary", "repository", "repository-add"])
@pytest.mark.asyncio(loop_scope="session")
async def test_settings_start_clean_after_closing_without_a_reload(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    page = screen_harness.page
    _seed_shared_repository(tmp_path, monkeypatch, "github.com/example/project")
    config_usage.update_temporary(_BUDGET, "5", "2099-01-02T03:04:05+00:00")
    await screen_harness.prepare_values()
    group, selector, label, value = {
        "setting": ("serve", '[data-setting="serve_port"]', "browser-test", "54003"),
        "temporary": ("temporary", '[data-temporary-host=""]', "until", "2099-03-04T05:06:07"),
        "repository": ("repos", '[data-repository="github.com/example/project"]', "platforms", "linux"),
        "repository-add": ("repos", "[data-repository-add]", "branches", "develop"),
    }[form]
    item = page.locator(selector)
    field = item.get_by_label(label, exact=True)
    await page.goto(f"{screen_harness.base_url}/settings?group={group}")
    await item.locator(":scope > summary").click()
    saved = await field.input_value()
    assert saved != value
    for way in ("row", "group", "screen"):
        await field.fill(value)
        await _leave_and_return(page, item, way)
        await _expect(field).to_have_value(saved)
        await _expect(_offer(item)).to_be_visible()
        if form in ("setting", "repository"):
            await _expect(item.locator(".settings-draft-state")).to_be_hidden()
        await _restore_draft(item)
        await _expect(field).to_have_value(value)
        await _expect(field).to_be_focused()
    await field.fill(saved)
    await _leave_and_return(page, item, "row")
    await _expect(_offer(item)).to_have_count(0)


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="保存の応答を止めた間に行を閉じ、成功と拒否の後を実ブラウザーで確かめる。")
@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_setting_closed_while_saving_shows_the_result(screen_harness: _ScreenHarness, refused: bool) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings?group=serve")
    item = page.locator('[data-setting="serve_port"]')
    await _open_setting(item)
    field = item.locator("input").first
    held = _Held("POST", {"status": 400, "json": {"error": "合成の理由"}} if refused else None)
    await page.route("**/api/settings", held)
    await field.fill("54003")
    await item.get_by_role("button", name="保存", exact=True).click()
    await held.started.wait()
    await item.locator(":scope > summary").click()
    await _expect(item).not_to_have_attribute("open", "")
    held.release.set()
    await item.locator(":scope > summary").click()
    result = item.locator(".settings-row-result" if refused else ".settings-item-result")
    await _expect(result).to_contain_text("合成の理由" if refused else "保存しました。")
    await _expect(field).to_have_value("54003")
    await _expect(_offer(item)).to_have_count(0)
    if refused:
        await _expect(item.locator(".settings-draft-state")).to_be_visible()
    else:
        assert config_settings.load_config()["serve_port"] == "54003"


@pytest.mark.cpu_limit(3.0, reason="2ホストの行の片方だけを保存し、実ブラウザーともう片方の保存先で確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_saving_one_host_does_not_save_the_value_left_for_another(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remotes = _remotes(tmp_path, monkeypatch, ("alpha", "beta"))
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings?group=serve")
    item = page.locator('[data-setting="serve_host"]')
    await _open_setting(item)
    await _expect(item.get_by_label("beta")).to_have_value("beta-host")
    await item.get_by_label("beta").fill("beta-left")
    await _leave_and_return(page, item, "row")
    await item.get_by_label("alpha").fill("alpha-new")
    await item.get_by_role("button", name="保存", exact=True).click()
    await _expect(item.locator(".settings-item-result")).to_have_text("保存しました。")
    assert remotes.updates == [("alpha", {"action": "set", "key": "serve_host", "value": "alpha-new"})]
    await _restore_draft(item)
    await _expect(item.get_by_label("beta")).to_have_value("beta-left")
    await _expect(item.get_by_label("alpha")).to_have_value("alpha-new")


@pytest.mark.cpu_limit(3.0, reason="リポジトリの行を編集中に別の欄が外部で変わる順序を、実ブラウザーと保存先で確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_field_changed_elsewhere_follows_the_saved_value_and_does_not_keep_the_row(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "github.com/example/project"
    page = screen_harness.page
    _seed_shared_repository(tmp_path, monkeypatch, repo)
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings?group=repos")
    item = page.locator(f'[data-repository="{repo}"]')
    await _open_setting(item)
    platforms, edit = (item.get_by_label(name, exact=True) for name in ("platforms", "edit"))
    saved = await platforms.input_value()
    await platforms.fill("windows")
    config_screen.update_settings({"action": "repo", "operation": "set", "repo": repo, "edit": "awi"})
    await screen_harness.prepare_values()
    await page.evaluate(_RESYNC)
    await _expect(edit).to_have_value("awi")
    await _expect(platforms).to_have_value("windows")
    await _expect(item).not_to_contain_text("保存値が変わりました")
    await _leave_and_return(page, item, "row")
    await _expect(platforms).to_have_value(saved)
    await _expect(edit).to_have_value("awi")
    await _expect(item.locator(".settings-draft-state")).to_be_hidden()
    await _expect(_offer(item)).to_be_visible()
    await item.get_by_label("short_name", exact=True).fill("略称")
    await item.get_by_role("button", name="保存", exact=True).click()
    await _expect(item).to_contain_text("保存しました。")
    stored = config_settings.repository_settings(check_paths=False)[repo]
    assert stored["short_name"] == "略称"
    assert stored["edit"] == "awi"
    assert stored["platforms"] == ["linux", "windows"]


@routed_responses
@pytest.mark.cpu_limit(3.0, reason="保存の応答を止めた間に別の欄が外部で変わる順序を、実ブラウザーで確かめる。")
@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_field_changed_elsewhere_while_saving_follows_the_saved_value(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    repo = "github.com/example/project"
    page = screen_harness.page
    _seed_shared_repository(tmp_path, monkeypatch, repo)
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings?group=repos")
    item = page.locator(f'[data-repository="{repo}"]')
    await _open_setting(item)
    platforms, edit = (item.get_by_label(name, exact=True) for name in ("platforms", "edit"))
    held = _Held("POST", {"status": 400, "json": {"error": "合成の理由"}} if refused else None)
    await page.route("**/api/settings", held)
    await platforms.fill("windows")
    await item.get_by_role("button", name="保存", exact=True).click()
    await held.started.wait()
    config_screen.update_settings({"action": "repo", "operation": "set", "repo": repo, "edit": "awi"})
    await screen_harness.prepare_values()
    await page.evaluate(_RESYNC)
    await _expect(edit).to_have_value("awi")
    held.release.set()
    await _expect(item).to_contain_text("合成の理由" if refused else "保存しました。")
    await _expect(edit).to_have_value("awi")
    await _expect(platforms).to_have_value("windows")
    state = item.locator(".settings-draft-state")
    await (_expect(state).to_be_visible() if refused else _expect(state).to_be_hidden())
    if refused:
        await _leave_and_return(page, item, "row")
        await _expect(platforms).not_to_have_value("windows")
        await _expect(_offer(item)).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_secret_stays_in_the_field_because_it_cannot_be_restored(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings?group=connections")
    item = page.locator('[data-setting="gemini_payg_api_key"]')
    await _open_setting(item)
    field = item.locator("input").first
    await field.fill("fake-secret")
    await _leave_and_return(page, item, "row")
    await _expect(field).to_have_value("fake-secret")
    await _expect(item.locator(".settings-draft-state")).to_be_visible()
    await _expect(_offer(item)).to_have_count(0)


@pytest.mark.cpu_limit(2.0, reason="依頼文を、タブの往復と画面の移動の前後で実ブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_request_stays_between_tabs_and_starts_empty_after_leaving(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/process-loop")
    navigation = page.get_by_role("navigation", name="画面")
    panel, text = page.locator("#process-loop-intervene"), page.locator("#process-loop-intervene-text")
    await page.locator("#process-loop-intervene-button").click()
    await text.fill("レーン2を止めて")
    await page.locator("#process-loop-log-button").click()
    await _expect(text).to_be_hidden()
    await page.locator("#process-loop-intervene-button").click()
    await _expect(text).to_have_value("レーン2を止めて")
    await navigation.get_by_role("link", name="利用枠").click()
    await navigation.get_by_role("link", name="process-loop").click()
    await page.locator("#process-loop-intervene-button").click()
    await _expect(text).to_have_value("")
    await _restore_draft(panel)
    await _expect(text).to_have_value("レーン2を止めて")
    await _expect(text).to_be_focused()


@pytest.mark.cpu_limit(4.0, reason="WIの5つの欄を、読み直さずに閉じて開き、実ブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_wi_fields_start_clean_after_closing_without_a_reload(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    _entry_path(browser_harness.root, "target.md").write_text(_AWI, encoding="utf-8")
    detail = await _open_target(browser_harness)
    await detail.locator("#detail-close-button").click()
    for name, opener, selector in (
        ("target.md", "#edit-button", "#edit-content"),
        ("target.md", "#user-comment-button", "#user-comment-input"),
        ("target.md", "#adopt-button", "#decision-note"),
        ("target.md", "#reject-button", "#decision-note"),
        ("question.md", "", "#answer-input"),
        ("", "#create-button", "#create-content"),
    ):
        dialog = detail if name else page.locator("#create-dialog")
        field = dialog.locator(selector)
        close = dialog.locator("#detail-close-button" if name else "#create-close-button")

        async def start(name: str = name, opener: str = opener, field: playwright.async_api.Locator = field) -> None:
            if name:
                await page.locator(f'.entry-select[data-key="{name}"]').click()
                await _expect(detail).to_be_visible()
                await _expect(detail.locator("#detail-filename")).to_have_text(name)
                await detail.locator("#detail-more").evaluate("node => node.open = true")
            if opener:
                await page.locator(opener).click()
            await _expect(field).to_be_visible()

        await start()
        saved = await field.input_value()
        await field.fill(saved + "書きかけ")
        for _ in range(2):
            await close.click()
            await _expect(dialog).to_be_hidden()
            await start()
            await _expect(field).to_have_value(saved)
            await _expect(_offer(dialog)).to_be_visible()
        await _restore_draft(dialog)
        await _expect(field).to_have_value(saved + "書きかけ")
        await _expect(field).to_be_focused()
        await close.click()
        await _expect(dialog).to_be_hidden()
