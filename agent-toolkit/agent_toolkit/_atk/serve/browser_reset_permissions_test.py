import pytest
from playwright.async_api import expect

from agent_toolkit._atk import config, usage_refresh
from agent_toolkit._atk.serve import settings_routes
from agent_toolkit._atk.serve.browser_support_test import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)

pytestmark = [pytest.mark.browser]


@pytest.fixture(autouse=True)
def isolate_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: [])


@pytest.mark.asyncio(loop_scope="session")
async def test_usage_does_not_offer_claude_reset_controls(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/usage")
    usage = page.locator("#screen-usage")
    refresh = usage.get_by_role("button", name="再取得")
    await expect(refresh).to_be_enabled()
    async with page.expect_response(lambda response: response.url.endswith("/api/usage/refresh")) as pending:
        await refresh.click()
    assert (await pending.value).ok
    await expect(usage.get_by_role("checkbox", name="手動リセットを推奨する")).to_have_count(0)
    await expect(usage.get_by_role("button", name="リセット権を登録")).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_settings_does_not_offer_any_reset_controls(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/settings")
    await expect(page.get_by_role("navigation", name="設定の分類")).to_be_visible()
    settings = page.locator("#settings-content")
    await expect(settings.get_by_label("手動リセットを推奨する")).to_have_count(0)


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_generic_settings_api_never_writes_reset_settings(screen_harness: _ScreenHarness, monkeypatch, remote) -> None:
    calls = []
    monkeypatch.setattr(config, "update_settings", lambda payload: calls.append(("local", payload)))
    monkeypatch.setattr(settings_routes, "_remote_hosts", lambda **_kwargs: ("old-host",))
    monkeypatch.setattr(settings_routes, "_remote_update", lambda host, payload, *_: calls.append((host, payload)))
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/usage")
    url = "/api/settings?host=old-host" if remote else "/api/settings"
    statuses = await page.evaluate(
        """async url => {
          const calls = [
            {action: "set", key: "codex_auto_reset", value: "true"},
            {action: "set", key: "claude_auto_reset", value: "true"},
            {action: "set", key: "usage_reset_permissions", value: "[]"},
            {action: "reset-reissue", id: "old"},
            {action: "set", key: "codex_fast_mode", value: "false"},
          ];
          const statuses = [];
          for (const payload of calls) {
            const response = await fetch(url, {method: "POST", headers: {"Content-Type": "application/json"},
              body: JSON.stringify(payload)});
            statuses.push(response.status);
          }
          return statuses;
        }""",
        url,
    )
    assert statuses == [400, 400, 400, 400, 200]
    assert calls == [("old-host" if remote else "local", {"action": "set", "key": "codex_fast_mode", "value": "false"})]
