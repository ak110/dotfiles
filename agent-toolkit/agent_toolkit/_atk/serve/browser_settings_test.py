import asyncio
import copy
import json
import os
import pathlib
import re
import subprocess
import threading
import time

import playwright.async_api
import pytest

from agent_toolkit._atk import (
    billing_connection,
    config,
    config_keys,
    config_screen,
    config_settings,
    config_stage_models,
    config_usage,
    usage_refresh,
)
from agent_toolkit._atk.serve import plans, sessions, sessions_remote, settings_routes
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import model_catalog
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measure_all
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _fetch_json,
    _observe_screen_requests,
    expect_saved,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _restore_draft

pytestmark = [pytest.mark.browser]


@pytest.fixture(autouse=True)
def isolate_observation_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: usage_refresh.RefreshResult([]))


async def _observe_settings_reads(page: playwright.async_api.Page) -> None:
    await _observe_screen_requests(page, "/api/settings")


async def _wait_settings_read(page: playwright.async_api.Page) -> None:
    """設定の画面は、開いた時の応答の後と、隠れたセッションの画面が更新通知を購読した時に、もう一度読み直す。
    pyfltr: allow-comment(判断の理由)
    """
    await page.wait_for_function(
        """() => {
          const {completedByUrl, pending, subscribed} = window.__screenRequests;
          return subscribed.sessions > 0 && pending === 0 && completedByUrl[new URL("/api/settings", location.href).href] > 1;
        }"""
    )


async def add_temporary(item: playwright.async_api.Locator, key: str) -> None:
    await item.get_by_label("追加", exact=True).select_option(key)
    await item.get_by_role("button", name="追加する").click()


async def _open_setting(row: playwright.async_api.Locator) -> None:
    summary = row.locator(":scope > summary")
    await playwright.async_api.expect(summary).to_be_visible()
    if await row.get_attribute("open") is None:
        await summary.click()
    await playwright.async_api.expect(row).to_have_attribute("open", "")


@pytest.mark.cpu_limit(1.5, reason="実ブラウザーで各分類の設定配置と検索結果を、PC・モバイルの両方で確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_related_settings_share_a_purpose_page(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width, height in ((1280, 720), (390, 844)):
        async with _at_viewport(page, width, height):
            await page.goto(screen_harness.base_url + "/settings")
            expect = playwright.async_api.expect
            await expect(page.locator('[data-setting="x_api_env"]')).to_have_count(1)
            await expect(page.locator("#settings-group-connections")).to_be_visible()
            groups = {
                "connections": "接続・利用枠",
                "models": "工程別モデル",
                "repos": "リポジトリ",
                "integrations": "外部連携",
                "automation": "自動実行",
                "secrets": "秘匿値",
                "serve": "atk serve",
                "other": "環境",
                "temporary": "一時指定",
            }
            assert await page.locator("#settings-group-links button").all_text_contents() == list(groups.values())
            keys = [key for group in config_keys.SETTING_GROUPS.values() for key in group]
            assert len(keys) == len(set(keys))
            for group, settings in config_keys.SETTING_GROUPS.items():
                if group == "repos":
                    continue
                title = groups[group]
                if width == 390:
                    await page.locator("#settings-group-picker").select_option(label=title)
                else:
                    await (
                        page.get_by_role("navigation", name="設定の分類").get_by_role("button", name=title, exact=True).click()
                    )
                shown = page.locator(f"#settings-group-{group} [data-setting]:visible")
                assert await shown.evaluate_all("rows => rows.map(row => row.dataset.setting)") == [
                    key for key in settings if key not in ("account_settings", "codex_auto_reset")
                ]
            await page.locator("#settings-search").fill("config_dir")
            await expect(page.locator("#settings-content [data-path]")).to_have_count(0)
            await expect(page.locator('[data-setting$="_payg_weekly_budget_usd"]')).to_have_count(3)
            await expect(page.locator('[data-setting$="_model"]')).to_have_count(0)
            await page.locator("#settings-search").fill("weekly_research")
            rows = page.locator("[data-setting]:visible")
            await expect(rows).to_have_count(2)
            assert set(await rows.evaluate_all("rows => rows.map(row => row.dataset.setting)")) == {
                "weekly_research_auto_start",
                "weekly_research_x_api",
            }


@pytest.mark.asyncio(loop_scope="session")
async def test_refused_value_shows_its_reason_when_saved_with_enter(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": 320, "height": 640})
    await page.goto(screen_harness.base_url + "/settings")
    await page.locator("#settings-group-picker").select_option(label="atk serve")
    port = page.locator('[data-setting="serve_port"]')
    await _open_setting(port)
    field = port.locator(".settings-item-form").get_by_role("textbox").first
    await field.fill("70000")
    await field.evaluate("node => node.scrollIntoView({block: 'end'})")
    await field.press("Enter")
    for element in (port.get_by_role("alert"), field):
        await expect(element).to_be_in_viewport(ratio=1)
    await expect(field).to_be_focused()


class _RewordedMissingCandidates(config_stage_models.MissingCandidatesError):
    def __init__(self, reason: str, *, next_action: str) -> None:
        super().__init__(reason.replace("候補がありません", "モデルも要ります"), next_action=next_action)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("width", [1280, 390])
async def test_settings_stage_models(screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int) -> None:
    monkeypatch.setattr(model_catalog, "cached", lambda engine: {"fixture": ["high"]} if engine == "agy" else None)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", "claude:sonnet/low")
    if width == 390:
        monkeypatch.setattr(config_stage_models, "MissingCandidatesError", _RewordedMissingCandidates)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": width, "height": 844})
    await page.goto(screen_harness.base_url + "/settings")
    if width == 390:
        await page.locator("#settings-group-picker").select_option(label="工程別モデル")
    else:
        await page.get_by_role("button", name="工程別モデル", exact=True).click()
    await expect(page.locator('[data-setting$="_models"]')).to_have_count(7)
    review = page.locator('[data-setting="review_models"]')
    await _open_setting(review)
    await expect(review.locator(".settings-row-note")).to_contain_text("環境変数で上書き: claude:sonnet/low")
    execute = page.locator('[data-setting="execute_models"]')
    await _open_setting(execute)
    save = execute.get_by_role("button", name="保存", exact=True)
    field = execute.locator("textarea")
    description = await execute.locator(".setting-description").inner_text()
    for candidate, missing in (("claude:haiku", "codex"), ("codex:luna", "claude")):
        await field.fill(candidate)
        await save.click()
        alert = execute.get_by_role("alert")
        await expect(alert).to_contain_text(missing)
        await expect(field).to_be_focused()
        await expect(field).to_be_in_viewport(ratio=1)
        await expect(alert).to_be_in_viewport(ratio=1)
        # 結果の文の識別子は折り返しの単位の要素になり、読み上げの文ではその前後に空白が入る。 pyfltr: allow-comment(外部制約)
        shown = "".join(f"{description}{await alert.inner_text()}".split())
        await expect(field).to_have_accessible_description(re.compile(r"\s*".join(map(re.escape, shown))))
        if missing == "codex":
            await execute.get_by_label("候補を追加").select_option(index=1)
            await expect(execute.get_by_role("alert")).to_have_count(0)
            await expect(execute.locator(".settings-draft-state")).to_be_visible()
            assert not config_screen.saved_setting_value("execute_models")
            await field.fill("codex:luna")
            await expect(alert).to_contain_text("claudeの候補がありません")
            await field.fill(candidate)
            await expect(alert).to_contain_text(missing)
    value = "claude:haiku,codex:luna"
    await page.keyboard.press("Control+a")
    await page.keyboard.type(value)
    await page.keyboard.press("Tab")
    await page.keyboard.press("Tab")
    await expect(save).to_be_focused()
    await page.keyboard.press("Enter")
    await expect(field).to_have_attribute("data-initial-value", value)
    await expect(execute.get_by_role("alert")).to_have_count(0)
    await expect(field).to_have_accessible_description(description)
    assert config_screen.saved_setting_value("execute_models") == value
    row = page.locator('[data-setting="write_models"]')
    await _open_setting(row)
    note = row.locator(".settings-row-note")
    await expect(note).to_contain_text("現在の候補: agy:gemini-4-neon/medium")
    await expect(row).to_contain_text("同じprivate-notesを使う全ホストで共有")
    await expect(review).to_contain_text("全ホストで共有")
    await expect(row).to_contain_text("空欄で期間配分の判断に任せる")
    await row.get_by_label("候補を追加").select_option("agy:fixture/high")
    save = row.get_by_role("button", name="保存", exact=True)
    await row.locator("textarea").fill("agy:fixture/high")
    await save.click()
    await expect(row.get_by_role("button", name="入力を空にする")).to_be_visible()
    assert config_screen.saved_setting_value("write_models") == "agy:fixture/high"
    value = "agy:fixture/high,claude:haiku,codex:luna"
    await row.locator("textarea").fill(value)
    await save.click()
    clear = row.get_by_role("button", name="入力を空にする")
    await expect(row.locator("textarea")).to_have_attribute("data-initial-value", value)
    assert config_screen.saved_setting_value("write_models") == value
    await row.locator("textarea").fill("claude:haiku/ultra,codex:luna")
    await save.click()
    await expect(row.locator(".settings-row-result")).to_contain_text("low, medium, high")
    assert config_screen.saved_setting_value("write_models") == value
    await row.locator("textarea").fill("agy:missing,claude:missing,codex:missing")
    await save.click()
    await expect(page.locator("#operation-notice")).to_contain_text("未確認")
    await expect(save).to_be_focused()
    await expect(note).not_to_contain_text("初回の自動選定候補: ")
    assert config_screen.saved_setting_value("write_models") == "agy:missing,claude:missing,codex:missing"
    await clear.click()
    await expect(row.locator(".settings-row-result")).to_have_text("")
    await save.click()
    await expect(clear).to_be_hidden()
    assert config_screen.saved_setting_value("write_models") == ""
    assert "write_models" not in config_settings.load_config()


@pytest.mark.cpu_limit(1.0, reason="隔離した実ブラウザーで設定保存と再読込後の表示を確かめる。")
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.parametrize("claude_available", [True, False])
async def test_stage_summary_keeps_saved_candidates_when_the_effective_list_differs(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, width: int, claude_available: bool
) -> None:
    catalog = {"gpt-6.2-astra": ["medium", "high"]}
    monkeypatch.setattr(model_catalog, "cached", lambda engine: catalog if engine == "codex" else None)
    observed_at = time.time()
    profile = {"billing_observed_at": observed_at}
    profiles = {
        "claude": dict(
            profile,
            account="browser-claude",
            account_key="browser-claude",
            billing_account="browser-claude",
            extra_usage_enabled=False,
        )
        if claude_available
        else {},
        "codex": dict(
            profile,
            account="browser-codex",
            billing_account="browser-codex",
            individual_limit={"unit": "credit", "limit": "0", "resetsAt": int(observed_at) + 1200},
        ),
    }
    monkeypatch.setattr(billing_connection, "profile_for_launch", lambda engine: profiles.get(engine, {}))
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": width, "height": 844})
    await page.goto(screen_harness.base_url + "/settings")
    if width == 390:
        await page.locator("#settings-group-picker").select_option(label="工程別モデル")
    else:
        await page.get_by_role("button", name="工程別モデル", exact=True).click()
    row = page.locator('[data-setting="orchestrate_models"]')
    summary = row.locator(":scope > summary")
    value = summary.locator(".settings-current-values")
    note = row.locator(".settings-row-note")
    claude = "claude:opus[1m]/medium"
    saved = f"{claude},codex:gpt-6.3-astra/medium"
    candidates = claude if claude_available else f"{claude},codex:astra/high"
    label = "このホストの候補" if claude_available else "初回の自動選定候補"
    expected_note = f"{label}: {candidates}"
    await _open_setting(row)
    field = row.locator("textarea")
    await field.fill(saved)
    await row.get_by_role("button", name="保存", exact=True).click()
    notice = page.locator("#operation-notice")
    await expect(notice).to_contain_text("orchestrate_modelsを保存しました。警告:")
    await expect(notice).to_contain_text("effort medium が未確認")
    assert config_settings.load_config()["orchestrate_models"] == saved
    status, settings = await _fetch_json(page, "/api/settings")
    assert status == 200
    setting = settings["settings"]["orchestrate_models"]
    assert setting["stage"] == {
        "stage": "orchestrate",
        "candidates": candidates,
        "origin": "user" if claude_available else "initial",
    }
    await expect(note).to_have_text(expected_note)
    await summary.press("Enter")
    await expect(value).to_be_visible()
    await expect(value).to_have_text(saved)
    assert await measure(value, "span => span.scrollWidth === span.clientWidth")
    await page.reload()
    if width == 390:
        await page.locator("#settings-group-picker").select_option(label="工程別モデル")
    else:
        await page.get_by_role("button", name="工程別モデル", exact=True).click()
    await expect(value).to_have_text(saved)
    await _open_setting(row)
    await expect(field).to_have_value(saved)
    await expect(note).to_have_text(expected_note)


@pytest.mark.cpu_limit(2.0, reason="実サーバーでの入力検証、保存後の実効値、再読み込み後の設定値を確認する。")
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
            "account_settings",
        }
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
    source = port.get_by_text("実効値: 54001（環境変数）", exact=False)
    await playwright.async_api.expect(source).to_be_visible()
    await playwright.async_api.expect(port).not_to_contain_text("AGENT_TOOLKIT_CONFIG_SERVE_PORT")
    await port.get_by_label("browser-test", exact=True).fill("65536")
    await port.get_by_role("button", name="保存").click()
    await playwright.async_api.expect(port.get_by_role("alert")).to_contain_text("65535")
    assert "serve_port" not in config_settings.load_config()
    concurrency = page.locator('[data-setting="agents_concurrency"]')
    draft = concurrency.get_by_label("browser-test", exact=True)
    await page.get_by_role("navigation", name="設定の分類").get_by_text("環境", exact=True).click()
    await playwright.async_api.expect(concurrency.locator(":scope > summary strong")).to_have_text("agents_concurrency")
    summary = concurrency.locator(":scope > summary")
    await summary.focus()
    await playwright.async_api.expect(summary).to_have_accessible_description(re.compile("委譲先の同時実行数の上限"))
    await summary.press("Enter")
    await draft.focus()
    await playwright.async_api.expect(draft).to_have_accessible_description(re.compile("委譲先の同時実行数の上限"))
    await draft.fill("3")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    await port.get_by_label("browser-test", exact=True).fill("54002")
    await port.get_by_role("button", name="保存").click()
    expect = playwright.async_api.expect
    await expect_saved(port)
    await expect(port.get_by_label("browser-test", exact=True)).to_have_value("54002")
    await expect(port.get_by_role("alert")).to_have_count(0)
    port_note = port.locator(".settings-row-note")
    await expect(port_note).to_contain_text("実効値: 54001（環境変数）")
    assert config_settings.load_config()["serve_port"] == "54002"
    assert config.resolve_mutable_setting("serve_port") == "54001"
    await expect(port.locator(":scope > summary")).to_contain_text("54001")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("環境", exact=True).click()
    await expect(draft).not_to_have_value("3")
    await _restore_draft(concurrency)
    await expect(draft).to_have_value("3")
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_SERVE_PORT")
    await page.reload()
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    await expect(port.locator(":scope > summary")).to_contain_text("54002")


@pytest.mark.parametrize("mobile", [False, True])
@pytest.mark.cpu_limit(1.0, reason="実サーバーで既定値と異なる値と既定値の保存を往復させる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_saving_the_default_value_removes_the_saved_value(screen_harness: _ScreenHarness, mobile: bool) -> None:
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
    await expect(note).to_be_empty()
    await expect(row.get_by_role("button", name="既定値に戻す", exact=True)).to_have_count(0)
    await expect(row.locator(".settings-default-value")).to_have_text(f"既定値: {default}")
    assert await row.locator(".settings-default-value").evaluate(
        "node => Boolean(node.compareDocumentPosition(node.nextElementSibling) & Node.DOCUMENT_POSITION_FOLLOWING)"
    )
    field = row.get_by_label("browser-test", exact=True)
    await expect(field).to_have_value("2.5x")
    await field.fill(default)
    await row.get_by_role("button", name="保存").click()
    await expect_saved(row)
    await expect(note).to_be_empty()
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
    await _observe_settings_reads(page)
    await page.goto(screen_harness.base_url + "/settings")
    for key, source, group in (("agents_concurrency", "環境変数", "環境"), ("claude_code_mode", "一時指定", "接続・利用枠")):
        await page.get_by_role("navigation", name="設定の分類").get_by_text(group, exact=True).click()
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
    await _wait_settings_read(page)
    await page.get_by_role("navigation", name="設定の分類").get_by_text("環境", exact=True).click()
    row = page.locator('[data-setting="agents_concurrency"]')
    await _open_setting(row)
    await expect(row.locator(".settings-row-note")).to_have_text(f"実効値: {concurrency}（環境変数）")
    await row.get_by_label("browser-test", exact=True).fill(concurrency)
    await row.get_by_role("button", name="保存").click()
    await expect_saved(row)
    await expect(row.locator(".settings-row-note")).to_have_text(f"実効値: {concurrency}（環境変数）")
    assert "agents_concurrency" not in config_settings.load_config()
    await row.get_by_label("browser-test", exact=True).fill("2x")
    await row.get_by_role("button", name="保存").click()
    await expect_saved(row)
    await row.get_by_label("browser-test", exact=True).fill(concurrency)
    await row.get_by_role("button", name="保存").click()
    await expect_saved(row)
    await expect(row.locator(".settings-row-note")).to_have_text(f"実効値: {concurrency}（環境変数）")
    config.save_mutable_settings({"agents_concurrency": "2.5x"})
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY", "3x")
    await page.reload()
    await _wait_settings_read(page)
    await page.get_by_role("navigation", name="設定の分類").get_by_text("環境", exact=True).click()
    row = page.locator('[data-setting="agents_concurrency"]')
    await _open_setting(row)
    await row.get_by_label("browser-test", exact=True).fill(concurrency)
    await row.get_by_role("button", name="保存").click()
    await expect_saved(row)
    await expect(row.get_by_role("alert")).to_have_count(0)
    await expect(row.locator(".settings-row-note")).to_have_text("実効値: 3x（環境変数）")
    assert "agents_concurrency" not in config_settings.load_config()
    config.save_mutable_settings({"agents_concurrency": "2.5x"})
    await page.reload()
    await _wait_settings_read(page)
    await page.get_by_role("navigation", name="設定の分類").get_by_text("環境", exact=True).click()
    await _open_setting(row)
    await row.get_by_label("browser-test", exact=True).fill(concurrency)
    await row.get_by_role("button", name="保存").click()
    await expect_saved(row)
    await expect(row.get_by_role("alert")).to_have_count(0)
    assert "agents_concurrency" not in config_settings.load_config()
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY")
    await page.reload()
    await _wait_settings_read(page)
    for key, group in (("agents_concurrency", "環境"), ("claude_code_mode", "接続・利用枠")):
        await page.get_by_role("navigation", name="設定の分類").get_by_text(group, exact=True).click()
        row = page.locator(f'[data-setting="{key}"]')
        await _open_setting(row)
        await expect(row.locator(".settings-row-note")).to_be_empty()


@pytest.mark.cpu_limit(1.0, reason="画面を320pxで描画し、既定値・不明な値・秘匿化した由来を照合する。")
@pytest.mark.asyncio(loop_scope="session")
async def test_settings_provenance_keeps_unknown_values_and_sources_distinct(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = config_screen.settings_snapshot
    unrecognized = "/synthetic/private/origin"

    def snapshot(home: pathlib.Path) -> config_screen.SettingsSnapshot:
        settings = original(home)
        item = settings["settings"]["agents_concurrency"]
        item["effective"] = None
        item["source"] = unrecognized
        return settings

    monkeypatch.setattr(config_screen, "settings_snapshot", snapshot)
    page = screen_harness.page
    await page.set_viewport_size({"width": 320, "height": 640})
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("combobox", name="分類", exact=True).select_option(label="環境")
    row = page.locator('[data-setting="agents_concurrency"]')
    await _open_setting(row)
    expect = playwright.async_api.expect
    await expect(row.locator(".settings-default-value")).to_have_text(
        f"既定値: {config_settings.MUTABLE_KEY_DEFAULTS['agents_concurrency']}"
    )
    await expect(row.locator(".settings-row-note")).to_have_text("実効値: 不明")
    await expect(row).not_to_contain_text(unrecognized)
    assert "agents_concurrency" not in config_settings.load_config()
    assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@routed_responses
@pytest.mark.parametrize("running", [None, 54001, 54002])
@pytest.mark.asyncio(loop_scope="session")
async def test_serve_port_distinguishes_the_running_value_from_the_effective_setting(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, running: int | None
) -> None:
    settings: settings_routes.LocalSettings = {**config_screen.settings_snapshot(tmp_path), "listen": {}}
    settings["settings"]["serve_port"].update(saved="54001", effective="54001", source="保存値")
    raw_source = "/synthetic/private/start-origin"
    settings["listen"] = {"serve_port": [running, raw_source]} if running is not None else {}
    posts: list[str] = []

    async def read_settings(route: playwright.async_api.Route) -> None:
        if route.request.method != "GET":
            posts.append(route.request.method)
        await route.fulfill(json=settings)

    page = screen_harness.page
    await page.route("**/api/settings**", read_settings)
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    port = page.locator('[data-setting="serve_port"]')
    await _open_setting(port)
    expect = playwright.async_api.expect
    note = port.locator(".settings-row-note")
    if running is None or running == 54001:
        await expect(note).to_be_empty()
    else:
        await expect(note).to_have_text(f"実行中: {running}")
    await expect(port).not_to_contain_text(raw_source)
    assert posts == []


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
    await expect_saved(port)
    notice = page.locator("#operation-notice")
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
    async def agents(*_args):
        return {"roots": [], "records": {}}

    monkeypatch.setattr(sessions_remote, "read_remote", agents)
    monkeypatch.setattr(plans, "start_remote_watchers", lambda _documents: None)
    monkeypatch.setattr(sessions, "start_remote_clients", lambda _records: None)
    monkeypatch.setattr(config_access, "remote_snapshot", lambda *_args, **_kwargs: ({"settings": {}}, None))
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
    await short_name.fill("短い名前")
    await existing.get_by_role("button", name="保存", exact=True).click()
    await expect_saved(existing)
    assert "github.com/example/project" in config_settings.load_config()["repositories"]
    assert config_settings.repository_settings()["github.com/example/project"]["short_name"] == "短い名前"
    await short_name.fill("")
    await existing.get_by_role("button", name="保存", exact=True).click()
    await expect_saved(existing)
    assert "short_name" not in config_settings.repository_settings()["github.com/example/project"]
    await existing.get_by_role("button", name="登録を削除").click()
    await page.get_by_role("dialog", name="登録の削除の確認").get_by_role("button", name="削除する").click()
    await playwright.async_api.expect(existing).to_have_count(0)
    await playwright.async_api.expect(page.locator("#operation-notice")).to_contain_text(
        "github.com/example/projectの登録を削除しました。"
    )

    await nav.get_by_text("一時指定", exact=True).click()
    temporary = page.locator('[data-temporary-host=""]')
    await _open_setting(temporary)
    await add_temporary(temporary, "claude_code_mode")
    value = temporary.get_by_label("claude_code_mode", exact=True)
    await value.select_option("false")
    await temporary.get_by_label("until", exact=True).fill("2099-01-01T00:00")
    await temporary.get_by_role("button", name="一時指定を保存").click()
    key = page.locator('[data-setting="claude_code_mode"]')
    await playwright.async_api.expect(key.locator(":scope > summary")).to_contain_text("false")
    await playwright.async_api.expect(key).to_contain_text("実効値: false（一時指定）")
    temporary = page.locator('[data-temporary-host=""]')
    await temporary.get_by_role("button", name="一時指定を全解除").click()
    await page.locator("#confirm-dialog").get_by_role("button", name="キャンセル").click()
    await playwright.async_api.expect(key.locator(":scope > summary")).to_contain_text("false")
    await temporary.get_by_role("button", name="一時指定を全解除").click()
    await page.locator("#confirm-dialog").get_by_role("button", name="全解除する").click()
    await playwright.async_api.expect(key.locator(":scope > summary")).to_contain_text("true")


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
    await page.get_by_role("navigation", name="設定の分類").get_by_text("接続・利用枠", exact=True).click()
    for key in ("usage_reset_permissions", "claude_auto_reset", *config_settings.ACCOUNT_SETTING_KEYS["codex"]):
        await expect(page.locator(f'[data-setting="{key}"]')).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_settings_screen_has_no_account_rows_without_observed_accounts(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "config"))
    config.save_mutable_settings({"account_settings": json.dumps({"codex:mail-a": {"codex_auto_reset": "false"}})})
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/settings")
    await expect(page.locator('[data-setting="claude_code_mode"]')).to_have_count(1)
    for key in config_settings.ACCOUNT_SETTING_ENGINE:
        await expect(page.locator(f'[data-setting="{key}"]')).to_have_count(0)


class _FakeRemotes:
    def __init__(self, local: config_screen.SettingsSnapshot, hosts: dict[str, dict[str, str]]) -> None:
        self.local = local
        self.values = hosts
        self.failures: dict[str, Exception] = {}
        self.holds: dict[tuple[str, str], threading.Event] = {}
        self.updates: list[tuple[str, dict]] = []
        self.repositories: dict[str, dict] = {}

    def snapshot(self, host: str, **_kwargs: object) -> tuple[config_screen.SettingsSnapshot, None]:
        if host in self.failures:
            raise self.failures[host]
        data = copy.deepcopy(self.local)
        for key, value in self.values[host].items():
            data["settings"][key].update(saved=value, effective=value)
        data["repositories"] = copy.deepcopy(self.repositories.get(host, data.get("repositories", {})))
        return data, None

    def update(self, host: str, payload: dict, expected: object = None) -> None:
        current = self.snapshot(host)[0]["settings"]
        settings_routes._check_expected(payload, expected, lambda key: current[key]["saved"])  # noqa: SLF001
        hold = self.holds.get((host, str(payload.get("value", payload.get("path")))))
        if hold is not None:
            assert hold.wait()
        self.updates.append((host, payload))
        if payload["action"] == "set":
            self.values[host][payload["key"]] = payload["value"]
        elif payload["action"] == "repo":
            attributes = self.repositories.setdefault(host, {}).setdefault(payload["repo"], {})
            attributes.update({name: payload[name] for name in ("path", "process_loop") if name in payload})

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(config_access, "remote_snapshot", self.snapshot)
        monkeypatch.setattr(settings_routes, "_remote_update", self.update)


def _remotes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...]) -> _FakeRemotes:
    config_settings.save_config({"remote_hosts": json.dumps(list(names)), "serve_host": "local-host"})
    remotes = _FakeRemotes(config_screen.settings_snapshot(tmp_path), {name: {"serve_host": f"{name}-host"} for name in names})
    remotes.install(monkeypatch)
    return remotes


async def _screenshot(page: playwright.async_api.Page, name: str) -> None:
    if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
        await page.screenshot(path=pathlib.Path(directory) / f"{name}.png")


@pytest.mark.asyncio(loop_scope="session")
async def test_closed_items_show_values_and_hide_descriptions(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remotes(tmp_path, monkeypatch, ("alpha",))
    page = screen_harness.page
    await screen_harness.prepare_values()
    for width in [1280, 390]:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/settings")
            expect = playwright.async_api.expect
            await expect(page.locator('[data-setting="serve_host"] [data-host="alpha"] input')).to_have_count(1)
            groups = ("接続・利用枠", "外部連携", "自動実行", "秘匿値", "atk serve", "環境")
            for index, title in enumerate(groups):
                if width < 600:
                    await page.locator("#settings-group-picker").select_option(label=title)
                else:
                    await (
                        page.get_by_role("navigation", name="設定の分類").get_by_role("button", name=title, exact=True).click()
                    )
                await _screenshot(page, f"settings-closed-{width}-{index}")
                summaries = page.locator("#settings-content details.settings-row[data-setting]:visible:not([open]) > summary")
                clipped = await measure_all(
                    summaries,
                    """items => items.flatMap(item => [
                        ...item.querySelectorAll(".settings-row-label, .settings-current-values")]
                        .filter(part => part.scrollWidth > part.clientWidth + 1 || !part.checkVisibility() ||
                            part.getBoundingClientRect().right > item.getBoundingClientRect().right + 1)
                        .map(part => part.textContent))""",
                )
                assert clipped == [], title
                descriptions = page.locator("#settings-content details.settings-row:visible .setting-description")
                assert await measure_all(descriptions, "items => items.filter(item => item.checkVisibility()).length") == 0
            item = page.locator('[data-setting="agents_concurrency"]')
            await page.locator("#settings-search").fill("agents_concurrency")
            closed_value = await item.locator("summary .settings-current-values").text_content()
            assert closed_value
            await _open_setting(item)
            await expect(item.locator(".setting-description")).to_be_visible()
            await expect(item.locator("summary .settings-current-values")).to_be_hidden()
            await expect(item.locator("summary .settings-row-label")).to_be_visible()
            await _screenshot(page, f"settings-item-open-{width}")


@pytest.mark.cpu_limit(3.0, reason="通常幅と狭幅で一覧を追加、変更、削除して毎回ページを読み直す。")
@pytest.mark.asyncio(loop_scope="session")
async def test_private_terms_edit(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    for width in [390, 1280]:
        async with _at_viewport(page, width, 844):
            await page.goto(screen_harness.base_url + "/settings")
            for value in ('["架空","Qz"]', '["Qz"]', "[]"):
                await page.locator("#settings-search").fill("private_terms")
                row = page.locator('[data-setting="private_terms"]')
                await _open_setting(row)
                field = row.locator('input:not([type="hidden"]), textarea').first
                await field.fill(value)
                await row.get_by_role("button", name="保存", exact=True).click()
                await expect_saved(row)
                assert config_settings.saved_private_terms() == tuple(json.loads(value))
                await page.reload()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_queued_save_detects_external_change_to_another_setting(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    started, release = asyncio.Event(), asyncio.Event()

    async def hold_host(route: playwright.async_api.Route) -> None:
        if route.request.method == "POST" and (route.request.post_data_json or {}).get("key") == "serve_host":
            started.set()
            await release.wait()
        await route.continue_()

    await page.route("**/api/settings", hold_host)
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    host = page.locator('[data-setting="serve_host"]')
    port = page.locator('[data-setting="serve_port"]')
    await _open_setting(host)
    await host.get_by_label("browser-test", exact=True).fill("first-host")
    await host.get_by_role("button", name="保存", exact=True).click()
    try:
        await started.wait()
        await _open_setting(port)
        field = port.get_by_label("browser-test", exact=True)
        await field.fill("54002")
        await port.get_by_role("button", name="保存", exact=True).press("Enter")
        await playwright.async_api.expect(port.locator(".settings-item-result")).to_have_text("保存中")
        config_screen.update_settings({"action": "set", "key": "serve_port", "value": "54001"})
    finally:
        release.set()
    await playwright.async_api.expect(port.get_by_role("alert")).to_contain_text("最新の保存値: 54001")
    await playwright.async_api.expect(field).to_have_value("54002")
    assert config_settings.load_config()["serve_port"] == "54001"
    save = port.get_by_role("button", name="保存", exact=True)
    for width, height in ((1280, 800), (320, 640)):
        async with _at_viewport(page, width, height):
            await port.scroll_into_view_if_needed()
            await field.press("Tab")
            await page.keyboard.press("Tab")
            await playwright.async_api.expect(save).to_be_focused()
            await playwright.async_api.expect(page.locator("#operation-notice")).to_be_visible()
            assert await measure(
                save,
                """button => {
                  const box = button.getBoundingClientRect();
                  return box.bottom < document.getElementById("operation-notice").getBoundingClientRect().top &&
                    button.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
                }""",
            )
    await save.click()
    await expect_saved(port)
    assert config_settings.load_config()["serve_port"] == "54002"


def _temporary_host(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    def run(_host: str, operation: str, payload: dict) -> subprocess.CompletedProcess[bytes]:
        assert operation == "atk config update"
        try:
            config_screen.update_settings(payload)
        except config_screen.SettingConflict as error:
            return subprocess.CompletedProcess(operation, 2, b"", f"失敗: {error.message}".encode())
        return subprocess.CompletedProcess(operation, 0)

    if host:
        config_settings.save_config({"remote_hosts": json.dumps([host])})
        monkeypatch.setattr(
            config_access, "remote_snapshot", lambda *_a, **_kw: (config_screen.settings_snapshot(tmp_path), run)
        )


@routed_responses
@pytest.mark.parametrize("external", [True, False])
@pytest.mark.parametrize("host", ["", "remote"])
@pytest.mark.asyncio(loop_scope="session")
async def test_queued_temporary_save_checks_absence_or_previous_normalized_value(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, external: bool, host: str
) -> None:
    _temporary_host(tmp_path, monkeypatch, host)
    page = screen_harness.page
    started, release = asyncio.Event(), asyncio.Event()

    async def hold_first(route: playwright.async_api.Route) -> None:
        if route.request.method == "POST" and not started.is_set():
            started.set()
            await release.wait()
        await route.continue_()

    statuses = []
    page.on(
        "response", lambda r: statuses.append(r.status) if "/api/settings" in r.url and r.request.method == "POST" else None
    )
    await page.route("**/api/settings**", hold_first)
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator(f'[data-temporary-host="{host}"]')
    await _open_setting(item)
    key = "codex_payg_weekly_budget_usd"
    first = "claude_payg_weekly_budget_usd" if external else key
    await add_temporary(item, first)
    await item.get_by_label(first, exact=True).fill("5.0")
    if external:
        await add_temporary(item, key)
        await item.get_by_label(key, exact=True).fill("6")
    if external and not host:
        await page.set_viewport_size({"width": 320, "height": 180})
    submit = item.get_by_role("button", name="一時指定を保存")
    try:
        await submit.press("Enter")
        await started.wait()
        if external:
            config_usage.update_temporary(key, "7", None)
        else:
            await item.get_by_label(key, exact=True).fill("6")
            await submit.press("Enter")
    finally:
        release.set()
    if external:
        await playwright.async_api.expect(item.get_by_role("alert")).to_contain_text("最新の値: 7")
        await playwright.async_api.expect(item.get_by_label(key, exact=True)).to_be_focused()
        field = item.get_by_label(key, exact=True)
        await playwright.async_api.expect(field).to_be_in_viewport(ratio=1)
        assert await measure(
            field,
            """input => {
              const box = input.getBoundingClientRect();
              return [box.top + 1, box.bottom - 1].every(y => document.elementFromPoint(box.x + box.width / 2, y) === input);
            }""",
        )
        await playwright.async_api.expect(item.get_by_label(key, exact=True)).to_have_value("6")
        assert config_usage.temporary_settings()[key] == "7"
    else:
        await expect_saved(item)
        assert config_usage.temporary_settings()[key] == "6"
    assert statuses == [200, 409 if external else 200]
    await _screenshot(page, f"temporary-{host}-external-{external}")
