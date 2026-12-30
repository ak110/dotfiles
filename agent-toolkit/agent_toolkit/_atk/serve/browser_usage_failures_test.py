import time

import playwright.async_api
import pytest

from agent_toolkit._atk import claude_connection, claude_usage_refresh, usage_failures, usage_refresh
from agent_toolkit._atk.serve import usage_routes
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import usage_observation, usage_settings
from agent_toolkit._common.claude_connection import Connection
from agent_toolkit._testing import fixed_responses, isolation, usage_routes_support
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _at_viewport, _browser_fixture  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser, pytest.mark.asyncio(loop_scope="session")]

_REFRESH = usage_refresh.refresh
_WEEK = 7 * 86400
_expect = playwright.async_api.expect


def _signed_out(host: str, name: str, command: str) -> str:
    return f"{host}の{name}のログインが切れています。{host}で「{command}」を実行し、ログインしてください。"


def _observe_codex(age: float) -> None:
    now = time.time()
    usage_settings.record_metadata("codex", {"account": "fixture"})
    usage_observation.observe(
        [
            usage_observation.QuotaWindow(
                "codex", "fixture", "codex:primary", 40, now + 3 * 86400, now - age, duration_seconds=_WEEK
            )
        ]
    )


async def test_codex_sign_out_is_shown_right_after_a_successful_reading(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def signed_out(read) -> None:
        async def request(_method: str, _params: object) -> dict[str, object]:
            return {"account": None, "requiresOpenaiAuth": True}

        await read(request)

    isolation.allow_usage_refresh(monkeypatch)
    monkeypatch.setattr(usage_refresh, "refresh", _REFRESH)
    monkeypatch.setattr(usage_refresh.codex_models, "with_app_server", signed_out)
    monkeypatch.setattr(claude_connection, "observation_connection", lambda: Connection("subscription"))
    monkeypatch.setattr(claude_usage_refresh, "refresh_claude", lambda *_args, **_kwargs: [])
    _observe_codex(60)
    page = screen_harness.page
    await screen_harness.prepare_values()
    for width, height in ((1280, 800), (320, 640)):
        async with _at_viewport(page, width, height):
            await page.goto(screen_harness.base_url + "/usage")
            await _expect(page.get_by_role("progressbar", name="週 · 第1枠の使用率")).to_have_attribute("value", "40")
            status = page.locator("#update-status")
            await _expect(status.get_by_role("status")).to_have_text(_signed_out("browser-test", "Codex", "codex login"))
            await _expect(status).not_to_contain_text("自動でやり直しています")
            await _expect(page.locator("#usage-content")).not_to_contain_text("ログイン")
            await _expect(page.locator("#usage-content")).not_to_contain_text("取得できません")


@pytest.mark.parametrize(("kind", "shown"), [("sign_in", True), ("other", False)])
async def test_failure_text_does_not_decide_whether_it_is_shown(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch, kind, shown: bool
) -> None:
    text = "言い換えた文" if shown else "Claude: 認証"
    failures: list[usage_failures.Failure] = [{"engine": "codex", "kind": kind, "message": text}]
    isolation.allow_usage_refresh(monkeypatch)
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: usage_refresh.RefreshResult(failures))
    _observe_codex(60)
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    await _expect(page.get_by_role("progressbar", name="週 · 第1枠の使用率")).to_have_attribute("value", "40")
    status = page.locator("#update-status")
    if shown:
        await _expect(status).to_contain_text(_signed_out("browser-test", "Codex", "codex login"))
    else:
        await _expect(status).to_be_hidden()


async def test_sign_out_of_older_and_newer_hosts_is_shown_with_the_product(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    window = {
        "engine": "codex",
        "window_id": "codex:primary",
        "scope": "all",
        "used_percent": 20,
        "observed_at": now - 60,
        "resets_at": now + 3 * 86400,
        "duration_seconds": _WEEK,
    }
    old_text = "Codex: ValueError: Codexのサブスクリプションアカウントを確認できない"
    signed_out = usage_failures.from_error("codex", usage_failures.SignInError("言い換えた文"))
    failures = {
        "old-host": {"refresh_failures": [old_text]},
        "new-host": usage_failures.fields([signed_out]),
        "claude-host": {"refresh_failures": ["Claude: ValueError: claude auth statusで認証状態を確認してください"]},
        "slow-host": {"refresh_failures": ["Codex: ValueError: 時間内に応答しませんでした"]},
    }

    def remote_snapshot(host: str, **_kwargs):
        display = {
            "windows": [window, {**window, "engine": "claude", "window_id": "weekly_all"}],
            "metadata": {},
            "accounts": {},
            **failures[host],
        }
        return {"settings": {}, "usage_display": display}, None

    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: tuple(failures))
    fixed_responses.hosts(monkeypatch, tuple(failures))
    monkeypatch.setattr(config_access, "remote_snapshot", remote_snapshot)
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    sections = page.locator("#usage-content .metric-section")
    await _expect(sections.filter(has_text="Codex（old-host）")).to_contain_text(
        _signed_out("old-host", "Codex", "codex login")
    )
    await _expect(sections.filter(has_text="Codex（new-host）")).to_contain_text(
        _signed_out("new-host", "Codex", "codex login")
    )
    await _expect(sections.filter(has_text="Claude（claude-host）")).to_contain_text(
        _signed_out("claude-host", "Claude", "claude auth login")
    )
    await _expect(page.locator("#usage-content")).not_to_contain_text("Error")
    await _expect(sections.filter(has_text="Codex（slow-host）")).to_be_visible()
    await _expect(sections.filter(has_text="Codex（slow-host）")).not_to_contain_text("取得できません")


async def test_card_of_another_host_alone_is_named_after_that_host(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    signed_out = usage_failures.from_error("codex", usage_failures.SignInError("未ログイン"))
    isolation.allow_usage_refresh(monkeypatch)
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: usage_refresh.RefreshResult([signed_out]))
    now = time.time()
    window = {
        "engine": "codex",
        "window_id": "codex:primary",
        "scope": "all",
        "used_percent": 20,
        "observed_at": now - 60,
        "resets_at": now + 3 * 86400,
        "duration_seconds": _WEEK,
    }
    display = {"windows": [window], "metadata": {}, "accounts": {}, "refresh_failures": []}
    monkeypatch.setattr(usage_routes, "_payg_remote_hosts", lambda: ("euryale",))
    fixed_responses.hosts(monkeypatch, ("euryale",))
    fixed_responses.snapshot(monkeypatch, {"settings": {}, "usage_display": display})
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/usage")
    await _expect(page.locator("#update-status")).to_contain_text(_signed_out("browser-test", "Codex", "codex login"))
    await _expect(page.locator("#usage-content h3").filter(has_text="Codex")).to_have_text("Codex（euryale）")


@routed_responses
@pytest.mark.parametrize("codex_failed", [False, True])
async def test_antigravity_sign_out_is_shown_with_recent_values(screen_harness: _ScreenHarness, codex_failed: bool) -> None:
    now = time.time()
    week = {"observed_at": now, "resets_at": now + 86400, "duration_seconds": _WEEK}
    codex = {**week, "engine": "codex", "window_id": "codex:primary", "scope": "all", "used_percent": 20}
    quota = {**week, "group": "Gemini Models", "name": "Weekly Remaining", "remaining_fraction": 0.6}
    failures = [usage_failures.without_reason("agy", usage_failures.SignInError())]
    if codex_failed:
        failures.append(usage_failures.without_reason("codex"))
    payload = {
        "windows": [codex],
        **usage_failures.fields(failures),
        "antigravity": {"windows": [quota], "observed_at": now - 60, "stale": True},
    }

    async def usage(route: playwright.async_api.Route) -> None:
        await route.fulfill(json=payload)

    page = screen_harness.page
    await page.route("**/api/usage", usage)
    await page.goto(screen_harness.base_url + "/usage")
    status = page.locator("#update-status").get_by_role("status")
    await _expect(status).to_have_text(_signed_out("browser-test", "Antigravity", "agy"))


@routed_responses
async def test_response_of_an_older_server_is_still_displayed(screen_harness: _ScreenHarness) -> None:
    now = time.time()
    quota = {"group": "Gemini Models", "name": "Weekly Remaining", "remaining_fraction": 0.4, "resets_at": now + 86400}

    async def usage(route: playwright.async_api.Route) -> None:
        payload = {
            "windows": [],
            "metadata": {},
            "refresh_failures": ["Codex: 接続できない"],
            "antigravity": {"windows": [quota], "observed_at": now},
        }
        await route.fulfill(json=payload)

    page = screen_harness.page
    await page.route("**/api/usage", usage)
    await page.goto(screen_harness.base_url + "/usage")
    card = page.get_by_role("region", name="Antigravity", exact=True)
    await _expect(card.get_by_role("progressbar", name="Gemini Models・Weekly Remainingの使用率")).to_have_attribute(
        "value", "60"
    )
    await _expect(page.locator("#update-status")).to_contain_text("利用枠を取得できません。")


async def test_unreadable_usage_is_not_an_empty_observation(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    def locked(**_kwargs: object) -> None:
        raise OSError("database unavailable")

    store = screen_harness.observations
    await store.stop()
    page = screen_harness.page
    status = page.locator("#update-status")
    advice = status.locator("[data-update-advice]")
    empty = page.locator("#usage-content .empty-state")
    with monkeypatch.context() as patch:
        patch.setattr(usage_observation, "snapshot", locked)
        await page.goto(screen_harness.base_url + "/usage")
        await _expect(status.get_by_role("status")).to_have_text("利用枠を取得できません。")
        await _expect(advice).to_be_empty()
        await _expect(status.get_by_role("button", name="再取得")).to_be_visible()
        await _expect(empty).to_have_count(0)
        await usage_routes_support.tick(store.app.test_client(), "local-usage")

    await page.reload()
    await _expect(empty).to_be_visible()
    await _expect(status.get_by_role("status")).to_have_text("利用枠を取得できません。")
    await _expect(advice).to_be_empty()
