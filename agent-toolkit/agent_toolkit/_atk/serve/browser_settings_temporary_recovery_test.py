import asyncio
import json
import pathlib
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen, config_settings, config_usage
from agent_toolkit._atk.serve.browser_settings_recovery_test import _READ_AGAIN
from agent_toolkit._atk.serve.browser_settings_test import (  # noqa: F401
    _observe_settings_reads,
    _open_setting,
    _temporary_host,
    _wait_settings_read,
    add_temporary,
    isolate_observation_refresh,
)
from agent_toolkit._common import usage_settings
from agent_toolkit._testing import serve_layout_guard
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    assert_screen_layout,
    expect_saved,
    press_when_ready,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses, wait_out_resends

pytestmark = [pytest.mark.browser]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("failed", [(), (1,), (1, 2)])
async def test_consecutive_temporary_removals_show_each_result(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, failed: tuple[int, ...]
) -> None:
    values = {"claude_code_mode": config_settings.MUTABLE_KEY_DEFAULTS["claude_code_mode"], "codex_payg_weekly_budget_usd": "5"}
    for key, value in values.items():
        config_usage.update_temporary(key, value, None)
    page = screen_harness.page
    expect = playwright.async_api.expect
    release = asyncio.Event()
    sent: list[str] = []

    async def save(route: playwright.async_api.Route) -> None:
        if route.request.method != "POST":
            await route.continue_()
            return
        payload = route.request.post_data_json
        assert isinstance(payload, dict)
        sent.append(payload["key"])
        number = len(sent)
        await release.wait()
        if number in failed:
            await route.fulfill(status=400, json={"error": f"合成の失敗{number}。"})
        else:
            await route.continue_()

    await page.route("**/api/settings", save)
    await page.clock.install()
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    for key in values:
        remove = item.get_by_role("button", name=f"{key}を解除", exact=True)
        await remove.press("Enter")
        await expect(remove).to_have_attribute("aria-busy", "true")
        await remove.press("Enter")
    release.set()
    left = len(failed)
    await expect(item.locator("summary")).to_contain_text(f"{left}件" if left else "なし")
    for number, key in enumerate(values, 1):
        if number not in failed:
            await expect(item.locator(f'[data-temporary-key="{key}"]')).to_have_count(0)
            continue
        alert = item.locator(f'[data-temporary-key="{key}"]').get_by_role("alert")
        await expect(alert).to_have_text(f"解除できませんでした: 合成の失敗{number}。")
    if 2 not in failed:
        await expect(page.locator("#operation-notice")).to_contain_text("codex_payg_weekly_budget_usdを解除しました。")
    assert sent == list(values)
    assert len(config_screen.settings_snapshot(tmp_path)["temporary"]["values"]) == left
    if len(failed) == 2:
        await page.unroute("**/api/settings", save)
        await page.route(
            "**/api/settings", lambda route: route.abort() if route.request.method == "POST" else route.continue_()
        )
        row = item.locator('[data-temporary-key="claude_code_mode"]')
        await row.get_by_role("button", name="claude_code_modeを解除", exact=True).click()
        await expect(row).to_contain_text("自動で送り直しています")
        await wait_out_resends(page, row, "もう一度解除してください。")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_value_and_deadline_added_together_are_saved_in_one_request(screen_harness: _ScreenHarness) -> None:
    key = "codex_payg_weekly_budget_usd"
    page = screen_harness.page
    expect = playwright.async_api.expect
    sent: list[typing.Any] = []

    def record(request: playwright.async_api.Request) -> None:
        if request.method == "POST" and request.url.endswith("/api/settings"):
            sent.append(request.post_data_json)

    page.on("request", record)
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    until, save = item.get_by_label("until", exact=True), item.get_by_role("button", name="一時指定を保存")
    await until.fill("2099-01-02T03:04")
    await save.click()
    await expect(item.get_by_role("alert")).to_contain_text("「追加」で項目を選んでください")
    assert not sent
    await add_temporary(item, key)
    await item.get_by_label(key, exact=True).fill("7")
    await save.click()
    await expect_saved(item)
    await expect(item.get_by_role("alert")).to_have_count(0)
    await expect(item.locator(".settings-draft-state")).to_be_hidden()
    assert [(payload["action"], payload["key"], payload["value"]) for payload in sent] == [("temporary", key, "7")]
    assert config_usage.read_settings()["until"]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_typed_temporary_value_survives_changes_made_elsewhere(screen_harness: _ScreenHarness) -> None:
    key = "codex_payg_weekly_budget_usd"
    config_usage.update_temporary(key, "5", "2099-01-02T03:04:05+00:00")
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    value, until = item.get_by_label(key, exact=True), item.get_by_label("until", exact=True)
    await value.fill("7")
    before = await until.input_value()
    config_usage.update_temporary(key, "5", "2099-02-03T04:05:06+00:00")
    await page.evaluate(_READ_AGAIN)
    await expect(until).not_to_have_value(before)
    await expect(value).to_have_value("7")
    await expect(value).to_be_focused()
    config_usage.update_temporary(None, None, None)
    await page.evaluate(_READ_AGAIN)
    await expect(item.locator("summary")).to_contain_text("なし")
    await expect(value).to_have_value("7")
    await expect(value).to_be_focused()
    await value.press("Enter")
    await expect(item.locator("summary")).to_contain_text("1件")
    assert config_usage.temporary_settings() == {key: "7"}


@routed_responses
@pytest.mark.parametrize("change", ["value", "removed"])
@pytest.mark.asyncio(loop_scope="session")
async def test_saving_only_the_deadline_never_restores_a_value_changed_elsewhere(
    screen_harness: _ScreenHarness, change: str
) -> None:
    key = "codex_payg_weekly_budget_usd"
    config_usage.update_temporary(key, "5", None)
    page = screen_harness.page
    expect = playwright.async_api.expect
    refused, reads = asyncio.Event(), asyncio.Event()
    reads.set()

    async def settings(route: playwright.async_api.Route) -> None:
        if route.request.method == "GET":
            response = await route.fetch()
            await reads.wait()
            await route.fulfill(response=response)
            return
        response = await route.fetch()
        refused.set()
        await route.fulfill(response=response)

    await page.route("**/api/settings", settings)
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    value, until = item.get_by_label(key, exact=True), item.get_by_label("until", exact=True)
    await expect(value).to_have_value("5")
    await until.fill("2099-01-02T03:04:05")
    reads.clear()
    config_usage.update_temporary(key, "0" if change == "value" else None, None)
    try:
        await item.get_by_role("button", name="一時指定を保存").click()
        await refused.wait()
        assert config_usage.temporary_settings() == ({key: "0"} if change == "value" else {})
    finally:
        reads.set()
    await expect(item.get_by_role("alert")).to_contain_text("変更されました" if change == "value" else "解除されました")
    await expect(until).to_have_value("2099-01-02T03:04:05")
    if change == "removed":
        await expect(value).to_have_count(0)
        return
    await expect(value).to_have_value("0")
    await item.get_by_role("button", name="一時指定を保存").click()
    await expect_saved(item)
    assert config_usage.temporary_settings() == {key: "0"}
    assert config_usage.read_settings()["until"]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_deadline_changed_while_saving_keeps_its_own_result(screen_harness: _ScreenHarness) -> None:
    key = "codex_payg_weekly_budget_usd"
    config_usage.update_temporary(key, "5", None)
    page = screen_harness.page
    expect = playwright.async_api.expect
    started, allowed = (asyncio.Event(), asyncio.Event()), (asyncio.Event(), asyncio.Event())
    sent = 0

    async def save(route: playwright.async_api.Route) -> None:
        nonlocal sent
        if route.request.method != "POST":
            await route.continue_()
            return
        number, sent = sent, sent + 1
        started[number].set()
        await allowed[number].wait()
        if number:
            await route.fulfill(status=400, json={"error": "合成の拒否。"})
        else:
            await route.continue_()

    await page.route("**/api/settings", save)
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    value, until = item.get_by_label(key, exact=True), item.get_by_label("until", exact=True)
    submit = item.get_by_role("button", name="一時指定を保存")
    done = page.get_by_text("を保存しました。")
    try:
        await value.fill("7")
        await until.fill("2099-01-02T03:04:05")
        await submit.click()
        await started[0].wait()
        await until.fill("2099-02-03T04:05:06")
        await submit.click()
        allowed[0].set()
        await started[1].wait()
        await expect(done).to_have_count(0)
        await expect(item.get_by_text("保存中", exact=True)).to_be_visible()
    finally:
        for event in allowed:
            event.set()
    await expect(item.get_by_role("alert")).to_contain_text("合成の拒否")
    await expect(done).to_contain_text(f"（{key}）を保存しました。")
    await expect(until).to_have_value("2099-02-03T04:05:06")
    assert config_usage.temporary_settings() == {key: "7"}


@routed_responses
@pytest.mark.parametrize("refused", [True, False])
@pytest.mark.parametrize("retype", ["7", "8", ""])
@pytest.mark.asyncio(loop_scope="session")
async def test_cancelling_an_addition_keeps_only_later_input(
    screen_harness: _ScreenHarness, refused: bool, retype: str
) -> None:
    key = "codex_payg_weekly_budget_usd"
    page = screen_harness.page
    expect = playwright.async_api.expect
    started, allowed = asyncio.Event(), asyncio.Event()

    async def save(route: playwright.async_api.Route) -> None:
        if route.request.method == "POST" and not started.is_set():
            started.set()
            await allowed.wait()
            if refused:
                await route.fulfill(status=400, json={"error": "合成の拒否。"})
            else:
                await route.continue_()
        else:
            await route.continue_()

    await page.route("**/api/settings", save)
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    await add_temporary(item, key)
    await item.get_by_label(key, exact=True).fill("7")
    await item.get_by_role("button", name="一時指定を保存").click()
    try:
        await started.wait()
        await item.get_by_role("button", name=f"{key}の取消").click()
        field = item.get_by_label(key, exact=True)
        if retype:
            await field.fill(retype)
    finally:
        allowed.set()
    await expect(page.locator("#operation-notice")).to_contain_text(f"{key}を解除しました。")
    assert not config_usage.temporary_settings()
    if retype:
        await expect(field).to_have_value(retype)
        await expect(item.get_by_role("alert")).to_have_count(0)
        await expect(field).to_be_focused()
        await item.get_by_role("button", name="一時指定を保存").press("Enter")
        await expect_saved(item)
        assert config_usage.temporary_settings() == {key: retype}
    else:
        await expect(field).to_have_count(0)
        await expect(item.locator(".settings-draft-state")).to_be_hidden()


@routed_responses
@pytest.mark.parametrize("order", ["refused", "saved", "cancelled"])
@pytest.mark.asyncio(loop_scope="session")
async def test_saving_while_a_removal_is_answered_keeps_the_row_and_its_result(
    screen_harness: _ScreenHarness, order: str
) -> None:
    key = "codex_payg_weekly_budget_usd"
    config_usage.update_temporary(key, "5", None)
    page = screen_harness.page
    expect = playwright.async_api.expect
    started, allowed = (asyncio.Event(), asyncio.Event()), (asyncio.Event(), asyncio.Event())
    sent = 0

    async def save(route: playwright.async_api.Route) -> None:
        nonlocal sent
        if route.request.method != "POST" or sent == len(started):
            await route.continue_()
            return
        number, sent = sent, sent + 1
        started[number].set()
        await allowed[number].wait()
        if number and order != "saved":
            await route.fulfill(status=400, json={"error": "合成の拒否。"})
        else:
            await route.continue_()

    await page.route("**/api/settings", save)
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    value, row = item.get_by_label(key, exact=True), item.locator(f'[data-temporary-key="{key}"]')
    cancel = row.get_by_role("button", name=f"{key}の取消")
    saving = item.get_by_text("保存中", exact=True)
    try:
        await item.get_by_role("button", name=f"{key}を解除").click()
        await started[0].wait()
        await value.fill("9")
        await value.press("Enter")
        allowed[0].set()
        await started[1].wait()
        await expect(page.locator("#operation-notice")).to_contain_text(f"{key}を解除しました。")
        await expect(value).to_have_value("9")
        await expect(saving).to_be_visible()
        if order == "cancelled":
            await cancel.click()
    finally:
        for event in allowed:
            event.set()
    if order == "saved":
        await expect_saved(item)
        await expect(row.get_by_role("button", name=f"{key}を解除")).to_be_visible()
    elif order == "refused":
        await expect(row.get_by_role("alert")).to_contain_text("合成の拒否")
        await expect(cancel).to_be_visible()
    else:
        await expect(row).to_have_count(0)
        await expect(item.locator(".settings-draft-state")).to_be_hidden()
    await expect(saving).to_have_count(0)
    if order != "cancelled":
        await expect(row).to_have_count(1)
        await expect(value).to_have_value("9")
    assert config_usage.temporary_settings() == ({key: "9"} if order == "saved" else {})


@routed_responses
@pytest.mark.cpu_limit(3.0, reason="2幅×2フォントで一時指定失敗の配置を同じサーバーとブラウザーで順に検証する。")
@pytest.mark.asyncio(loop_scope="session")
async def test_each_temporary_failure_stays_nearer_to_its_own_row(screen_harness: _ScreenHarness) -> None:
    saved, removed = "claude_payg_weekly_budget_usd", "codex_payg_weekly_budget_usd"
    for key in (saved, removed):
        config_usage.update_temporary(key, "5", None)
    page = screen_harness.page
    expect = playwright.async_api.expect

    async def refuse(route: playwright.async_api.Route) -> None:
        if route.request.method == "POST":
            await route.fulfill(status=400, json={"error": "合成の拒否。"})
        else:
            await route.continue_()

    await page.route("**/api/settings", refuse)
    for width in (1280, 320):
        async with _at_viewport(page, width, 800):
            for wide_font in (False, True):
                await page.goto(screen_harness.base_url + "/settings?group=temporary")
                if wide_font:
                    # 項目名が折り返すと、欄と結果の文が離れる。 pyfltr: allow-comment(判断の理由)
                    await page.add_style_tag(
                        content=':root { --font-family-base: "Liberation Mono", "DejaVu Sans Mono", monospace; }'
                    )
                item = page.locator('[data-temporary-host=""]')
                await _open_setting(item)
                alerts = item.get_by_role("alert")
                save = item.get_by_role("button", name="一時指定を保存")

                async def check(count: int, target: playwright.async_api.Locator = alerts) -> None:
                    await expect(target).to_have_count(count)
                    assert await page.evaluate(serve_layout_guard.GROUP_GAPS_SCRIPT) == []
                    measured = await measure(page.locator("#settings-group-temporary"), serve_layout_guard.FIELD_GRID_SCRIPT)
                    assert measured["inside"] == [4] and not measured["awayFromControl"], measured

                await item.get_by_role("button", name=f"{removed}を解除").click()
                await check(1)
                await item.get_by_label("until", exact=True).fill("2099-01-02T03:04:05")
                await save.click()
                await check(2)
                await item.get_by_label(saved, exact=True).fill("7")
                await save.click()
                await check(3)
                await item.get_by_role("button", name="一時指定を全解除").click()
                await page.get_by_role("button", name="全解除する").click()
                await check(4)
                await assert_screen_layout(page)


@pytest.mark.parametrize("group", ["temporary", "models"])
@pytest.mark.asyncio(loop_scope="session")
async def test_line_breaks_in_model_candidates_are_not_sent(screen_harness: _ScreenHarness, group: str) -> None:
    key, first, second = "write_models", "claude:opus/high", "codex:sol/medium"
    page = screen_harness.page
    expect = playwright.async_api.expect
    if group == "temporary":
        config_usage.update_temporary(key, first, None)
    await page.goto(f"{screen_harness.base_url}/settings?group={group}")
    item = page.locator('[data-temporary-host=""]' if group == "temporary" else f'[data-setting="{key}"]')
    await _open_setting(item)
    field = item.locator("textarea")
    await field.fill("")
    await field.press_sequentially(f"{first},")
    await field.press("Enter")
    await field.press_sequentially(second)
    await field.press("Enter")
    await item.get_by_role("button", name="一時指定を保存" if group == "temporary" else "保存", exact=True).click()
    await expect_saved(item)
    await expect(item.get_by_role("alert")).to_have_count(0)
    await expect(field).to_have_value(f"{first},{second}")
    saved = config_usage.temporary_settings().get(key) if group == "temporary" else config_screen.saved_setting_value(key)
    assert saved == f"{first},{second}"


@pytest.mark.asyncio(loop_scope="session")
async def test_choosing_an_item_with_arrow_keys_adds_only_the_chosen_one(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator('[data-temporary-host=""]')
    await _open_setting(item)
    picker, rows = item.get_by_label("追加", exact=True), item.locator("[data-temporary-key]")
    await picker.focus()
    for _ in range(2):
        await page.keyboard.press("ArrowDown")
    await expect(rows).to_have_count(0)
    await expect(picker).to_be_focused()
    chosen = await picker.input_value()
    assert chosen
    await page.keyboard.press("Tab")
    await page.keyboard.press("Enter")
    await expect(rows).to_have_count(1)
    await expect(item.get_by_label(chosen, exact=True)).to_be_focused()


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="長い値の行を3つの大きさの実ブラウザーで描き、解除の結果の位置を確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_long_model_candidates_and_a_failure_stay_readable(screen_harness: _ScreenHarness) -> None:
    key, long = "review_models", "claude:opus[1m]/high,codex:sol/medium,claude:sonnet/medium"
    settings_path = usage_settings.settings_path()
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    values = {key: long, "codex_payg_weekly_budget_usd": "5", "claude_payg_weekly_budget_usd": "7", "claude_code_mode": "true"}
    settings_path.write_text(json.dumps({"values": values}), encoding="utf-8")
    page = screen_harness.page
    expect = playwright.async_api.expect

    async def save(route: playwright.async_api.Route) -> None:
        payload = route.request.post_data_json if route.request.method == "POST" else {}
        if payload and payload["key"] == "codex_payg_weekly_budget_usd":
            await route.fulfill(status=400, json={"error": "合成の失敗。"})
        else:
            await route.continue_()

    await page.route("**/api/settings", save)
    item = page.locator('[data-temporary-host=""]')
    for width, height in ((1280, 800), (390, 844), (320, 640)):
        async with _at_viewport(page, width, height):
            await page.goto(screen_harness.base_url + "/settings?group=temporary")
            await _open_setting(item)
            field = item.get_by_label(key, exact=True)
            await expect(field).to_have_value(long)
            assert await measure(
                field, "node => node.scrollWidth <= node.clientWidth && node.scrollHeight <= node.clientHeight"
            )
    async with _at_viewport(page, 320, 640):
        await item.get_by_role("button", name="codex_payg_weekly_budget_usdを解除").press("Enter")
        await item.get_by_role("button", name="claude_payg_weekly_budget_usdを解除").press("Enter")
        await expect(page.get_by_text("claude_payg_weekly_budget_usdを解除しました。")).to_be_in_viewport(ratio=1)
        await expect(item.get_by_role("alert")).to_be_in_viewport(ratio=1)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_saving_again_clears_the_previous_failure(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    again = asyncio.Event()
    sent = 0

    async def save(route: playwright.async_api.Route) -> None:
        nonlocal sent
        if route.request.method != "POST":
            await route.continue_()
            return
        sent += 1
        if sent > 1:
            await again.wait()
            await route.continue_()
        else:
            await route.fulfill(status=400, json={"error": "合成の拒否。"})

    await page.route("**/api/settings", save)
    await page.goto(screen_harness.base_url + "/settings?group=serve")
    row = page.locator('[data-setting="serve_port"]')
    await _open_setting(row)
    await row.locator("input").first.fill("54003")
    submit = row.get_by_role("button", name="保存", exact=True)
    await submit.click()
    await expect(row.get_by_role("alert")).to_have_text("合成の拒否。")
    try:
        await submit.click()
        await expect(row.get_by_text("保存中", exact=True)).to_be_visible()
        await expect(row.get_by_role("alert")).to_have_count(0)
    finally:
        again.set()
    await expect_saved(row)


@routed_responses
@pytest.mark.parametrize("host", ["", "remote"])
@pytest.mark.parametrize("operation", ["cancel-refused", "cancel-saved", "remove", "clear"])
@pytest.mark.asyncio(loop_scope="session")
async def test_removal_does_not_delete_an_external_write(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, host: str, operation: str
) -> None:
    _temporary_host(tmp_path, monkeypatch, host)
    key = "codex_payg_weekly_budget_usd"
    other = "claude_payg_weekly_budget_usd"
    adding = operation.startswith("cancel")
    if not adding:
        config_usage.update_temporary(key, "5", None)
    page = screen_harness.page
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(route: playwright.async_api.Route) -> None:
        if route.request.method != "POST" or started.is_set():
            await route.continue_()
            return
        started.set()
        await release.wait()
        if operation == "cancel-saved":
            response = await route.fetch()
            assert response.status == 200
            config_usage.update_temporary(key, "9", None)
            await route.fulfill(response=response)
        else:
            await route.continue_()

    await page.route("**/api/settings**", hold)
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator(f'[data-temporary-host="{host}"]')
    await _open_setting(item)
    try:
        if adding:
            await add_temporary(item, key)
            await item.get_by_label(key, exact=True).fill("7")
            await item.get_by_role("button", name="一時指定を保存").press("Enter")
        elif operation == "clear":
            await item.get_by_role("button", name="一時指定を全解除").click()
            await page.get_by_role("button", name="全解除する").click()
        else:
            await item.get_by_role("button", name=f"{key}を解除").click()
        await started.wait()
        if adding:
            await item.get_by_role("button", name=f"{key}の取消").click()
        if operation != "cancel-saved":
            config_usage.update_temporary(other if operation == "clear" else key, "9", None)
    finally:
        release.set()
    alert = item.get_by_role("alert").filter(has_text="解除できませんでした")
    await playwright.async_api.expect(alert).to_contain_text("変更されました")
    await playwright.async_api.expect(alert).to_contain_text("もう一度解除する")
    if operation == "cancel-refused":
        await playwright.async_api.expect(item.get_by_role("alert")).to_have_count(1)
        await playwright.async_api.expect(alert).to_contain_text("追加は保存されませんでした")
    assert config_usage.temporary_settings() == ({key: "5", other: "9"} if operation == "clear" else {key: "9"})
    if adding:
        field = item.get_by_label(key, exact=True)
        await playwright.async_api.expect(field).to_have_value("9")
        if operation == "cancel-saved":
            await field.fill("8")
        await item.get_by_label("until", exact=True).fill("2099-01-02T03:04")
        await item.get_by_role("button", name="一時指定を保存").press("Enter")
        await expect_saved(item)
        await playwright.async_api.expect(item.get_by_role("alert")).to_have_count(0)
        assert config_usage.temporary_settings()[key] == ("8" if operation == "cancel-saved" else "9")


@routed_responses
@pytest.mark.parametrize("host", ["", "remote"])
@pytest.mark.parametrize("change", ["both", "deadline", "deadline-only", "after-first"])
@pytest.mark.asyncio(loop_scope="session")
async def test_deadline_conflict_keeps_external_changes_until_explicit_save(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, host: str, change: str
) -> None:
    _temporary_host(tmp_path, monkeypatch, host)
    key, other = "codex_payg_weekly_budget_usd", "claude_payg_weekly_budget_usd"
    if change == "after-first":
        config_usage.update_temporary(other, "3", None)
    config_usage.update_temporary(key, "5", None)
    page = screen_harness.page
    started, release = asyncio.Event(), asyncio.Event()
    statuses: list[int] = []

    async def hold(route: playwright.async_api.Route) -> None:
        if route.request.method != "POST":
            await route.continue_()
            return
        payload = route.request.post_data_json
        assert isinstance(payload, dict)
        if payload["key"] == key:
            started.set()
            await release.wait()
        response = await route.fetch()
        statuses.append(response.status)
        await route.fulfill(response=response)

    await page.route("**/api/settings**", hold)
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator(f'[data-temporary-host="{host}"]')
    await _open_setting(item)
    value, until = item.get_by_label(key, exact=True), item.get_by_label("until", exact=True)
    await playwright.async_api.expect(value).to_have_value("5")
    if change == "after-first":
        await item.get_by_label(other, exact=True).fill("4")
    if change != "deadline-only":
        await value.fill("7")
    await until.fill("2099-01-02T03:04")
    submit = item.get_by_role("button", name="一時指定を保存")
    external = "2098-01-02T03:04:05+00:00"
    try:
        await submit.press("Enter")
        await started.wait()
        if change == "after-first":
            assert statuses == [200]
            assert config_usage.temporary_settings()[other] == "4"
        config_usage.update_temporary(key, "9" if change == "both" else "5", external)
    finally:
        release.set()
    expect = playwright.async_api.expect
    await expect(item.get_by_role("alert").first).to_contain_text("変更されました")
    await expect(item.locator(".settings-item-result")).to_be_hidden()
    assert statuses == ([200, 409] if change == "after-first" else [409])
    await expect(item.get_by_role("alert").first).to_contain_text(f"最新の期限: {external}")
    assert config_usage.read_settings()["until"] == external
    await expect(until).to_have_value("2099-01-02T03:04")
    await submit.press("Enter")
    await expect_saved(item)
    await expect(item.get_by_role("alert")).to_have_count(0)
    assert config_usage.temporary_settings()[key] == ("5" if change == "deadline-only" else "7")
    assert config_usage.read_settings()["until"] == "2099-01-01T18:04:00.000Z"


@routed_responses
@pytest.mark.parametrize("host", ["", "remote"])
@pytest.mark.asyncio(loop_scope="session")
async def test_cancel_follows_only_own_successful_values_and_deadline(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    _temporary_host(tmp_path, monkeypatch, host)
    page = screen_harness.page
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(route: playwright.async_api.Route) -> None:
        if route.request.method == "POST" and not started.is_set():
            started.set()
            await release.wait()
        await route.continue_()

    await page.route("**/api/settings**", hold)
    await page.goto(screen_harness.base_url + "/settings?group=temporary")
    item = page.locator(f'[data-temporary-host="{host}"]')
    await _open_setting(item)
    first, second = "codex_payg_weekly_budget_usd", "claude_payg_weekly_budget_usd"
    for key in (first, second):
        await add_temporary(item, key)
        await item.get_by_label(key, exact=True).fill("5.0")
    await item.get_by_label("until", exact=True).fill("2099-01-02T03:04")
    try:
        await item.get_by_role("button", name="一時指定を保存").click()
        await started.wait()
        await item.get_by_role("button", name=f"{first}の取消").press("Enter")
    finally:
        release.set()
    await playwright.async_api.expect(page.locator("#operation-notice")).to_contain_text(f"{first}を解除しました。")
    await playwright.async_api.expect(item.get_by_role("alert")).to_have_count(0)
    assert config_usage.temporary_settings() == {second: "5"}
    assert config_usage.read_settings()["until"] == "2099-01-01T18:04:00.000Z"
