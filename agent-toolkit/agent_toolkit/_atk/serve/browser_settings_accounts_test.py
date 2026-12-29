import asyncio
import json
import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen, config_settings
from agent_toolkit._atk.serve.browser_settings_repositories_test import _seed_shared_repository
from agent_toolkit._atk.serve.browser_settings_test import (  # noqa: F401
    _FakeRemotes,
    _open_setting,
    _screenshot,
    isolate_observation_refresh,
)
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measure_all, measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    expect_saved,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]

_KEY = "claude_payg_weekly_budget_usd"
_ROW = "claude-payg:team"


class _SharedRemotes(_FakeRemotes):
    def snapshot(self, host: str, **_kwargs: object):
        data, warning = super().snapshot(host)
        data["shared_identity"] = "elsewhere" if host == "outside" else "notes"
        item = data["settings"][_KEY]
        item.pop("account_row", None)
        if host in ("peer-a", "outside"):
            saved = config_settings.account_row(_ROW).get(_KEY) if host == "peer-a" else None
            item["account_row"] = {"key": _ROW, "saved": saved is not None}
            if saved is not None:
                item.update(saved=saved, effective=saved, source="アカウントの設定")
        return data, warning


async def _open_usage(page: playwright.async_api.Page, base_url: str, width: int) -> playwright.async_api.Locator:
    await page.set_viewport_size({"width": width, "height": 900})
    await page.goto(base_url + "/settings?group=usage")
    item = page.locator(f'[data-setting="{_KEY}"]')
    await playwright.async_api.expect(item).to_be_visible()
    return item


@pytest.mark.parametrize("width", (1280, 390, 320))
@pytest.mark.cpu_limit(
    1.5, reason="5ホストの値を持つ欄を1回保存し、まとめた端末とまとめない端末の両方を実ブラウザーで確かめる。"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_hosts_of_one_account_share_one_budget_field(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    names = ["peer-a", "peer-b", "old", "outside"]
    config_settings.save_config({"remote_hosts": json.dumps(names), "claude_payg_account": "team", _KEY: "unlimited"})
    monkeypatch.setattr(config_screen, "_shared_settings_identity", lambda _path: "notes")
    _seed_shared_repository(tmp_path, monkeypatch, "github.com/example/project")
    remotes = _SharedRemotes(
        config_screen.settings_snapshot(tmp_path),
        {"peer-a": {_KEY: "1600"}, "peer-b": {_KEY: "30"}, "old": {_KEY: "20"}, "outside": {_KEY: "40"}},
    )
    remotes.install(monkeypatch)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await screen_harness.prepare_values()
    item = await _open_usage(page, screen_harness.base_url, width)
    summary = item.locator(".settings-current-values")
    await expect(summary).to_contain_text("browser-test・peer-a: 1600")
    await _open_setting(item)
    shared = item.get_by_label("browser-test・peer-a", exact=True)
    await expect(shared).to_have_value("1600")
    rows = item.locator("[data-host]")
    assert await rows.evaluate_all("rows => rows.map(row => row.dataset.host)") == ["", "peer-b", "old", "outside"]
    await _screenshot(page, f"budget-before-{width}")
    await shared.fill("50")
    await item.get_by_role("button", name="保存", exact=True).click()
    await expect_saved(item)
    await expect(shared).to_have_value("50")
    await expect(item).not_to_contain_text("由来:")
    assert config_settings.account_row(_ROW) == {_KEY: "50"}
    assert config_settings.load_config()[_KEY] == "unlimited"
    for host, value in (("peer-b", "30"), ("old", "20"), ("outside", "40")):
        await expect(item.get_by_label(host, exact=True)).to_have_value(value)
    assert remotes.updates == []
    await _screenshot(page, f"budget-after-{width}")
    await item.locator(":scope > summary").click()
    await expect(summary).to_contain_text("browser-test・peer-a: 50")
    await page.reload()
    await expect(summary).to_contain_text("browser-test・peer-a: 50")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_shared_budget_is_saved_through_a_reachable_host(screen_harness: _ScreenHarness, tmp_path: pathlib.Path) -> None:
    local = config_screen.settings_snapshot(tmp_path)
    peer = json.loads(json.dumps(local))
    peer.update(shared_identity="notes", settings_state="ready")
    peer["settings"][_KEY].update(saved="30", effective="30", account_row={"key": _ROW, "saved": True})
    down = False
    saved_hosts: list[str] = []

    async def settings(route: playwright.async_api.Route) -> None:
        host = "".join(name for name in ("peer-a", "peer-b") if f"host={name}" in route.request.url)
        if down and host == "peer-a":
            await route.fulfill(status=400, json={"error": "合成の失敗"})
        elif route.request.method == "POST":
            saved_hosts.append(host)
            await route.fulfill(json={"saved": True})
        else:
            await route.fulfill(json={**(peer if host else local), "hosts": ["peer-a", "peer-b"]})

    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.route("**/api/settings**", settings)
    item = await _open_usage(page, screen_harness.base_url, 1280)
    await _open_setting(item)
    await expect(item.get_by_label("peer-a・peer-b", exact=True)).to_have_value("30")
    down = True
    await page.evaluate(
        """document.dispatchEvent(new CustomEvent("atk-observation", {detail: {kind: "settings", host: "peer-a"}}))"""
    )
    await item.get_by_label("peer-b", exact=True).fill("50")
    await item.get_by_role("button", name="保存", exact=True).click()
    await expect_saved(item)
    assert saved_hosts == ["peer-b"]


class _OneAccountRemotes(_FakeRemotes):
    def snapshot(self, host: str, **_kwargs: object):
        data, warning = super().snapshot(host)
        data["shared_identity"] = "notes"
        data["settings"][_KEY]["account_row"] = {"key": _ROW, "saved": False}
        return data, warning


@pytest.mark.asyncio(loop_scope="session")
async def test_shared_budget_field_shows_every_host_name(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ["developer@workstation-euryale", "administrator@very-long-windows-workstation-stheno"]
    config_settings.save_config({"remote_hosts": json.dumps(names), "claude_payg_account": "team", _KEY: "5"})
    monkeypatch.setattr(config_screen, "_shared_settings_identity", lambda _path: "notes")
    _seed_shared_repository(tmp_path, monkeypatch, "github.com/example/project")
    _OneAccountRemotes(config_screen.settings_snapshot(tmp_path), {name: {_KEY: "30"} for name in names}).install(monkeypatch)
    page = screen_harness.page
    await screen_harness.prepare_values()
    for width in (1280, 390, 320):
        async with _at_viewport(page, width, 900):
            item = await _open_usage(page, screen_harness.base_url, width)
            await _open_setting(item)
            field = item.get_by_label("・".join(["browser-test", *names]), exact=True)
            await playwright.async_api.expect(field).to_have_value("5")
            clipped = await measure(
                field, "input => { const [label] = input.labels; return label.scrollWidth - label.clientWidth; }"
            )
            assert clipped <= 1
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await _screenshot(page, f"budget-names-{width}")


async def _open_before_peer_a_arrives(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[playwright.async_api.Locator, asyncio.Event]:
    config_settings.save_config({"remote_hosts": json.dumps(["peer-a", "peer-b"]), _KEY: "5"})
    monkeypatch.setattr(config_screen, "_shared_settings_identity", lambda _path: "notes")
    _seed_shared_repository(tmp_path, monkeypatch, "github.com/example/project")
    remotes = _OneAccountRemotes(config_screen.settings_snapshot(tmp_path), {"peer-a": {_KEY: "1600"}, "peer-b": {_KEY: "30"}})
    remotes.install(monkeypatch)
    page = screen_harness.page
    arrived = asyncio.Event()

    async def hold(route: playwright.async_api.Route) -> None:
        await arrived.wait()
        await route.continue_()

    await page.route(lambda url: "/api/settings" in url and "peer-a" in url, hold)
    await screen_harness.prepare_values()
    item = await _open_usage(page, screen_harness.base_url, 1280)
    await _open_setting(item)
    return item, arrived


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_draft_moves_into_the_shared_field_when_a_host_arrives_later(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expect = playwright.async_api.expect
    item, arrived = await _open_before_peer_a_arrives(screen_harness, tmp_path, monkeypatch)
    single = item.get_by_label("peer-b", exact=True)
    await expect(single).to_have_value("30")
    await single.fill("90")

    arrived.set()

    shared = item.get_by_label("peer-a・peer-b", exact=True)
    await expect(shared).to_have_value("90")
    await expect(shared).to_be_focused()
    await expect(item.get_by_role("button", name="保存", exact=True)).to_be_enabled()


@routed_responses
@pytest.mark.parametrize("chosen", ["typed", "offered"])
@pytest.mark.asyncio(loop_scope="session")
async def test_typed_value_does_not_replace_the_draft_kept_in_the_shared_field(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, chosen: str
) -> None:
    expect = playwright.async_api.expect
    item, arrived = await _open_before_peer_a_arrives(screen_harness, tmp_path, monkeypatch)
    await item.get_by_label("peer-b", exact=True).fill("90")
    page = screen_harness.page
    await page.evaluate(
        """() => {
          const [source] = Object.keys(localStorage).filter(key => key.includes(':draft:'));
          const draft = JSON.parse(localStorage.getItem(source));
          localStorage.setItem(source.replace('peer-b', 'peer-a'), JSON.stringify({...draft, values: {0: '70'}}));
        }"""
    )

    arrived.set()

    shared = item.get_by_label("peer-a・peer-b", exact=True)
    await expect(shared).to_have_value("90")
    offer = item.get_by_role("button", name="前回の書きかけを戻す")
    await expect(offer).to_be_visible()
    kept = (
        "Object.keys(localStorage).filter(key => key.includes(':draft:')).map(key => JSON.parse(localStorage[key]).values[0])"
    )
    assert sorted(await page.evaluate(kept)) == ["70", "90"]
    if chosen == "offered":
        await offer.click()
        await expect(shared).to_have_value("70")
    else:
        await shared.press("End")
        await shared.press_sequentially("5")
        await expect(offer).to_be_hidden()
        assert await page.evaluate(kept) == ["905"]


@routed_responses
@pytest.mark.parametrize("occupied", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_offered_draft_moves_without_replacing_the_one_kept_there(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, occupied: bool
) -> None:
    expect = playwright.async_api.expect
    item, arrived = await _open_before_peer_a_arrives(screen_harness, tmp_path, monkeypatch)
    await item.get_by_label("peer-b", exact=True).fill("90")
    await item.locator(":scope > summary").click()
    await item.locator(":scope > summary").click()
    offer = item.get_by_role("button", name="前回の書きかけを戻す")
    await expect(offer).to_be_visible()
    page = screen_harness.page
    # 別のタブが、同じ書きかけと移動先の書きかけを書いた後を作る。 pyfltr: allow-comment(判断の理由)
    [source] = await page.evaluate("Object.keys(localStorage).filter(key => key.includes(':draft:'))")
    destination = source.replace("peer-b", "peer-a")
    assert destination != source
    await page.evaluate(
        """([source, destination, occupied]) => {
          const draft = JSON.parse(localStorage.getItem(source));
          const keep = (key, value) => localStorage.setItem(key, JSON.stringify({...draft, values: {0: value}}));
          keep(source, "95");
          if (occupied) keep(destination, "70");
        }""",
        [source, destination, occupied],
    )

    arrived.set()

    shared = item.get_by_label("peer-a・peer-b", exact=True)
    await expect(shared).to_be_visible()
    await offer.click()
    await expect(shared).to_have_value("70" if occupied else "95")
    kept = await page.evaluate(
        "Object.fromEntries(Object.entries(localStorage).filter(([key]) => key.includes(':draft:'))"
        ".map(([key, value]) => [key, JSON.parse(value).values[0]]))"
    )
    assert kept == ({source: "95", destination: "70"} if occupied else {destination: "95"})


@pytest.mark.asyncio(loop_scope="session")
async def test_closed_rows_align_their_values_in_every_category(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()
    for width in (1280, 390, 320):
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/settings")
            expect = playwright.async_api.expect
            await expect(page.locator("#settings-glatasks-oauth .settings-current-values")).to_have_text("未設定")
            checked = 0
            for group in ("connections", "models", "integrations", "automation", "secrets", "serve", "other", "temporary"):
                if width < 600:
                    await page.locator("#settings-group-picker").select_option(group)
                else:
                    await page.locator(f'[data-group="{group}"]').click()
                edges = await measure_all(
                    page.locator("#settings-content .settings-row:visible > summary > .settings-current-values"),
                    """values => values.filter(value => value.textContent).map(value => {
                        const summary = value.parentElement.getBoundingClientRect();
                        const marker = value.parentElement.querySelector(".settings-draft-state").getBoundingClientRect();
                        return innerWidth > 600
                            ? [Math.round(marker.width), Math.round(summary.right - value.getBoundingClientRect().right)]
                            : [Math.round(marker.width), Math.round(summary.right - marker.right),
                               Math.round(value.getBoundingClientRect().left - summary.left)];
                    })""",
                )
                checked += len(edges)
                assert len({tuple(edge) for edge in edges}) == 1, (group, edges)
                if width > 600 and group == "connections":
                    row = page.locator('[data-setting="claude_payg_account"]')
                    await row.locator("summary").first.click()
                    field = await measured_box(row.locator(".settings-host-value > input").first)
                    summary = await measured_box(row.locator("summary").first)
                    assert field is not None and summary is not None
                    assert summary["x"] + summary["width"] - field["x"] - field["width"] == pytest.approx(edges[0][1], abs=1)
            assert checked > 20
