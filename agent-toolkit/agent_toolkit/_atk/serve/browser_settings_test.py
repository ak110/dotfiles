import asyncio
import copy
import json
import os
import pathlib
import re
import subprocess
import threading

import playwright.async_api
import pytest

from agent_toolkit._atk import (
    config,
    config_repository_readers,
    config_screen,
    config_settings,
    config_stage_models,
    config_usage,
    usage_refresh,
)
from agent_toolkit._atk.serve import settings_routes
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import assert_aligned, element_boxes
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401  # pylint: disable=unused-import

pytestmark = [pytest.mark.browser]


@pytest.fixture(autouse=True)
def isolate_observation_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: [])


@pytest.mark.asyncio(loop_scope="session")
async def test_repository_short_name_save_refreshes_existing_work_list(screen_harness: _ScreenHarness) -> None:
    repo = "github.com/example/long-name"
    config_screen.update_settings({"action": "repo", "operation": "add", "repo": repo, "edit": "awi"})
    path = wi_entry_files.entry_path(screen_harness.root.parent, "repo-name.md")
    path.write_text(f"---\ntype: awi\nstate: inbox\ntarget_repo: {repo}\n---\n\n# Repository\n", encoding="utf-8")
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/")
    row = page.locator(".entry-row:has(a[data-key='repo-name.md']) .target-repo-cell")
    await expect(row).to_have_text("long-name")
    for saved, shown in (("運用", "運用"), ("", "long-name")):
        await page.locator(".app-nav:visible").get_by_role("link", name="設定", exact=True).click()
        await page.get_by_role("navigation", name="設定の分類").get_by_text("リポジトリ", exact=True).click()
        repository = page.locator(f'[data-repository="{repo}"]')
        if not await repository.evaluate("node => node.open"):
            await _open_setting(repository)
        await repository.get_by_label("short_name", exact=True).fill(saved)
        await repository.get_by_role("button", name="保存", exact=True).click()
        await expect(repository.locator(".settings-item-result")).to_have_text("保存しました。")
        await page.locator(".app-nav:visible").get_by_role("link", name="ワークアイテム", exact=True).click()
        await expect(row).to_have_text(shown)


@pytest.mark.parametrize("width", (1280, 320))
@pytest.mark.asyncio(loop_scope="session")
async def test_shared_short_name_ignores_reader_block_but_registration_does_not(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    repo = "github.com/example/long-name"
    notes, shared = _seed_shared_repository(tmp_path, monkeypatch, repo)
    monkeypatch.setattr(config_repository_readers, "_prepare", lambda: config_repository_readers._ReaderReadiness.LEGACY_IN_USE)
    suffix = f"093611-{width}"
    entry = wi_entry_files.entry_path(screen_harness.root.parent, "repo-boundary.md")
    entry.write_text(f"---\ntype: awi\nstate: inbox\ntarget_repo: {repo}\n---\n\n# Repository\n", encoding="utf-8")
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 820})
    await page.goto(screen_harness.base_url + "/settings")
    categories = page.get_by_role("navigation", name="設定の分類")
    picker = categories.get_by_label("分類", exact=True)
    await playwright.async_api.expect(categories).to_be_visible()
    if await picker.is_visible():
        await picker.select_option("repos")
    else:
        await categories.get_by_role("button", name="リポジトリ", exact=True).click()
    item = page.locator(f'[data-repository="{repo}"]')
    await _open_setting(item)
    name = item.get_by_label("short_name", exact=True)
    permission = item.get_by_label("edit", exact=True)
    save = item.get_by_role("button", name="保存", exact=True)
    result = item.locator(".settings-item-form > [data-row-result]")
    outcome = item.locator(".settings-item-result")
    expect = playwright.async_api.expect
    await name.fill("業務")
    await permission.select_option("awi")
    response_allowed = asyncio.Event()

    async def wait_before_saving(route: playwright.async_api.Route) -> None:
        if route.request.method == "POST":
            await response_allowed.wait()
        await route.continue_()

    await page.route("**/api/settings", wait_before_saving)
    try:
        await save.focus()
        await save.evaluate("button => button.parentElement.scrollIntoView({block: 'end'})")
        await save.press("Enter")
        await expect(outcome).to_have_text("保存中")
        await expect(save).to_be_focused()
        # pyfltr: allow-comment 保存の行を下端へ寄せたまま、保存中の表示とボタンが表示域に収まることを確かめる。
        # pyfltr: allow-comment 小数の高さとスクロール位置の丸めによる1px未満の欠けだけを許し、別の行へ落ちる退行は検出する。
        for element in (outcome, save):
            box = await element.evaluate("node => ({...node.getBoundingClientRect().toJSON(), viewport: innerHeight})")
            assert box["top"] >= -1 and box["bottom"] <= box["viewport"] + 1, box
        await _screenshot(page, f"{suffix}-pending")
    finally:
        response_allowed.set()
    await expect(result).to_contain_text("登録の変更を保留しました")
    await page.unroute("**/api/settings", wait_before_saving)
    await expect(result).to_contain_text("旧版を使う作業が残っています")
    await expect(result).to_contain_text("登録の変更をやり直す")
    await expect(result).to_contain_text("短縮名も保存していません")
    await expect(name).to_have_value("業務")
    await expect(result).to_be_in_viewport()
    await expect(save).to_be_focused()
    await expect(save).to_be_in_viewport(ratio=1)
    await _screenshot(page, f"{suffix}-blocked")

    await permission.select_option("allow")
    await save.press("Enter")
    await expect(outcome).to_have_text("保存しました。")
    await expect(result).to_have_text("")
    await _screenshot(page, f"{suffix}-saved")
    await page.goto(screen_harness.base_url + "/")
    await expect(page.locator(".entry-row:has(a[data-key='repo-boundary.md']) .target-repo-cell")).to_have_text("業務")
    assert (notes / config_settings.SHARED_SETTINGS_FILENAME).read_text(encoding="utf-8") == shared


def _seed_shared_repository(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, repo: str) -> tuple[pathlib.Path, str]:
    remote = git.init_bare_repository(tmp_path / "notes.git")
    shared = json.dumps({"repositories": json.dumps({repo: {"edit": "allow"}})})
    notes = git.init_repository(
        tmp_path / "notes",
        initial_branch="main",
        origin=str(remote),
        files={config_settings.SHARED_SETTINGS_FILENAME: shared},
        commit_message="seed",
    )
    git.run_git(notes, "push", "-u", "origin", "main")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    return notes, shared


async def _open_setting(row: playwright.async_api.Locator) -> None:
    summary = row.locator(":scope > summary")
    await playwright.async_api.expect(summary).to_be_visible()
    if await row.get_attribute("open") is None:
        await summary.click()
    await playwright.async_api.expect(row).to_have_attribute("open", "")


@pytest.mark.parametrize("mobile", [False, True])
@pytest.mark.cpu_limit(1.5, reason="実ブラウザーで3分類の設定配置と検索結果を、PC・モバイルの両方で確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_related_settings_share_a_purpose_page(screen_harness: _ScreenHarness, mobile: bool) -> None:
    page = screen_harness.page
    if mobile:
        await page.set_viewport_size({"width": 390, "height": 844})
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await expect(page.locator('[data-setting="weekly_research_x_env"]')).to_have_count(1)
    for title, group, keys in (
        (
            "週次・自動実行",
            "automation",
            [
                "weekly_research_auto_start",
                "weekly_research_x_api",
                "weekly_research_x_env",
                "weekly_meta_auto_start",
                "session_review_auto_start",
            ],
        ),
        ("工程別モデル", "models", ["execute_model"]),
        ("接続・資格情報", "connections", ["claude_credits_env", "codex_payg_provider"]),
        ("環境", "other", ["agents_concurrency"]),
    ):
        if mobile:
            await page.locator("#settings-group-picker").select_option(label=title)
        else:
            await page.get_by_role("navigation", name="設定の分類").get_by_role("button", name=title, exact=True).click()
        for key in keys:
            await expect(page.locator(f'#settings-group-{group} [data-setting="{key}"]')).to_be_visible()
    await expect(page.locator('[data-setting$="_payg_weekly_budget_usd"]')).to_have_count(0)
    await page.locator("#settings-search").fill("weekly_research_x")
    rows = page.locator("[data-setting]:visible")
    await expect(rows).to_have_count(2)
    assert set(await rows.evaluate_all("rows => rows.map(row => row.dataset.setting)")) == {
        "weekly_research_x_api",
        "weekly_research_x_env",
    }


@pytest.mark.cpu_limit(1.5, reason="実ブラウザーで工程別モデルの並びと別枠の配置を確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_stage_models_are_listed_top_down_before_model_options(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_role("button", name="工程別モデル", exact=True).click()
    models = page.locator("#settings-group-models")
    await playwright.async_api.expect(models.locator('[data-setting="write_model"]')).to_be_visible()
    assert await models.locator("[data-setting]").evaluate_all("rows => rows.map(row => row.dataset.setting)") == [
        "orchestrate_model",
        "execute_model",
        "review_model",
        "review_fast_model",
        "chores_model",
        "chores_fast_model",
        "write_model",
    ]


@pytest.mark.cpu_limit(1.0, reason="実サーバーでの入力検証、保存後の実効値、再読み込み後の設定値を確認する。")
@pytest.mark.asyncio(loop_scope="session")
async def test_settings_shows_supported_keys_and_saves_with_cli_validation(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SERVE_PORT", "54001")
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    ordinary_keys = (
        config_settings.MUTABLE_KEY_DEFAULTS.keys()
        - {
            "repositories",
            "progress_report_argv",
            "progress_report_minutes",
            "account_settings",
        }
        - config_settings.PAYG_BUDGET_KEYS
        - config_settings.ACCOUNT_SETTING_ENGINE.keys()
    )
    rows = page.locator("[data-setting]")
    await playwright.async_api.expect(rows).to_have_count(len(ordinary_keys))
    assert set(await rows.evaluate_all("elements => elements.map(row => row.dataset.setting)")) == ordinary_keys
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    port = page.locator('[data-setting="serve_port"]')
    await playwright.async_api.expect(port.get_by_label("browser-test", exact=True)).to_be_hidden()
    await _open_setting(port)
    await playwright.async_api.expect(port.get_by_label("browser-test", exact=True)).to_have_attribute("inputmode", "numeric")
    await playwright.async_api.expect(port.get_by_text(re.compile("1[～〜]65535"))).to_have_count(0)
    source = port.get_by_text("実効値: 54001（AGENT_TOOLKIT_CONFIG_SERVE_PORT）", exact=False)
    await playwright.async_api.expect(source).to_be_visible()
    await port.get_by_label("browser-test", exact=True).fill("65536")
    await port.get_by_role("button", name="保存").click()
    await playwright.async_api.expect(port.get_by_role("alert")).to_contain_text("65535")
    assert "serve_port" not in config_settings.load_config()
    model = page.locator('[data-setting="execute_model"]')
    draft = model.get_by_label("browser-test", exact=True)
    await page.get_by_role("navigation", name="設定の分類").get_by_text("工程別モデル", exact=True).click()
    await playwright.async_api.expect(model.locator(":scope > summary strong")).to_have_text("execute_model")
    summary = model.locator(":scope > summary")
    await summary.focus()
    await playwright.async_api.expect(summary).to_have_accessible_description(re.compile("実装を担当するモデル候補"))
    await summary.press("Enter")
    await draft.focus()
    await playwright.async_api.expect(draft).to_have_accessible_description(re.compile("実装を担当するモデル候補"))
    await draft.fill("codex:sol/high")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    await port.get_by_label("browser-test", exact=True).fill("54002")
    await port.get_by_role("button", name="保存").click()
    expect = playwright.async_api.expect
    await expect(port.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(port.get_by_label("browser-test", exact=True)).to_have_value("54002")
    await expect(port.get_by_role("alert")).to_have_count(0)
    port_note = port.locator(".settings-row-note")
    await expect(port_note).to_contain_text("実効値: 54001（AGENT_TOOLKIT_CONFIG_SERVE_PORT）")
    assert config_settings.load_config()["serve_port"] == "54002"
    assert config.resolve_mutable_setting("serve_port") == "54001"
    await expect(port.locator(":scope > summary")).to_contain_text("54001")
    await expect(draft).to_have_value("codex:sol/high")
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_SERVE_PORT")
    await page.reload()
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    await expect(port.locator(":scope > summary")).to_contain_text("54002")


@pytest.mark.parametrize("mobile", [False, True])
@pytest.mark.cpu_limit(1.0, reason="実サーバーで既定値と異なる値と既定値の保存を往復させる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_saving_the_default_value_removes_the_saved_value(screen_harness: _ScreenHarness, mobile: bool) -> None:
    # pyfltr: allow-comment 既定値へ戻すには既定値を入力して保存する。保存値か既定値かの区別は画面に出さない。
    config.save_mutable_settings({"agents_concurrency": "2.5x"})
    default = config_settings.MUTABLE_KEY_DEFAULTS["agents_concurrency"]
    expect = playwright.async_api.expect
    page = screen_harness.page
    if mobile:
        await page.set_viewport_size({"width": 320, "height": 640})
    await page.goto(screen_harness.base_url + "/settings")
    if mobile:
        await page.get_by_role("combobox", name="分類", exact=True).select_option(label="環境")
    else:
        await page.get_by_role("navigation", name="設定の分類").get_by_text("環境", exact=True).click()
    row = page.locator('[data-setting="agents_concurrency"]')
    await _open_setting(row)
    note = row.locator(".settings-row-note")
    await expect(note).to_be_hidden()
    await expect(row.get_by_role("button", name="既定値に戻す", exact=True)).to_have_count(0)
    await expect(row).to_contain_text(f"既定値: {default}")
    field = row.get_by_label("browser-test", exact=True)
    await expect(field).to_have_value("2.5x")
    await field.fill(default)
    await row.get_by_role("button", name="保存").click()
    await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(note).to_be_hidden()
    await expect(field).to_have_value(default)
    assert "agents_concurrency" not in config_settings.load_config()


@pytest.mark.cpu_limit(2.5, reason="実サーバーで優先元の付与と解除を往復させて表示を5回読み直す（CPU実測1.87秒）。")
@pytest.mark.asyncio(loop_scope="session")
async def test_override_with_the_default_value_is_not_shown_as_following_the_default(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    expect = playwright.async_api.expect
    page = screen_harness.page
    concurrency = config_settings.MUTABLE_KEY_DEFAULTS["agents_concurrency"]
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY", concurrency)
    config_usage.update_temporary("claude_code_mode", config_settings.MUTABLE_KEY_DEFAULTS["claude_code_mode"], None)
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("環境", exact=True).click()
    for key, source in (("agents_concurrency", "AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY"), ("claude_code_mode", "一時指定")):
        row = page.locator(f'[data-setting="{key}"]')
        await _open_setting(row)
        note = row.locator(".settings-row-note")
        await expect(note).to_contain_text(f"（{source}）")
        await expect(note).not_to_contain_text("既定値に従う")
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY")
    config_usage.update_temporary(None, None, None)
    config.save_mutable_settings({"agents_concurrency": "2x"})
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY", concurrency)
    await page.reload()
    await page.get_by_role("navigation", name="設定の分類").get_by_text("環境", exact=True).click()
    row = page.locator('[data-setting="agents_concurrency"]')
    await _open_setting(row)
    await expect(row.locator(".settings-row-note")).to_have_text(
        f"実効値: {concurrency}（AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY）"
    )
    await row.get_by_label("browser-test", exact=True).fill(concurrency)
    await row.get_by_role("button", name="保存").click()
    await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(row.locator(".settings-row-note")).to_have_text(
        f"実効値: {concurrency}（AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY）"
    )
    assert "agents_concurrency" not in config_settings.load_config()
    await row.get_by_label("browser-test", exact=True).fill("2x")
    await row.get_by_role("button", name="保存").click()
    await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    await row.get_by_label("browser-test", exact=True).fill(concurrency)
    await row.get_by_role("button", name="保存").click()
    await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(row.locator(".settings-row-note")).to_have_text(
        f"実効値: {concurrency}（AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY）"
    )
    config.save_mutable_settings({"agents_concurrency": "2.5x"})
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY", "3x")
    await page.reload()
    await page.get_by_role("navigation", name="設定の分類").get_by_text("環境", exact=True).click()
    row = page.locator('[data-setting="agents_concurrency"]')
    await _open_setting(row)
    await row.get_by_label("browser-test", exact=True).fill(concurrency)
    await row.get_by_role("button", name="保存").click()
    await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(row.get_by_role("alert")).to_have_count(0)
    await expect(row.locator(".settings-row-note")).to_have_text("実効値: 3x（AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY）")
    assert "agents_concurrency" not in config_settings.load_config()
    config.save_mutable_settings({"agents_concurrency": "2.5x"})
    await page.reload()
    await page.get_by_role("navigation", name="設定の分類").get_by_text("環境", exact=True).click()
    await _open_setting(row)
    await row.get_by_label("browser-test", exact=True).fill(concurrency)
    await row.get_by_role("button", name="保存").click()
    await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(row.get_by_role("alert")).to_have_count(0)
    assert "agents_concurrency" not in config_settings.load_config()
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY")
    await page.reload()
    await page.get_by_role("navigation", name="設定の分類").get_by_text("環境", exact=True).click()
    for key in ("agents_concurrency", "claude_code_mode"):
        row = page.locator(f'[data-setting="{key}"]')
        await _open_setting(row)
        await expect(row.locator(".settings-row-note")).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_settings_save_notice_is_visible_at_bottom_of_narrow_screen(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    await page.set_viewport_size({"width": 320, "height": 360})
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("combobox", name="分類", exact=True).select_option(label="atk serve")
    port = page.locator('[data-setting="serve_port"]')
    await port.locator(":scope > summary").focus()
    await page.keyboard.press("Enter")
    await port.get_by_label("browser-test", exact=True).fill("54002")
    save = port.get_by_role("button", name="保存")
    await save.focus()
    await save.evaluate("(button) => { button.closest('main').scrollTop += button.getBoundingClientRect().bottom - 345; }")
    await page.keyboard.press("Enter")
    notice = port.locator(".settings-item-result")
    await playwright.async_api.expect(notice).to_have_text("保存しました。")
    await playwright.async_api.expect(notice).to_be_in_viewport()
    await playwright.async_api.expect(save).to_be_focused()
    summary = port.locator(":scope > summary")
    await playwright.async_api.expect(summary).to_contain_text("次回起動: 54002")
    await summary.click()
    await playwright.async_api.expect(summary).to_contain_text("次回起動: 54002")


@pytest.mark.real_host
@pytest.mark.cpu_limit(1.5, reason="設定の複数操作を隔離した実サーバーとブラウザーで確かめる（途中までのCPU実測0.719秒）。")
@pytest.mark.asyncio(loop_scope="session")
async def test_settings_temporary_repository_and_array_operations(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")

    nav = page.get_by_role("navigation", name="設定の分類")
    await nav.get_by_text("atk serve", exact=True).click()
    hosts = page.locator('[data-setting="remote_hosts"]')
    await _open_setting(hosts)
    await hosts.get_by_label("browser-test", exact=True).fill("example-host")
    await hosts.get_by_role("button", name="保存", exact=True).click()
    await playwright.async_api.expect(hosts.locator(":scope > summary")).to_contain_text("example-host")
    assert config_settings.load_config()["remote_hosts"] == '["example-host"]'
    await hosts.get_by_label("browser-test", exact=True).fill("")
    await hosts.get_by_role("button", name="保存", exact=True).click()
    await playwright.async_api.expect(hosts.locator(":scope > summary")).to_contain_text("[]")

    await nav.get_by_text("リポジトリ", exact=True).click()
    repos = page.locator("#settings-group-repos")
    await repos.get_by_text("リポジトリを追加", exact=True).click()
    await repos.get_by_label("repo", exact=True).fill("github.com/example/project")
    await repos.get_by_role("button", name="追加", exact=True).click()
    existing = repos.locator('[data-repository="github.com/example/project"]')
    await _open_setting(existing)
    await existing.get_by_label("edit", exact=True).select_option("awi")
    short_name = existing.get_by_label("short_name", exact=True)
    result = existing.locator(".settings-item-result")
    await short_name.fill("短い名前")
    await existing.get_by_role("button", name="保存", exact=True).click()
    await playwright.async_api.expect(result).to_have_text("保存しました。")
    assert "github.com/example/project" in config_settings.load_config()["repositories"]
    assert config_settings.repository_settings()["github.com/example/project"]["short_name"] == "短い名前"
    await short_name.fill("")
    await existing.get_by_role("button", name="保存", exact=True).click()
    await playwright.async_api.expect(result).to_have_text("保存しました。")
    assert "short_name" not in config_settings.repository_settings()["github.com/example/project"]
    page.once("dialog", lambda dialog: dialog.accept())
    await existing.get_by_role("button", name="登録を削除").click()
    await playwright.async_api.expect(existing).to_have_count(0)

    await nav.get_by_text("一時指定", exact=True).click()
    temporary = page.locator('[data-temporary-host=""]')
    await _open_setting(temporary)
    await temporary.get_by_label("key", exact=True).select_option("claude_code_mode")
    value = temporary.get_by_label("value", exact=True)
    await value.select_option("false")
    await temporary.get_by_label("until", exact=True).fill("2099-01-01T00:00")
    await temporary.get_by_role("button", name="一時指定を保存").click()
    key = page.locator('[data-setting="claude_code_mode"]')
    await playwright.async_api.expect(key.locator(":scope > summary")).to_contain_text("false")
    await playwright.async_api.expect(key).to_contain_text("実効値: false（一時指定）")
    temporary = page.locator('[data-temporary-host=""]')
    await temporary.get_by_role("button", name="一時指定を全解除").click()
    await playwright.async_api.expect(key.locator(":scope > summary")).to_contain_text("true")


@pytest.mark.asyncio(loop_scope="session")
async def test_settings_engine_order_shows_reordered_candidates_and_applies(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    nav = page.get_by_role("navigation", name="設定の分類")
    await nav.get_by_text("工程別モデル", exact=True).click()
    engine_order = page.locator("[data-engine-order]")
    # engine-orderは*_modelの並びを切り替えるため、別系統の設定より前の最後の*_modelの直後に並ぶ。 pyfltr: allow-comment
    assert await page.locator(".settings-engine-orders").evaluate(
        """block => {
            const previous = block.previousElementSibling?.dataset.setting ?? "";
            const following = [...block.parentElement.querySelectorAll(":scope > [data-setting]")]
                .filter(row => block.compareDocumentPosition(row) & Node.DOCUMENT_POSITION_FOLLOWING)
                .map(row => row.dataset.setting);
            return previous.endsWith("_model") && following.every(key => !key.endsWith("_model"));
        }"""
    )
    await engine_order.locator("summary").click()
    order = engine_order.get_by_label("engine-order")
    await order.select_option("claude-primary")
    execute_row = engine_order.locator('tr[data-engine-order-key="execute_model"]')
    after = execute_row.locator("td")
    expected = config_settings.ENGINE_ORDERS["claude-primary"]["execute_model"]
    current = tuple(entry.split(":", 1)[0] for entry in config_settings.MODEL_DEFAULTS["execute_model"].split(","))
    assert expected != current
    await playwright.async_api.expect(after).to_contain_text(" → ".join(expected))
    await playwright.async_api.expect(after).to_have_class("engine-order-changed")
    await playwright.async_api.expect(after.get_by_text("変更あり", exact=True)).to_be_visible()
    await playwright.async_api.expect(engine_order.get_by_role("columnheader", name="適用後（未適用）")).to_be_visible()
    await playwright.async_api.expect(engine_order.get_by_role("columnheader", name="今")).to_have_count(0)
    assert not config_settings.load_config()
    apply = engine_order.get_by_role("button", name="適用")
    await apply.focus()
    await apply.press("Enter")
    await playwright.async_api.expect(engine_order.get_by_role("status")).to_have_text("claude-primary を保存しました。")
    await playwright.async_api.expect(apply).to_be_disabled()
    await playwright.async_api.expect(apply).to_be_focused()
    assert all(
        config.resolve_mutable_setting(name) == value
        for name, value in config_settings.ENGINE_ORDER_MODELS["claude-primary"].items()
    )
    await playwright.async_api.expect(engine_order.locator("td.engine-order-changed")).to_have_count(0)
    await playwright.async_api.expect(engine_order.get_by_role("columnheader", name="適用後", exact=True)).to_be_visible()
    await order.select_option("codex-balanced")
    await playwright.async_api.expect(engine_order.get_by_role("columnheader", name="適用後（未適用）")).to_be_visible()
    await playwright.async_api.expect(engine_order.get_by_role("status")).to_have_text("claude-primary を保存しました。")


@pytest.mark.asyncio(loop_scope="session")
async def test_settings_lists_only_the_host_model_catalogs(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_stage_models, "refresh_model_catalogs", lambda: None)
    monkeypatch.setattr(
        config_screen.model_catalog, "cached", lambda engine: {"catalog-model": ["high"]} if engine == "codex" else None
    )
    remotes = _remotes(tmp_path, monkeypatch, ("other-host", "offline"))
    remotes.failures["offline"] = OSError("offline")
    local = remotes.local

    def remote(host, **kwargs):
        data, _runner = remotes.snapshot(host, **kwargs)
        data["model_candidate_engines"] = list(local["model_candidate_engines"])
        data["model_candidates"] = {"agy": ["other-model"]}
        return data, lambda *_args: subprocess.CompletedProcess([], 1, b"", b"")

    monkeypatch.setattr(settings_routes, "_remote_snapshot", remote)
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("工程別モデル", exact=True).click()
    details = page.locator("[data-model-candidates]")
    await _open_setting(details)
    await playwright.async_api.expect(details.locator("summary")).to_have_text("ホストごとに取得したモデル候補")
    await playwright.async_api.expect(details.locator("p")).to_have_text(["codex: catalog-model", "agy: other-model"])
    await playwright.async_api.expect(details.locator(".settings-row-body strong")).to_have_text(["browser-test", "other-host"])


@pytest.mark.asyncio(loop_scope="session")
async def test_settings_host_scope_and_native_deadline(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await page.get_by_role("navigation", name="設定の分類").get_by_text("一時指定", exact=True).click()
    await _open_setting(page.locator('[data-temporary-host=""]'))
    await expect(page.get_by_label("until", exact=True)).to_have_attribute("type", "datetime-local")
    await expect(page.get_by_role("heading", name="工程別モデル")).not_to_be_visible()
    await page.get_by_role("navigation", name="設定の分類").get_by_text("利用枠", exact=True).click()
    for key in ("usage_reset_permissions", "claude_auto_reset", *config_settings.ACCOUNT_SETTING_KEYS["codex"]):
        await expect(page.locator(f'[data-setting="{key}"]')).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_settings_screen_has_no_rows_for_account_settings(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "config"))
    config.save_mutable_settings({"account_settings": json.dumps({"claude:mail-a": {"claude_worker_quota_guard": "false"}})})
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/settings")
    await expect(page.locator('[data-setting="claude_code_mode"]')).to_have_count(1)
    for key in config_settings.ACCOUNT_SETTING_ENGINE:
        await expect(page.locator(f'[data-setting="{key}"]')).to_have_count(0)


class _FakeRemotes:
    def __init__(self, local: dict, hosts: dict[str, dict[str, str]]) -> None:
        self.local = local
        self.values = hosts
        self.failures: dict[str, Exception] = {}
        self.holds: dict[tuple[str, str], threading.Event] = {}
        self.updates: list[tuple[str, dict]] = []
        self.repositories: dict[str, dict] = {}

    def snapshot(self, host: str, **_kwargs: object) -> tuple[dict, None]:
        if host in self.failures:
            raise self.failures[host]
        data = copy.deepcopy(self.local)
        data.pop("model_candidate_engines", None)
        for key, value in self.values[host].items():
            data["settings"][key].update(saved=value, effective=value)
        data["repositories"] = copy.deepcopy(self.repositories.get(host, data.get("repositories", {})))
        return data, None

    def update(self, host: str, payload: dict, expected: object = None) -> None:
        current = self.snapshot(host)[0]["settings"]
        settings_routes._check_expected(payload, expected, lambda key: current[key]["saved"])  # noqa: SLF001  # pylint: disable=protected-access
        hold = self.holds.get((host, str(payload.get("value", payload.get("path")))))
        if hold is not None:
            assert hold.wait(10)
        self.updates.append((host, payload))
        if payload["action"] == "set":
            self.values[host][payload["key"]] = payload["value"]
        elif payload["action"] == "repo":
            attributes = self.repositories.setdefault(host, {}).setdefault(payload["repo"], {})
            attributes.update({name: payload[name] for name in ("path", "process_loop") if name in payload})

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings_routes, "_remote_snapshot", self.snapshot)
        monkeypatch.setattr(settings_routes, "_remote_update", self.update)


def _remotes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...]) -> _FakeRemotes:
    config_settings.save_config({"remote_hosts": json.dumps(list(names)), "serve_host": "local-host"})
    remotes = _FakeRemotes(config_screen.settings_snapshot(tmp_path), {name: {"serve_host": f"{name}-host"} for name in names})
    remotes.install(monkeypatch)
    return remotes


async def _screenshot(page: playwright.async_api.Page, name: str) -> None:
    if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
        await page.screenshot(path=pathlib.Path(directory) / f"{name}.png")


@pytest.mark.cpu_limit(1.5, reason="3ホストの入力欄の並びと、1回の保存操作での振り分けを実サーバーとブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_all_hosts_are_listed_in_one_item_and_saved_together(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remotes = _remotes(tmp_path, monkeypatch, ("alpha", "beta"))
    page = screen_harness.page
    await page.set_viewport_size({"width": 1280, "height": 900})
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    item = page.locator('[data-setting="serve_host"]')
    summary = item.locator(":scope > summary")
    await expect(summary).to_contain_text(
        "browser-test: 127.0.0.1（次回起動: local-host） · alpha: alpha-host · beta: beta-host"
    )
    await _screenshot(page, "settings-closed")
    await _open_setting(item)
    rows = item.locator("[data-host]")
    assert await rows.evaluate_all("rows => rows.map(row => row.dataset.host)") == ["", "alpha", "beta"]
    await item.get_by_label("browser-test", exact=True).fill("local-new")
    await item.get_by_label("alpha").fill("alpha-new")
    await item.get_by_label("beta").fill("beta-new")
    await expect(item.locator(".settings-draft-state")).to_be_visible()
    await _screenshot(page, "settings-host-item-open")
    await item.get_by_role("button", name="保存", exact=True).click()
    for host, _before, after in (
        ("", "local-host", "local-new"),
        ("alpha", "alpha-host", "alpha-new"),
        ("beta", "beta-host", "beta-new"),
    ):
        await expect(item.get_by_label(host or "browser-test", exact=True)).to_have_value(after)
    await expect(item.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(item.locator(".settings-draft-state")).to_be_hidden()
    assert config_settings.load_config()["serve_host"] == "local-new"
    assert sorted(remotes.updates, key=lambda update: update[0]) == [
        ("alpha", {"action": "set", "key": "serve_host", "value": "alpha-new"}),
        ("beta", {"action": "set", "key": "serve_host", "value": "beta-new"}),
    ]
    await expect(summary).to_contain_text("alpha: alpha-new · beta: beta-new")


@pytest.mark.cpu_limit(1.5, reason="保存中の操作の継続と、同じ項目への続けた保存の順序を実サーバーとブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_saving_keeps_the_screen_usable_and_the_latest_save_wins(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remotes = _remotes(tmp_path, monkeypatch, ("alpha",))
    first = threading.Event()
    remotes.holds[("alpha", "first")] = first
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    item = page.locator('[data-setting="serve_host"]')
    row = item.locator('[data-host="alpha"]')
    field = item.get_by_label("alpha")
    save = item.get_by_role("button", name="保存", exact=True)
    try:
        await _open_setting(item)
        await field.fill("first")
        await save.click()
        await expect(row).to_have_attribute("data-saving", "")
        await expect(item.locator(".settings-item-result")).to_have_text("保存中")
        await expect(item.locator('[data-host=""]')).not_to_have_attribute("data-saving", "")
        await _screenshot(page, "settings-saving")
        port = page.locator('[data-setting="serve_port"]')
        await _open_setting(port)
        await port.get_by_label("browser-test", exact=True).fill("54003")
        await port.get_by_role("button", name="保存", exact=True).click()
        await expect(port.locator(".settings-item-result")).to_have_text("保存しました。")
        await item.locator(":scope > summary").click()
        await expect(item).not_to_have_attribute("open", "")
        await _open_setting(item)
        await expect(field).to_be_editable()
        await field.fill("second")
        await save.click()
        await expect(row).to_have_attribute("data-saving", "")
    finally:
        first.set()
    await expect(item.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(field).to_have_value("second")
    await expect(row).not_to_have_attribute("data-saving", "")
    assert [payload["value"] for host, payload in remotes.updates if host == "alpha"] == ["first", "second"]
    assert config_settings.load_config()["serve_port"] == "54003"


@pytest.mark.asyncio(loop_scope="session")
async def test_an_older_failed_save_does_not_replace_the_newer_input(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remotes = _remotes(tmp_path, monkeypatch, ("alpha",))
    release = threading.Event()
    real_update = remotes.update

    def update(host: str, payload: dict, expected: object = None) -> None:
        if payload.get("value") == "broken":
            assert release.wait(10)
            raise ValueError("SSH先のatkが設定を保存できませんでした")
        real_update(host, payload, expected)

    monkeypatch.setattr(settings_routes, "_remote_update", update)
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    item = page.locator('[data-setting="serve_host"]')
    row = item.locator('[data-host="alpha"]')
    field = item.get_by_label("alpha")
    save = item.get_by_role("button", name="保存", exact=True)
    await _open_setting(item)
    try:
        await field.fill("broken")
        await save.click()
        await expect(row).to_have_attribute("data-saving", "")
        await field.fill("fixed")
        await save.click()
    finally:
        release.set()
    await expect(item.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(row.get_by_role("alert")).to_have_count(0)
    await expect(field).to_have_value("fixed")


@pytest.mark.asyncio(loop_scope="session")
async def test_unreachable_host_row_explains_itself_while_other_hosts_save(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remotes = _remotes(tmp_path, monkeypatch, ("alpha", "offline", "legacy"))
    remotes.failures["offline"] = settings_routes.WebInputError(
        "SSH先に接続できません", next_action="接続先とSSHの接続を確認する"
    )
    remotes.failures["legacy"] = settings_routes._ReadOnlyUnsupported()  # noqa: SLF001  # pylint: disable=protected-access
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    item = page.locator('[data-setting="serve_host"]')
    await _open_setting(item)
    offline = item.locator('[data-host="offline"]')
    await expect(offline).to_have_text("offline取得できません")
    await expect(item.locator('[data-host="legacy"]')).to_have_text("legacy取得できません")
    failures = page.locator("#settings-group-serve [data-host-failures]")
    await expect(failures.locator('[data-failed-host="offline"]')).to_contain_text(
        "offline: SSH先に接続できません。接続先とSSHの接続を確認する"
    )
    await expect(failures.locator('[data-failed-host="legacy"]')).to_contain_text(
        "SSH先のatkが旧バージョンのため取得できません"
    )
    await expect(page.get_by_role("button", name="再取得")).to_have_count(2)
    await _open_setting(page.locator('[data-setting="serve_port"]'))
    await expect(page.get_by_role("button", name="再取得")).to_have_count(2)
    await expect(item.locator('[data-host="offline"] input')).to_have_count(0)
    await failures.scroll_into_view_if_needed()
    await _screenshot(page, "settings-unreachable-host")
    await item.get_by_label("alpha").fill("alpha-new")
    await item.get_by_role("button", name="保存", exact=True).click()
    await expect(item.locator(".settings-item-result")).to_have_text("保存しました。")
    del remotes.failures["offline"]
    await failures.locator('[data-failed-host="offline"]').get_by_role("button", name="再取得").click()
    await expect(item.get_by_label("offline")).to_have_value("offline-host")


@pytest.mark.cpu_limit(1.5, reason="リポジトリの共通属性とホスト別の属性を、実サーバーで保存先へ振り分けて確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_repository_separates_shared_and_per_host_attributes(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "github.com/example/project"
    remotes = _remotes(tmp_path, monkeypatch, ("alpha",))
    config_screen.update_settings({"action": "repo", "operation": "add", "repo": repo, "edit": "deny"})
    remotes.local = config_screen.settings_snapshot(tmp_path)
    remotes.repositories["alpha"] = {repo: {"edit": "deny", "path": "/srv/alpha-clone", "process_loop": False}}
    page = screen_harness.page
    await page.set_viewport_size({"width": 1280, "height": 900})
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await page.get_by_role("navigation", name="設定の分類").get_by_text("リポジトリ", exact=True).click()
    item = page.locator(f'[data-repository="{repo}"]')
    await _open_setting(item)
    # pyfltr: allow-comment `atk config repos --help`の区分どおり、pathとprocess_loopだけを「端末ごと」の下に置く。
    # pyfltr: allow-comment 共有できない登録は`atk config repos list`と同じ「保存先: この端末だけ」だけを示す。
    shared = item.get_by_role("group", name="共有設定", exact=True)
    await expect(shared.locator(".settings-repository-scope")).to_have_text("保存先: この端末だけ")
    await expect(shared).not_to_contain_text("private-notes")
    for name in ("edit", "platforms", "branches", "default_branch", "merge_from", "short_name"):
        await expect(shared.get_by_label(name, exact=True)).to_have_count(1)
    await expect(shared.get_by_label("path", exact=True)).to_have_count(0)
    hosts = item.get_by_role("group", name="端末ごと", exact=True)
    await expect(hosts.locator("fieldset[data-host]")).to_have_count(2)
    await expect(hosts.locator("select, input, textarea")).to_have_count(4)
    await expect(hosts.get_by_label("edit", exact=True)).to_have_count(0)
    await expect(hosts.get_by_label("browser-test path")).to_have_value("")
    await expect(hosts.get_by_label("alpha path")).to_have_value("/srv/alpha-clone")
    await expect(item.get_by_label("edit", exact=True)).to_have_count(1)
    await shared.get_by_label("edit", exact=True).select_option("awi")
    await hosts.get_by_label("alpha path").fill("/srv/alpha-new")
    await hosts.get_by_label("alpha process_loop").select_option("true")
    await _screenshot(page, "settings-repository")
    # pyfltr: allow-comment ホストごとの入力欄は、共通欄の入力欄と同じ左端と幅にそろう。
    boxes = await element_boxes(item.locator(".settings-field > :is(input, select)"))
    assert_aligned(boxes, context="リポジトリの共通欄とホストごとの欄")
    await item.get_by_role("button", name="保存", exact=True).click()
    await expect(item.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(item.get_by_role("alert")).to_have_count(0)
    assert json.loads(config_settings.load_config()["repositories"])[repo]["edit"] == "awi"
    await page.set_viewport_size({"width": 390, "height": 900})
    # pyfltr: allow-comment 狭い幅は各欄の項目名を入力欄の上に置き、項目名と入力欄の左端がそろい、画面からはみ出さない。
    alpha = hosts.locator('[data-host="alpha"]')
    await expect(alpha.locator(".settings-field > label")).to_have_text(["path", "process_loop"])
    lefts = await alpha.locator(".settings-field > :is(label, input, select)").evaluate_all(
        "nodes => nodes.map(node => node.getBoundingClientRect().left)"
    )
    assert len(lefts) == 4 and max(lefts) - min(lefts) <= 1
    assert await hosts.evaluate("node => node.getBoundingClientRect().right <= document.documentElement.clientWidth")
    assert await page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    await _screenshot(page, "settings-repository-390")
    assert remotes.updates == [
        ("alpha", {"action": "repo", "operation": "set", "repo": repo, "path": "/srv/alpha-new", "process_loop": True})
    ]


@pytest.mark.asyncio(loop_scope="session")
async def test_repository_corrects_local_path_while_a_legacy_reader_is_in_use(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "github.com/example/project"
    correct = git.init_repository(tmp_path / "correct", origin=f"https://{repo}.git")
    wrong = git.init_repository(tmp_path / "wrong", origin="https://github.com/example/other.git")
    notes, shared = _seed_shared_repository(tmp_path, monkeypatch, repo)
    monkeypatch.setattr(config_repository_readers, "_prepare", lambda: config_repository_readers._ReaderReadiness.LEGACY_IN_USE)
    _remotes(tmp_path, monkeypatch, ())
    registered = {"path": str(tmp_path / "deleted"), "overrides": {"edit": "deny"}}
    config_settings.save_config({"repositories": json.dumps({repo: registered})})
    page = screen_harness.page
    await page.set_viewport_size({"width": 1280, "height": 900})
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("リポジトリ", exact=True).click()
    item = page.locator(f'[data-repository="{repo}"]')
    await _open_setting(item)
    path = item.get_by_label("browser-test path")
    result = item.get_by_role("group", name="端末ごと", exact=True).locator('[data-host=""] [data-row-result]')
    save = item.get_by_role("button", name="保存", exact=True)
    await path.fill(str(wrong))
    await save.click()
    await playwright.async_api.expect(result).to_contain_text("同じorigin")
    assert json.loads(config_settings.load_config()["repositories"]) == {repo: registered}
    await path.fill(str(correct))
    await save.click()
    await playwright.async_api.expect(item.locator(".settings-item-result")).to_have_text("保存しました。")
    await playwright.async_api.expect(result).to_have_text("")
    assert json.loads(config_settings.load_config()["repositories"]) == {repo: {**registered, "path": str(correct.resolve())}}
    assert (notes / config_settings.SHARED_SETTINGS_FILENAME).read_text(encoding="utf-8") == shared


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.asyncio(loop_scope="session")
async def test_closed_items_are_one_line_and_descriptions_are_hidden(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    _remotes(tmp_path, monkeypatch, ("alpha",))
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await expect(page.locator('[data-setting="serve_host"] [data-host="alpha"] input')).to_have_count(1)
    heights: list[float] = []
    groups = ("工程別モデル", "接続・資格情報", "利用枠", "週次・自動実行", "atk serve", "環境")
    for index, title in enumerate(groups):
        if width < 600:
            await page.locator("#settings-group-picker").select_option(label=title)
        else:
            await page.get_by_role("navigation", name="設定の分類").get_by_role("button", name=title, exact=True).click()
        await _screenshot(page, f"settings-closed-{width}-{index}")
        summaries = page.locator("#settings-content details.settings-row[data-setting]:visible:not([open]) > summary")
        heights += await summaries.evaluate_all("items => items.map(item => item.getBoundingClientRect().height)")
        # 狭い幅では値を2行目へ回し、名前と値を省略せずに読めることを確かめる。  pyfltr: allow-comment
        clipped = await summaries.evaluate_all(
            """items => items.flatMap(item => [...item.querySelectorAll(".settings-row-label, .settings-current-values")]
                .filter(part => part.scrollWidth > part.clientWidth + 1 || !part.checkVisibility() ||
                    part.getBoundingClientRect().right > item.getBoundingClientRect().right + 1)
                .map(part => part.textContent))"""
        )
        if width < 600:
            assert clipped == [], title
        descriptions = page.locator("#settings-content details.settings-row:visible .setting-description")
        assert await descriptions.evaluate_all("items => items.filter(item => item.checkVisibility()).length") == 0
    if width >= 600:
        assert heights and max(heights) - min(heights) < 1
    item = page.locator('[data-setting="orchestrate_model"]')
    await page.locator("#settings-search").fill("orchestrate_model")
    closed_value = await item.locator("summary .settings-current-values").text_content()
    assert closed_value
    await _open_setting(item)
    await expect(item.locator(".setting-description")).to_be_visible()
    await expect(item.locator("summary .settings-current-values")).to_be_hidden()
    await expect(item.locator("summary .settings-row-label")).to_be_visible()
    await _screenshot(page, f"settings-item-open-{width}")


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.asyncio(loop_scope="session")
async def test_long_repository_url_is_shown_only_when_opened(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    repo = "github.com/example/" + "very-long-repository-name-" * 12
    _remotes(tmp_path, monkeypatch, ())
    config_screen.update_settings({"action": "repo", "operation": "add", "repo": repo, "edit": "awi"})
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await page.goto(screen_harness.base_url + "/settings")
    categories = page.get_by_role("navigation", name="設定の分類")
    picker = categories.get_by_label("分類", exact=True)
    await playwright.async_api.expect(categories).to_be_visible()
    if await picker.is_visible():
        await picker.select_option("repos")
    else:
        await categories.get_by_role("button", name="リポジトリ", exact=True).click()
    summary = page.locator(f'[data-repository="{repo}"] > summary')
    # 閉じた行は略称（URLの/区切りの末尾）だけを出し、URLは開いた中で折り返して全体を読ませる。  # pyfltr: allow-comment
    short = repo.split("/")[-1]
    await playwright.async_api.expect(summary).to_have_text(short)
    await summary.click()
    url = page.locator(f'[data-repository="{repo}"] .settings-repository-url')
    await playwright.async_api.expect(url).to_have_text(repo)
    assert await url.evaluate("url => url.scrollWidth <= url.clientWidth")
    await _screenshot(page, f"settings-long-repository-{width}")


@pytest.mark.asyncio(loop_scope="session")
async def test_gemini_key_is_masked_and_does_not_unlock_usage(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("接続・資格情報", exact=True).click()
    row = page.locator('[data-setting="gemini_api_key"]')
    await _open_setting(row)
    field = row.get_by_label("browser-test", exact=True)
    await expect(field).to_have_attribute("type", "password")
    await field.fill("dummy-browser-key")
    await row.get_by_role("button", name="保存").click()
    await expect(row.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(field).to_have_value("[REDACTED]")
    assert config_settings.load_config()["gemini_api_key"] == "dummy-browser-key"
    await page.goto(screen_harness.base_url + "/usage")
    await expect(page.locator("#usage-content")).to_contain_text("gemini_api_key: 登録済み")
    await expect(page.locator("#usage-content")).to_contain_text("キー登録や入金は不要")
    assert "dummy-browser-key" not in await page.content()
