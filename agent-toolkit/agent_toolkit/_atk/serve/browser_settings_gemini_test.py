import json
import pathlib
import time

import playwright.async_api
import pytest

from agent_toolkit._atk import (
    config_settings,
    usage_control,
)
from agent_toolkit._atk.serve.browser_settings_test import (  # noqa: F401  # pylint: disable=unused-import
    _open_setting,
    _screenshot,
    isolate_observation_refresh,
)
from agent_toolkit._common import usage_allocation, usage_observation
from agent_toolkit._testing.config_support import _main
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401  # pylint: disable=unused-import

pytestmark = [pytest.mark.browser]


@pytest.mark.cpu_limit(
    6.0,
    reason="実ブラウザーの設定画面とCLIでキーの変更を6回照合し、利用枠画面とCLI JSONを2状態で照合する。",
)
@pytest.mark.asyncio(loop_scope="session")
async def test_gemini_key_is_masked_and_does_not_unlock_usage(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    keys = ("dummy-cli-key", "dummy-browser-key", "dummy-cli-update", "dummy-browser-again")
    printed: list[str] = []
    now = time.time()
    store = usage_control.local_store()
    row = usage_allocation.Observation(
        engine="codex",
        account="fixture",
        observed_at=now - 120,
        windows=(usage_observation.QuotaWindow("codex", "fixture", "codex:secondary", 10, now + 3600, now - 120),),
    )
    assert store.record_inputs(store.snapshot().revisions, permissions=(), observations=(row,))

    def cli(*arguments: str) -> str:
        assert _main(tmp_path, *arguments) == 0
        out, err = capsys.readouterr()
        printed.append(out + err)
        return out

    claim = json.loads(cli("config", "usage", "--allocation", "claim"))["claim"]
    decision = tmp_path / "decision.json"
    decision.write_text(json.dumps({"claim": claim, "decision": {"reason": "締切を優先", "next_review_at": now + 900}}))
    cli("config", "usage", "--allocation", "commit", "--decision-file", str(decision))

    async def screen_field() -> playwright.async_api.Locator:
        await page.goto(screen_harness.base_url + "/settings")
        await page.get_by_role("navigation", name="設定の分類").get_by_text("接続・資格情報", exact=True).click()
        row = page.locator('[data-setting="gemini_api_key"]')
        await _open_setting(row)
        field = row.get_by_label("browser-test", exact=True)
        await expect(field).to_have_attribute("type", "password")
        return field

    async def screen_save(value: str) -> None:
        field = await screen_field()
        await field.fill(value)
        await page.locator('[data-setting="gemini_api_key"]').get_by_role("button", name="保存").click()
        await expect(page.locator('[data-setting="gemini_api_key"] .settings-item-result')).to_have_text("保存しました。")

    async def agree(registered: bool, *, usage: bool = False) -> None:
        await expect(await screen_field()).to_have_value("[REDACTED]" if registered else "")
        assert cli("config", "get", "gemini_api_key").strip() == ("[REDACTED]" if registered else "")
        printed.append(await page.content())
        saved = config_settings.config_file_path().read_text(encoding="utf-8")
        assert not any(key in text for key in keys for text in (*printed, saved))
        if not usage:
            return
        allocation = json.loads(cli("config", "usage", "--json"))["allocation"]
        benefit = allocation["google_benefit"]
        assert (benefit["key_registered"], benefit["credits_permitted"], benefit["available"]) == (registered, False, False)
        await page.goto(screen_harness.base_url + "/usage")
        content = page.locator("#usage-content")
        stamp = "async seconds => (await import('./static/usage_display.js')).displayTimeFromSeconds(seconds)"
        expected = [
            f"current: {str(allocation['current']).lower()} · reason: {allocation['reason']}",
            " · ".join(
                [
                    f"{key}: {await page.evaluate(stamp, allocation[key])}"
                    for key in ("observed_at", "updated_at", "next_check_at")
                ]
            ),
            f"google_benefit: key_registered: {str(registered).lower()} · credits_permitted: false · available: false",
            f"google_benefit: reason: {benefit['reason']}",
        ]
        for text in expected:
            await expect(content.get_by_text(text, exact=True)).to_be_visible()
        assert "キー登録や入金は不要" in benefit["reason"]
        printed.append(await page.content())
        assert not any(key in text for key in keys for text in printed)
        await _screenshot(page, f"usage-google-benefit-{str(registered).lower()}")

    cli("config", "set", "gemini_api_key", keys[0])
    await screen_harness.prepare_values()
    await agree(True, usage=True)
    await screen_save(keys[1])
    assert config_settings.load_config()["gemini_api_key"] == keys[1]
    await agree(True)
    cli("config", "set", "gemini_api_key", keys[2])
    await agree(True)
    await screen_save("")
    await agree(False, usage=True)
    permission = page.locator('[data-setting="google_credits_permitted"]')
    await _open_setting(permission)
    await permission.locator("select").select_option("true")
    await permission.get_by_role("button", name="保存").click()
    await expect(permission.locator(".settings-item-result")).to_have_text("保存しました。")
    benefit = json.loads(cli("config", "usage", "--json"))["allocation"]["google_benefit"]
    assert benefit["credits_permitted"] and not benefit["available"] and not benefit["key_registered"]
    group = page.locator(".metric-section").filter(has=permission)
    await expect(group).to_contain_text("credits_permitted: true · available: false")
    await expect(group).to_contain_text(benefit["reason"])
    cli("config", "set", "google_credits_permitted", "--clear")
    await screen_save(keys[3])
    await agree(True)
    cli("config", "set", "gemini_api_key", "--clear")
    await agree(False)
