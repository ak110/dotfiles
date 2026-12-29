import json
import pathlib
import time

import playwright.async_api
import pytest

from agent_toolkit._atk import (
    config_settings,
    usage_control,
)
from agent_toolkit._atk.serve.browser_settings_test import (  # noqa: F401
    _open_setting,
    _screenshot,
    isolate_observation_refresh,
)
from agent_toolkit._common import model_pricing, usage_allocation, usage_observation
from agent_toolkit._testing import limit_policies
from agent_toolkit._testing.config_support import _main
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import _browser_fixture, expect_saved  # noqa: F401

pytestmark = [pytest.mark.browser]


@pytest.mark.cpu_limit(
    6.0,
    reason="実ブラウザーの設定画面とCLIでキーの変更を6回照合し、利用枠画面とCLI JSONを2状態で照合する。",
)
@pytest.mark.asyncio(loop_scope="session")
async def test_gemini_key_is_masked_and_shows_prepay_conditions(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in list(model_pricing.MODEL_PRICES):
        if name.startswith("gemini-"):
            monkeypatch.delitem(model_pricing.MODEL_PRICES, name)
    page = screen_harness.page
    expect = playwright.async_api.expect
    keys = ("dummy-cli-key", "dummy-browser-key", "dummy-cli-update", "dummy-browser-again")
    printed: list[str] = []
    config_settings.save_config({**config_settings.load_config(), "gemini_api_key": "dummy-retired"})
    now = time.time()
    store = usage_control.local_store()
    row = usage_allocation.Observation(
        engine="codex",
        account="fixture",
        observed_at=now - 120,
        windows=(usage_observation.QuotaWindow("codex", "fixture", "codex:secondary", 10, now + 3600, now - 120),),
    )
    limit_policies.seed(store, permissions=(), observations=(row,))

    def cli(*arguments: str) -> str:
        assert _main(tmp_path, *arguments) == 0
        out, err = capsys.readouterr()
        printed.append(out + err)
        return out

    claimed = json.loads(cli("config", "allocation", "claim"))
    decision = tmp_path / "decision.json"
    decision.write_text(limit_policies.submission(claimed, "締切を優先"))
    cli("config", "allocation", "commit", "--decision-file", str(decision))

    checked_conditions = False

    async def screen_field() -> playwright.async_api.Locator:
        nonlocal checked_conditions
        await page.goto(screen_harness.base_url + "/settings?group=accounts")
        row = page.locator('[data-setting="gemini_credits_api_key"]')
        await _open_setting(row)
        if not checked_conditions:
            await expect(row).not_to_contain_text("既定値:")
            for term in ("前払い", "最低5ドル", "自動チャージ"):
                await expect(row).to_contain_text(term)
            for term in ("登録し直", "後払い", "約10分間", "請求書払い", "実費が上限なく", "同意", "1担当", "1つの環境"):
                await expect(row).not_to_contain_text(term)
            assert await measure(
                row,
                """e => e.querySelector('.setting-description').clientWidth ===
                e.querySelector('.settings-form-actions').clientWidth""",
            )
            await expect(row).not_to_contain_text("dummy-retired")
            await _screenshot(page, "gemini-settings")
            checked_conditions = True
        field = row.get_by_label("browser-test", exact=True)
        await expect(field).to_have_attribute("type", "password")
        return field

    async def screen_save(value: str) -> None:
        field = await screen_field()
        await field.fill(value)
        await page.locator('[data-setting="gemini_credits_api_key"]').get_by_role("button", name="保存").click()
        await expect_saved(page.locator('[data-setting="gemini_credits_api_key"]'))

    async def agree(registered: bool, *, usage: bool = False) -> None:
        await expect(await screen_field()).to_have_value("[REDACTED]" if registered else "")
        assert cli("config", "get", "gemini_credits_api_key").strip() == ("[REDACTED]" if registered else "")
        printed.append(await page.content())
        saved = config_settings.config_file_path().read_text(encoding="utf-8")
        assert not any(key in text for key in keys for text in (*printed, saved))
        if not usage:
            return
        allocation = json.loads(cli("config", "usage", "--json"))["allocation"]
        assert "google_benefit" not in allocation
        await screen_harness.prepare_values()
        await page.goto(screen_harness.base_url + "/usage")
        content = page.locator("#usage-content")
        await expect(content).not_to_contain_text("期間配分")
        await expect(content).not_to_contain_text("current:")
        await expect(content).not_to_contain_text("observed_at:")
        await expect(content).not_to_contain_text("Google特典")
        card = page.locator('[data-payg-engine="gemini"]')
        if registered:
            await expect(card).to_contain_text("モデル単価がないため従量課金を使えません")
        else:
            await expect(card).to_be_hidden()
        printed.append(await page.content())
        assert not any(key in text for key in keys for text in printed)
        await _screenshot(page, f"usage-google-benefit-{str(registered).lower()}")

    assert config_settings.load_config()["gemini_credits_api_key"] == "dummy-retired"
    await agree(True)
    cli("config", "set", "gemini_credits_api_key", keys[0])
    cli("config", "set", "gemini_payg_weekly_budget_usd", "10")
    cli("config", "set", "gemini_payg_api_key", "dummy-browser")
    await agree(True, usage=True)
    await screen_save(keys[1])
    assert config_settings.load_config()["gemini_credits_api_key"] == keys[1]
    await agree(True)
    cli("config", "set", "gemini_credits_api_key", keys[2])
    await agree(True)
    await screen_save("")
    cli("config", "set", "gemini_payg_api_key", "--clear")
    await agree(False, usage=True)
    await expect(page.locator('[data-setting="google_credits_permitted"]')).to_have_count(0)
    await screen_save(keys[3])
    await agree(True)
    cli("config", "set", "gemini_credits_api_key", "--clear")
    await agree(False)
