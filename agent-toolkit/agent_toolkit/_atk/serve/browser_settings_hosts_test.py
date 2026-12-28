import asyncio
import pathlib
import re
import threading
import urllib.parse

import playwright.async_api
import pytest

from agent_toolkit._atk import (
    config_settings,
)
from agent_toolkit._atk.serve import settings_routes
from agent_toolkit._atk.serve.browser_settings_test import (  # noqa: F401
    _observe_settings_reads,
    _open_setting,
    _remotes,
    _screenshot,
    _wait_settings_read,
    isolate_observation_refresh,
)
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure_all, measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _wait_read_retry,
    expect_saved,
    press_when_ready,
    retry_pressed,
    watch_retry_presses,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses, wait_out_resends

pytestmark = [pytest.mark.browser]

_WATCH_FAILED_HOSTS = """() => {
    window.shownHosts = [];
    new MutationObserver(() => {
        for (const line of document.querySelectorAll("[data-failed-host]")) window.shownHosts.push(line.dataset.failedHost);
    }).observe(document.getElementById("settings-content"), {childList: true, subtree: true});
}"""


@pytest.mark.cpu_limit(1.5, reason="3ホストの入力欄の並びと、1回の保存操作での振り分けを実サーバーとブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_all_hosts_are_listed_in_one_item_and_saved_together(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remotes = _remotes(tmp_path, monkeypatch, ("alpha", "beta"))
    page = screen_harness.page
    await page.set_viewport_size({"width": 1280, "height": 900})
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    item = page.locator('[data-setting="serve_host"]')
    summary = item.locator(":scope > summary")
    await expect(summary).to_contain_text("browser-test: 127.0.0.1（次回起動: local-host） alpha: alpha-host beta: beta-host")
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
    await expect_saved(item)
    await expect(item.locator(".settings-draft-state")).to_be_hidden()
    assert config_settings.load_config()["serve_host"] == "local-new"
    assert sorted(remotes.updates, key=lambda update: update[0]) == [
        ("alpha", {"action": "set", "key": "serve_host", "value": "alpha-new"}),
        ("beta", {"action": "set", "key": "serve_host", "value": "beta-new"}),
    ]
    await expect(summary).to_contain_text("alpha: alpha-new beta: beta-new")


@pytest.mark.cpu_limit(1.5, reason="保存中の操作の継続と、同じ項目への続けた保存の順序を実サーバーとブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_saving_keeps_the_screen_usable_and_the_latest_save_wins(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remotes = _remotes(tmp_path, monkeypatch, ("alpha",))
    first = threading.Event()
    remotes.holds[("alpha", "first")] = first
    page = screen_harness.page
    await screen_harness.prepare_values()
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
        await expect_saved(port)
        await item.locator(":scope > summary").click()
        await expect(item).not_to_have_attribute("open", "")
        await _open_setting(item)
        await expect(field).to_be_editable()
        await field.fill("second")
        await save.click()
        await expect(row).to_have_attribute("data-saving", "")
    finally:
        first.set()
    await expect_saved(item)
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
            assert release.wait()
            raise ValueError("SSH先のatkが設定を保存できませんでした")
        real_update(host, payload, expected)

    monkeypatch.setattr(settings_routes, "_remote_update", update)
    page = screen_harness.page
    await screen_harness.prepare_values()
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
    await expect_saved(item)
    await expect(row.get_by_role("alert")).to_have_count(0)
    await expect(field).to_have_value("fixed")


@routed_responses
@pytest.mark.lasting_failures
@pytest.mark.asyncio(loop_scope="session")
async def test_failed_save_does_not_wait_for_the_retried_read(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    item = page.locator('[data-setting="serve_port"]')
    await _open_setting(item)
    field = item.get_by_label("browser-test", exact=True)
    await field.fill("54003")
    reads = 0

    async def fail(route: playwright.async_api.Route) -> None:
        nonlocal reads
        reads += route.request.method == "GET"
        await route.fulfill(status=503, json={"error": "一時的な失敗"})

    await page.route("**/api/settings*", fail)
    await page.evaluate("document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'settings', host: ''}}))")
    await _wait_read_retry(lambda: reads)
    await item.get_by_role("button", name="保存", exact=True).click()
    await expect(item.get_by_role("alert").filter(has_text="一時的な失敗")).to_be_visible()
    await expect(field).to_have_value("54003")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_unreachable_host_row_explains_itself_while_other_hosts_save(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remotes = _remotes(tmp_path, monkeypatch, ("alpha", "offline", "legacy"))
    remotes.failures["offline"] = settings_routes.WebInputError(
        "SSH先に接続できません", next_action="接続先とSSHの接続を確認する"
    )
    remotes.failures["legacy"] = config_access.ReadOnlyUnsupported()  # noqa: SLF001
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    item = page.locator('[data-setting="serve_host"]')
    await _open_setting(item)
    offline = item.locator('[data-host="offline"]')
    legacy = item.locator('[data-host="legacy"]')
    for host in (offline, legacy):
        await expect(host.get_by_text("取得できません", exact=True)).to_be_visible()
        await expect(host.locator(".settings-row-note")).to_be_empty()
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
    assert await measure_all(
        failures.locator("button"), "buttons => new Set(buttons.map(button => button.getBoundingClientRect().right)).size === 1"
    )
    lines = [await measured_box(line) for line in await failures.locator("[data-failed-host]").all()]
    assert lines[0] and lines[1] and lines[1]["y"] - lines[0]["y"] - lines[0]["height"] >= 8
    await _screenshot(page, "settings-unreachable-host")
    await item.get_by_label("alpha").fill("alpha-new")
    await item.get_by_role("button", name="保存", exact=True).click()
    await expect_saved(item)

    async def recover_on_retry(route: playwright.async_api.Route) -> None:
        assert route.request.method == "POST"
        del remotes.failures["offline"]
        await route.continue_()

    await page.route("**/api/settings/refresh?host=offline", recover_on_retry, times=1)
    await screen_harness.prepare_values()
    async with page.expect_response("**/api/settings?host=offline&selection=1") as refreshed:
        await page.evaluate("""document.dispatchEvent(new CustomEvent("atk-observation",
            {detail: {kind: "settings", host: "offline"}}))""")
    await (await refreshed.value).finished()
    await press_when_ready(failures.get_by_role("button", name="offlineの設定を再取得", exact=True))
    await expect(item.get_by_label("offline")).to_have_value("offline-host")


@pytest.mark.asyncio(loop_scope="session")
async def test_single_failed_refresh_keeps_the_host_row_until_it_repeats(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remotes = _remotes(tmp_path, monkeypatch, ("alpha",))
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await page.get_by_role("navigation", name="設定の分類").get_by_text("atk serve", exact=True).click()
    item = page.locator('[data-setting="serve_host"]')
    await _open_setting(item)
    field = item.get_by_label("alpha")
    failures = page.locator("#settings-group-serve [data-host-failures]")
    await expect(field).to_have_value("alpha-host")

    async def refresh() -> None:
        observations = screen_harness.observations
        async with page.expect_response("**/api/settings?host=alpha&selection=1") as refreshed:
            await observations.refresh("settings", "alpha", observations.get("settings", "alpha"))
        await (await refreshed.value).finished()

    remotes.failures["alpha"] = settings_routes.WebInputError(
        "SSH先に接続できません", next_action="接続先とSSHの接続を確認する"
    )
    await refresh()
    await expect(field).to_have_value("alpha-host")
    await expect(failures.locator('[data-failed-host="alpha"]')).to_have_count(0)
    await _screenshot(page, "settings-one-failure")
    await refresh()
    await expect(failures.locator('[data-failed-host="alpha"]')).to_contain_text("SSH先に接続できません")
    await _screenshot(page, "settings-two-failures")
    del remotes.failures["alpha"]
    remotes.values["alpha"]["serve_host"] = "alpha-new"
    await refresh()
    await expect(field).to_have_value("alpha-new")
    await expect(failures.locator('[data-failed-host="alpha"]')).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_host_summary_groups_nondefault_values(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remotes = _remotes(tmp_path, monkeypatch, ("stheno", "eco@circe"))
    for values in remotes.values.values():
        values.update(remote_hosts="[]", serve_host="same", serve_service="true")
    remotes.values["stheno"].update(
        serve_service="false", serve_encrypted_transport="true", x_api_env="X_BEARER_TOKEN=[REDACTED]"
    )
    candidates = ", ".join(f"agy:fixture-{index}/medium" for index in range(10))
    stage = remotes.local["settings"]["review_models"]["stage"]
    assert "error" not in stage
    stage["candidates"] = candidates
    page = screen_harness.page
    await page.set_viewport_size({"width": 1280, "height": 900})
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings")
    await page.get_by_role("button", name="atk serve", exact=True).click()
    expect = playwright.async_api.expect
    await expect(page.locator('[data-setting="serve_host"] [data-host="eco@circe"] input')).to_have_count(1)
    for key, value in (
        ("weekly_research_x_api", "false"),
        ("x_api_env", "stheno: X_BEARER_TOKEN=[REDACTED]"),
        ("serve_service", "stheno: false eco@circe: true"),
        ("serve_encrypted_transport", "browser-test: true（次回起動: false） stheno: true"),
        ("remote_hosts", 'browser-test: ["stheno", "eco@circe"]'),
    ):
        await expect(page.locator(f'[data-setting="{key}"] .settings-current-values')).to_have_text(value)
    await expect(page.locator('[data-setting="serve_host"] .settings-current-values')).to_contain_text(
        "stheno・eco@circe: same"
    )
    service = page.locator('[data-setting="serve_service"]')
    await expect(service).to_contain_text("反映: 次回のupdate-dotfiles")
    assert (await service.text_content() or "").count("update-dotfiles") == 1
    await _screenshot(page, "settings-grouped")
    await page.get_by_role("button", name="工程別モデル", exact=True).click()
    summaries = page.locator("#settings-group-models .settings-current-values")
    await expect(summaries.first).to_be_visible()
    assert await measure_all(summaries, "xs => xs.every(e => e.scrollWidth <= e.clientWidth)")
    review = page.locator('[data-setting="review_models"]')
    summary = review.locator(".settings-current-values")
    await expect(summary).to_contain_text("stheno・eco@circe: " + candidates)
    await _screenshot(page, "settings-models")
    await _open_setting(review)
    notes = review.locator(".settings-row-note")
    await expect(notes.last).to_contain_text(candidates)
    assert await measure_all(notes, "xs => xs.every(e => e.scrollWidth <= e.clientWidth)")


@routed_responses
@pytest.mark.parametrize("initial", (True, False))
@pytest.mark.parametrize("failed", (("",), ("alpha",), ("", "alpha"), ("", "alpha", "beta")))
@pytest.mark.asyncio(loop_scope="session")
async def test_one_retry_per_cause(
    screen_harness: _ScreenHarness,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    initial: bool,
    failed: tuple[str, ...],
) -> None:
    _remotes(tmp_path, monkeypatch, ("alpha", "beta"))
    await screen_harness.prepare_values()
    screen_harness.observations.app.config["PLANS_CONTEXT"].remote_hosts[:] = ["alpha", "beta"]
    page = screen_harness.page
    expect = playwright.async_api.expect
    broken = set(failed) if initial else set()
    unreachable = len(failed) == 3

    first_local = True

    async def respond(route: playwright.async_api.Route) -> None:
        nonlocal first_local
        host = urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query).get("host", [""])[0]
        if not initial and not host and first_local:
            first_local = False
            snapshot = await (await route.fetch()).json()
            snapshot["settings"]["serve_host"]["value"] = "preloaded-host"
            await route.fulfill(json=snapshot)
        elif host in broken and not await retry_pressed(page, "" if unreachable else host):
            await route.fulfill(status=400, json={"error": "Failed to fetch"})
        else:
            await route.continue_()

    await page.route(re.compile(r"/api/settings(?:\?|$)"), respond)
    await _observe_settings_reads(page)
    await page.goto(screen_harness.base_url + "/settings")
    if not initial:
        await _wait_settings_read(page)
        for host in ("", "alpha", "beta"):
            field = page.locator(f'[data-setting="serve_host"] [data-host="{host}"] input')
            await expect(field).to_have_value(f"{host or 'local'}-host")
        broken.update(failed)
        await page.evaluate("""() => document.dispatchEvent(new CustomEvent("atk-observation", {detail: {kind: "resync"}}))""")
    retry = page.get_by_role("button", name=re.compile(r"^(?:.+の設定を)?再取得$"))
    reasons = page.get_by_text("Failed to fetch", exact=False).filter(visible=True)
    await expect(retry).to_have_count(1)
    await expect(reasons).to_have_count(1)
    await _screenshot(page, f"read-error-{initial}-{len(failed)}-{failed[0]}")
    await watch_retry_presses(page)
    if failed != ("",) and "" in failed:
        await expect(page.locator("[data-failed-host]")).to_have_count(0)
    await page.evaluate(_WATCH_FAILED_HOSTS)
    for host in failed[:1] if unreachable else failed:
        target = page.locator(f'[data-failed-host="{host}"] button') if host else retry
        await target.click()
        remaining = 0 if unreachable else len(failed) - failed.index(host) - 1
        await expect(reasons).to_have_count(remaining)
        await expect(retry).to_have_count(remaining)
    for host in ("alpha", "beta"):
        await expect(page.locator(f'[data-setting="serve_host"] [data-host="{host}"] input')).to_have_count(1)
    if unreachable:
        assert await page.evaluate("window.shownHosts") == []


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_host_failure_from_before_the_recovery_is_read_again(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remotes(tmp_path, monkeypatch, ("alpha",))
    await screen_harness.prepare_values()
    page = screen_harness.page
    expect = playwright.async_api.expect
    cut = held = False
    started, release = asyncio.Event(), asyncio.Event()

    async def respond(route: playwright.async_api.Route) -> None:
        nonlocal held
        if held and "host=alpha" in route.request.url:
            held = False
            started.set()
            await release.wait()
            await route.abort()
        elif cut and not await retry_pressed(page):
            await route.abort()
        else:
            await route.continue_()

    async def read_again(host: str) -> None:
        await page.evaluate(
            """host => document.dispatchEvent(
                new CustomEvent("atk-observation", {detail: {kind: "settings", host}}))""",
            host,
        )

    await page.route(re.compile(r"/api/settings(?:\?|$)"), respond)
    await _observe_settings_reads(page)
    await page.goto(screen_harness.base_url + "/settings?group=serve")
    await _wait_settings_read(page)
    await expect(page.locator('[data-setting="serve_host"] [data-host="alpha"] input')).to_have_count(1)
    retry = page.get_by_role("button", name=re.compile(r"^(?:.+の設定を)?再取得$"))
    cut = True
    await read_again("")
    await expect(retry).to_have_count(1)
    held = True
    await read_again("alpha")
    await started.wait()
    await watch_retry_presses(page)
    await page.evaluate(_WATCH_FAILED_HOSTS)
    await retry.click()
    await expect(retry).to_have_count(0)
    async with page.expect_response("**/api/settings?host=alpha&selection=1") as again:
        release.set()
    await (await again.value).finished()
    await page.evaluate("() => new Promise(requestAnimationFrame)")
    assert await page.evaluate("window.shownHosts") == []


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_notices_during_a_slow_read_are_followed_by_one_read(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings")
    field = page.locator('[data-setting="serve_host"] [data-host=""] input')
    await playwright.async_api.expect(field).to_have_value("127.0.0.1")
    started, release = asyncio.Event(), asyncio.Event()
    count = 0

    async def hold(route: playwright.async_api.Route) -> None:
        nonlocal count
        count += 1
        snapshot = await (await route.fetch()).json()
        snapshot["settings"]["serve_host"] |= {"saved": f"read-{count}", "value": f"read-{count}"}
        started.set()
        await release.wait()
        await route.fulfill(json=snapshot)

    await page.route(re.compile(r"/api/settings$"), hold)
    notice = """() => document.dispatchEvent(new CustomEvent("atk-observation", {detail: {kind: "resync"}}))"""
    await page.evaluate(notice)
    await started.wait()
    for _ in range(5):
        await page.evaluate(notice)
    release.set()
    await playwright.async_api.expect(field).to_have_value("read-2")
    await page.evaluate("() => new Promise(requestAnimationFrame)")
    assert count == 2


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_saving_a_host_while_the_server_is_down_shows_one_cause(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remotes(tmp_path, monkeypatch, ("alpha",))
    await screen_harness.prepare_values()
    page = screen_harness.page
    expect = playwright.async_api.expect
    await _observe_settings_reads(page)
    await page.clock.install()
    await page.goto(screen_harness.base_url + "/settings?group=serve")
    await _wait_settings_read(page)
    item = page.locator('[data-setting="serve_host"]')
    await _open_setting(item)
    await expect(item.get_by_label("alpha")).to_have_value("alpha-host")
    oauth = page.locator("#settings-glatasks-oauth .settings-current-values")
    await expect(oauth).not_to_have_text("確認中…")
    before = await oauth.text_content()
    assert before
    await page.evaluate(_WATCH_FAILED_HOSTS)
    await page.route("**/api/**", lambda route: route.abort())
    await item.get_by_label("alpha").fill("alpha-new")
    await item.get_by_role("button", name="保存", exact=True).click()
    await expect(item).to_contain_text("自動で送り直しています")
    await wait_out_resends(page, item, "確かめられません")
    await expect(page.get_by_role("button", name=re.compile(r"^(?:.+の設定を)?再取得$"))).to_have_count(1)
    await expect(page.locator("#settings-glatasks-oauth button", has_text="再取得")).to_be_hidden()
    await expect(oauth).to_have_text(before)
    await expect(item.get_by_label("alpha")).to_have_value("alpha-new")
    assert await page.evaluate("window.shownHosts") == []


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_host_retry_keeps_focus_and_size_while_reading(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remotes(tmp_path, monkeypatch, ("alpha",))
    await screen_harness.prepare_values()
    screen_harness.observations.app.config["PLANS_CONTEXT"].remote_hosts[:] = ["alpha"]
    page = screen_harness.page
    expect = playwright.async_api.expect
    held = asyncio.Event()
    held.set()
    state = {"broken": True, "retries": 0}

    async def respond(route: playwright.async_api.Route) -> None:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query)
        if query.get("host") != ["alpha"]:
            await route.continue_()
            return
        if query.get("retry") == ["1"]:
            state["retries"] += 1
        await held.wait()
        if state["broken"]:
            await route.fulfill(status=400, json={"error": "Failed to fetch"})
        else:
            await route.continue_()

    await page.route(re.compile(r"/api/settings(?:\?|$)"), respond)
    for width in [320, 1280]:
        async with _at_viewport(page, width, 640):
            state["broken"] = True
            await page.goto(screen_harness.base_url + "/settings")
            line = page.locator('[data-failed-host="alpha"]')
            retry = line.get_by_role("button", name="alphaの設定を再取得")
            await expect(retry).to_be_visible()
            before = await measured_box(retry)
            await retry.focus()
            for broken in (True, False):
                state["broken"] = broken
                held.clear()
                retries = state["retries"]
                await retry.press("Enter")
                await expect(retry).to_have_attribute("aria-busy", "true")
                await expect(retry).to_have_attribute("aria-disabled", "true")
                await expect(retry).to_be_focused()
                assert await measured_box(retry) == before
                await _screenshot(page, f"settings-retry-busy-{width}")
                await retry.press("Enter")
                held.set()
                if broken:
                    await expect(retry).not_to_have_attribute("aria-busy", "true")
                    await expect(retry).to_be_focused()
                    assert await measured_box(retry) == before
                else:
                    await expect(line).to_have_count(0)
                assert state["retries"] == retries + 1
            await expect(page.locator("#settings-content section:not([hidden]) .settings-section-heading h3")).to_be_focused()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_host_retry_answered_pending_can_be_pressed_again(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remotes(tmp_path, monkeypatch, ("alpha",))
    await screen_harness.prepare_values()
    screen_harness.observations.app.config["PLANS_CONTEXT"].remote_hosts[:] = ["alpha"]
    page = screen_harness.page
    expect = playwright.async_api.expect
    retries: list[str] = []

    async def respond(route: playwright.async_api.Route) -> None:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query)
        if query.get("host") != ["alpha"]:
            await route.continue_()
            return
        if query.get("retry") == ["1"]:
            retries.append(route.request.url)
        if retries:
            await route.fulfill(json={"settings_state": "pending", "hosts": ["alpha"], "automatic_errors": {}})
        else:
            await route.fulfill(status=400, json={"error": "Failed to fetch"})

    await page.route(re.compile(r"/api/settings(?:\?|$)"), respond)
    await page.goto(screen_harness.base_url + "/settings")
    line = page.locator('[data-failed-host="alpha"]')
    retry = line.get_by_role("button", name="alphaの設定を再取得")
    await expect(retry).to_be_visible()
    for count in (1, 2):
        await retry.click()
        await expect(line).to_contain_text("設定を取得中です")
        await expect(retry).not_to_have_attribute("aria-busy", "true")
        await expect(retry).not_to_have_attribute("aria-disabled", "true")
        assert len(retries) == count


@pytest.mark.parametrize("payload", ["set", "budget"])
@pytest.mark.cpu_limit(1.5, reason="読み直しが終わる前の再描画でも、保存した値が残ることを実ブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_saved_value_stays_until_the_host_is_read_again(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    key, before, after = {
        "set": ("serve_host", "alpha-host", "alpha-new"),
        "budget": ("claude_payg_weekly_budget_usd", "10", "20"),
    }[payload]
    remotes = _remotes(tmp_path, monkeypatch, ("alpha",))
    remotes.values["alpha"][key] = before
    release = threading.Event()
    reading = threading.Event()

    def snapshot(host: str, **options: object) -> object:
        if remotes.updates:
            reading.set()
            assert release.wait()
        return remotes.snapshot(host, **options)

    monkeypatch.setattr(config_access, "remote_snapshot", snapshot)
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    category = "atk serve" if payload == "set" else "接続・利用枠"
    await page.get_by_role("navigation", name="設定の分類").get_by_text(category, exact=True).click()
    item = page.locator(f'[data-setting="{key}"]')
    field = item.locator('[data-host="alpha"] input')
    await expect(field).to_have_value(before)
    await _open_setting(item)
    try:
        await field.fill(after)
        await item.get_by_role("button", name="保存", exact=True).click()
        await expect_saved(item)
        await expect(field).to_have_value(after)
        await asyncio.to_thread(reading.wait)
        async with page.expect_response("**/api/settings?host=alpha&selection=1"):
            await page.evaluate("""() => document.dispatchEvent(
              new CustomEvent("atk-observation", {detail: {kind: "settings", host: "alpha"}}))""")
        async with page.expect_response(lambda response: response.url.endswith("/api/settings")):
            await page.evaluate("""() => document.dispatchEvent(
              new CustomEvent("atk-observation", {detail: {kind: "settings", host: ""}}))""")
        await expect(field).to_have_value(after)
        await expect(item.locator(".settings-draft-state")).to_be_hidden()
    finally:
        release.set()
    async with page.expect_response("**/api/settings?host=alpha&selection=1"):
        await page.evaluate("""() => document.dispatchEvent(
          new CustomEvent("atk-observation", {detail: {kind: "settings", host: "alpha"}}))""")
    await expect(field).to_have_value(after)
    assert remotes.values["alpha"][key] == after


@routed_responses
@pytest.mark.parametrize(
    ("key", "category", "secret", "after", "shown"),
    [
        ("gemini_payg_api_key", "接続・利用枠", "fixture-raw-31", "fixture-raw-31", "[REDACTED]"),
        (
            "claude_payg_env",
            "接続・利用枠",
            "fixture-raw-31",
            "ANTHROPIC_API_KEY=fixture-raw-31\nANTHROPIC_BASE_URL=https://example.invalid",
            "ANTHROPIC_API_KEY=[REDACTED]\nANTHROPIC_BASE_URL=https://example.invalid",
        ),
        ("protected_values", "秘匿値", "fixture-raw-31", "社内キー=fixture-raw-31", "社内キー=[REDACTED]"),
    ],
    ids=["gemini", "environment", "protected"],
)
@pytest.mark.cpu_limit(1.5, reason="秘匿値の保存後、読み直しが終わる前の見出しと欄を実ブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_saved_secret_is_masked_before_the_host_is_read_again(
    screen_harness: _ScreenHarness,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    category: str,
    secret: str,
    after: str,
    shown: str,
) -> None:
    remotes = _remotes(tmp_path, monkeypatch, ("alpha",))
    remotes.values["alpha"][key] = ""
    page = screen_harness.page
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await page.get_by_role("navigation", name="設定の分類").get_by_text(category, exact=True).click()
    item = page.locator(f'[data-setting="{key}"]')
    field = item.locator('[data-host="alpha"]').locator("input, textarea").first
    await expect(field).to_have_value("")
    await _open_setting(item)

    async def pending(route: playwright.async_api.Route) -> None:
        await route.fulfill(json={"settings_state": "pending", "hosts": ["alpha"], "automatic_errors": {}})

    await page.route("**/api/settings?host=alpha&selection=1", pending)
    await field.fill(after)
    await item.get_by_role("button", name="保存", exact=True).click()
    await expect_saved(item)
    assert remotes.updates == [("alpha", {"action": "set", "key": key, "value": after})]
    await expect(field).to_have_value(shown)
    await item.locator(":scope > summary").click()
    await expect(item.locator(".settings-current-values")).to_contain_text("[REDACTED]")
    assert secret not in await page.content()


@pytest.mark.parametrize("width", [1280, 320])
@pytest.mark.parametrize("key", ["serve_port", "serve_host", "serve_encrypted_transport"])
@pytest.mark.asyncio(loop_scope="session")
async def test_first_listen_save_keeps_the_next_host_in_place(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int, key: str
) -> None:
    _remotes(tmp_path, monkeypatch, ("alpha",))
    config_settings.save_config({**config_settings.load_config(), "serve_encrypted_transport": "true"})
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 800})
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings")
    await page.locator("#settings-search").fill(key)
    item = page.locator(f'[data-setting="{key}"]')
    await _open_setting(item)
    local = item.get_by_label("browser-test", exact=True)
    if key == "serve_encrypted_transport":
        await local.select_option("false")
    else:
        await local.fill("54003" if key == "serve_port" else "0.0.0.0")
    field = item.get_by_label("alpha", exact=True)
    await field.scroll_into_view_if_needed()
    before = await measured_box(field)
    await _screenshot(page, f"{key}-before-{width}")
    await item.get_by_role("button", name="保存", exact=True).press("Enter")
    await expect_saved(item)
    await playwright.async_api.expect(item.locator('[data-host=""] .settings-row-note')).to_contain_text("実行中:")
    after = await measured_box(field)
    await _screenshot(page, f"{key}-after-{width}")
    assert before and after and before["y"] == after["y"]
