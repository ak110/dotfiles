import asyncio
import json
import pathlib
import re
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import config_repository_readers, config_screen, config_settings, usage_refresh
from agent_toolkit._atk.serve.browser_settings_test import (
    _observe_settings_reads,
    _open_setting,
    _remotes,
    _screenshot,
    _wait_settings_read,
)
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measure_all, measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _open_filters,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]

_WIDTH_AND_LEFT = "node => { const box = node.getBoundingClientRect(); return [box.width, box.left]; }"


@pytest.fixture(autouse=True)
def isolate_observation_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: usage_refresh.RefreshResult([]))


@pytest.mark.cpu_limit(
    1.5, reason="設定画面とワークアイテム画面の両方で、リポジトリの並びと削除の操作を実ブラウザーで確かめる。"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_repositories_are_ordered_by_url_headed_by_short_name_and_removal_is_set_apart(
    screen_harness: _ScreenHarness,
) -> None:
    registered = (
        ("github.com/m-owner/repo", "b-name"),
        ("github.com/z-owner/repo", "a-name"),
        ("github.com/a-owner/repo", ""),
    )
    by_url = sorted(repo for repo, _name in registered)
    for repo, short_name in registered:
        config_screen.update_settings(
            {"action": "repo", "operation": "add", "repo": repo, "edit": "awi"}
            | ({"short_name": short_name} if short_name else {})
        )
        wi_entry_files.entry_path(screen_harness.root.parent, f"{short_name or 'plain'}.md").write_text(
            f"---\ntype: awi\nstate: inbox\ntarget_repo: {repo}\n---\n\n# Repository\n", encoding="utf-8"
        )
    page = screen_harness.page
    expect = playwright.async_api.expect
    for width in (1280, 390):
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/settings")
            categories = page.get_by_role("navigation", name="設定の分類")
            picker = categories.get_by_label("分類", exact=True)
            await expect(categories).to_be_visible()
            if await picker.is_visible():
                await picker.select_option("repos")
            else:
                await categories.get_by_role("button", name="リポジトリ", exact=True).click()
            rows = page.locator("#settings-content details[data-repository]")
            await expect(rows).to_have_count(3)
            assert await rows.evaluate_all("rows => rows.map(row => row.dataset.repository)") == by_url
            await expect(rows.locator(":scope > summary .settings-row-label")).to_have_text(["repo", "b-name", "a-name"])
            await expect(rows.locator(":scope > summary")).to_have_text(["repo", "b-name", "a-name"])
            named = page.locator('[data-repository="github.com/m-owner/repo"]')
            await expect(named.locator(".settings-repository-url")).to_be_hidden()
            search = page.locator("#settings-search")
            for needle in ("m-owner", "b-name"):
                await search.fill(needle)
                await expect(rows.filter(visible=True)).to_have_count(1)
                await expect(named).to_be_visible()
            await search.fill("")

            await _open_setting(named)
            await expect(named.locator(".settings-repository-url")).to_have_text("github.com/m-owner/repo")
            await expect(named.locator(".settings-repository-url")).to_be_visible()
            await expect(named.get_by_label("short_name", exact=True)).to_have_value("b-name")
            remove = named.get_by_role("button", name="登録を削除", exact=True)
            save = named.get_by_role("button", name="保存", exact=True)
            boxes = await measure(
                named.locator(".settings-item-form > .form-actions"),
                """footer => {
                  const box = node => node.getBoundingClientRect();
                  const remove = [...footer.querySelectorAll("button")].find(node => node.textContent === "登録を削除");
                  const save = footer.querySelector('button[type="submit"]');
                  return {footer: box(footer).left, remove: box(remove).left, removeRight: box(remove).right,
                    removeBottom: box(remove).bottom, save: box(save).left, saveTop: box(save).top};
                }""",
            )
            assert abs(boxes["remove"] - boxes["footer"]) <= 1, boxes
            assert boxes["save"] - boxes["removeRight"] >= width / 6 or boxes["removeBottom"] <= boxes["saveTop"], boxes
            await expect(remove).to_have_class(re.compile(r"\bbutton-danger\b"))
            await expect(save).to_have_class(re.compile(r"\bbutton-primary\b"))
            await remove.scroll_into_view_if_needed()
            await _screenshot(page, f"settings-repositories-{width}")
            await remove.click()
            confirmation = page.get_by_role("dialog", name="登録の削除の確認")
            await expect(confirmation).to_contain_text("github.com/m-owner/repoの登録を削除しますか？")
            await expect(confirmation.get_by_role("button", name="キャンセル")).to_be_focused()
            await _screenshot(page, f"settings-repositories-confirm-{width}")
            await page.keyboard.press("Escape")
            await expect(confirmation).to_be_hidden()
            await expect(remove).to_be_focused()
            await expect(rows).to_have_count(3)

            await page.goto(screen_harness.base_url + "/")
            await _open_filters(page)
            options = page.locator("#target-filter option:not([value=''])")
            for repo in by_url:
                await expect(page.locator(f'#target-filter option[value="{repo}"]')).to_have_count(1)
            values = await options.evaluate_all("options => options.map(option => option.value)")
            assert values == sorted(values) and [value for value in values if value in by_url] == by_url, values
            await page.locator("#create-button").click()
            created = page.locator("#create-dialog #create-target option:not([value=''])")
            await expect(created).to_have_count(3)
            assert await created.evaluate_all("options => options.map(option => option.value)") == by_url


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


@routed_responses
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
    item = await _open_repository(page, screen_harness.base_url, repo)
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
        for element in (outcome, save):
            box = await measure(element, "node => ({...node.getBoundingClientRect().toJSON(), viewport: innerHeight})")
            assert box["top"] >= -1 and box["bottom"] <= box["viewport"] + 1, box
        await _screenshot(page, f"{suffix}-pending")
    finally:
        response_allowed.set()
    await expect(result).to_contain_text("登録の変更を保留しました")
    await page.unroute("**/api/settings", wait_before_saving)
    await expect(result).to_contain_text("旧バージョンを使う作業が残っています")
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


@pytest.mark.asyncio(loop_scope="session")
async def test_adding_a_missing_path_keeps_the_input_and_shows_what_to_enter(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path
) -> None:
    missing = str(tmp_path / "missing")
    page = screen_harness.page
    expect = playwright.async_api.expect
    async with _at_viewport(page, 320, 640):
        await page.goto(screen_harness.base_url + "/settings")
        await page.get_by_label("分類", exact=True).select_option("repos")
        adding = page.locator("[data-repository-add]")
        await adding.get_by_text("リポジトリを追加", exact=True).click()
        repo = adding.get_by_label("repo", exact=True)
        await repo.fill(missing)
        await repo.press("Enter")
        alert = adding.get_by_role("alert")
        await expect(alert).to_contain_text("追加できませんでした: ")
        await expect(alert).to_contain_text("repoに指定したパスが存在しない")
        for element in (alert, repo):
            await expect(element).to_be_in_viewport(ratio=1)
        await expect(repo).to_have_value(missing)
        await expect(repo).to_be_focused()
        await repo.fill("github.com/example/added")
        await repo.press("Enter")
        await expect(page.locator('[data-repository="github.com/example/added"]')).to_have_count(1)
        heading = adding.locator("summary")
        await expect(heading).to_be_focused()
        await heading.press("Enter")
        await expect(repo).to_be_visible()
        await expect(repo).to_have_value("")
        await expect(adding.locator(".settings-item-result")).to_have_text("")
    assert list(config_settings.repository_settings(check_paths=False)) == ["github.com/example/added"]


@pytest.mark.asyncio(loop_scope="session")
async def test_failed_repository_change_is_shown_beside_the_field_being_edited(screen_harness: _ScreenHarness) -> None:
    repo = "github.com/example/project"
    config_screen.update_settings({"action": "repo", "operation": "add", "repo": repo, "edit": "awi"})
    page = screen_harness.page
    expect = playwright.async_api.expect
    for width, height in ((1280, 800), (320, 640)):
        async with _at_viewport(page, width, height):
            item = await _open_repository(page, screen_harness.base_url, repo)
            alert = item.get_by_role("alert")
            save = item.get_by_role("button", name="保存", exact=True)
            for name, value, reason in (
                ("default_branch", "missing", "default_branch"),
                ("browser-test path", "/nope", "/nope"),
            ):
                field = item.get_by_label(name, exact=True)
                before = await measure(field, _WIDTH_AND_LEFT)
                await field.fill(value)
                await field.press("Enter")
                await expect(alert).to_contain_text(reason)
                for element in (alert, field):
                    await expect(element).to_be_in_viewport(ratio=1)
                await expect(field).to_be_focused()
                assert await measure(field, _WIDTH_AND_LEFT) == before
                assert abs((await measure(alert, _WIDTH_AND_LEFT))[1] - before[1]) <= 1
                await field.fill("")
                await item.get_by_label("short_name", exact=True).fill(f"{width} {name}")
                await save.click()
                await expect(item.locator(".settings-item-result")).to_have_text("保存しました。")
                await expect(alert).to_have_count(0)


async def _open_repository(page: playwright.async_api.Page, base_url: str, repo: str) -> playwright.async_api.Locator:
    await page.goto(base_url + "/settings")
    categories = page.get_by_role("navigation", name="設定の分類")
    picker = categories.get_by_label("分類", exact=True)
    await playwright.async_api.expect(categories).to_be_visible()
    if await picker.is_visible():
        await picker.select_option("repos")
    else:
        await categories.get_by_role("button", name="リポジトリ", exact=True).click()
    item = page.locator(f'[data-repository="{repo}"]')
    await _open_setting(item)
    return item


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
    await screen_harness.prepare_values()
    await page.goto(screen_harness.base_url + "/settings")
    expect = playwright.async_api.expect
    await page.get_by_role("navigation", name="設定の分類").get_by_text("リポジトリ", exact=True).click()
    item = page.locator(f'[data-repository="{repo}"]')
    await _open_setting(item)
    shared = item.get_by_role("group", name="共有設定", exact=True)
    await expect(shared.locator(".settings-repository-scope")).to_have_text("保存先: この端末だけ")
    await expect(shared).not_to_contain_text("private-notes")
    for name in ("edit", "platforms", "branches", "default_branch", "merge_from", "short_name"):
        await expect(shared.get_by_label(name, exact=True)).to_have_count(1)
    await expect(shared.get_by_label("path", exact=True)).to_have_count(0)
    hosts = item.get_by_role("group", name="端末ごと", exact=True)
    await expect(hosts.locator("[role=group][data-host]")).to_have_count(2)
    await expect(hosts.locator("select, input, textarea")).to_have_count(4)
    await expect(hosts.get_by_label("edit", exact=True)).to_have_count(0)
    await expect(hosts.get_by_label("browser-test path")).to_have_value("")
    await expect(hosts.get_by_label("alpha path")).to_have_value("/srv/alpha-clone")
    await expect(item.get_by_label("edit", exact=True)).to_have_count(1)
    await shared.get_by_label("edit", exact=True).select_option("awi")
    await hosts.get_by_label("alpha path").fill("/srv/alpha-new")
    await hosts.get_by_label("alpha process_loop").select_option("true")
    await _screenshot(page, "settings-repository")
    for host in await hosts.locator("[role=group][data-host]").all():
        assert await measure(
            host,
            """e => {
            const boxes = [...e.querySelectorAll(":scope > span,input,select")].map(x=>x.getBoundingClientRect());
            return Math.max(...boxes.map(b=>b.top)) < Math.min(...boxes.map(b=>b.bottom));
        }""",
        )
    await item.get_by_role("button", name="保存", exact=True).click()
    await expect(item.locator(".settings-item-result")).to_have_text("保存しました。")
    await expect(item.get_by_role("alert")).to_have_count(0)
    assert json.loads(config_settings.load_config()["repositories"])[repo]["edit"] == "awi"
    await page.set_viewport_size({"width": 375, "height": 900})
    alpha = hosts.locator('[data-host="alpha"]')
    await expect(alpha.locator(".settings-field > label")).to_have_text(["path", "process_loop"])
    lefts = await measure_all(
        alpha.locator(".settings-field > :is(label, input, select)"),
        "nodes => nodes.map(node => node.getBoundingClientRect().left)",
    )
    assert len(lefts) == 4 and max(lefts) - min(lefts) <= 1
    assert await measure(hosts, "node => node.getBoundingClientRect().right <= document.documentElement.clientWidth")
    assert await page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    await hosts.scroll_into_view_if_needed()
    await _screenshot(page, "settings-repository-375")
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
    await screen_harness.prepare_values()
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


@pytest.mark.asyncio(loop_scope="session")
async def test_long_repository_url_is_shown_only_when_opened(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "github.com/example/" + "very-long-repository-name-" * 12
    _remotes(tmp_path, monkeypatch, ())
    config_screen.update_settings({"action": "repo", "operation": "add", "repo": repo, "edit": "awi"})
    page = screen_harness.page
    await screen_harness.prepare_values()
    for width in [1280, 390]:
        async with _at_viewport(page, width, 900):
            await page.goto(screen_harness.base_url + "/settings")
            categories = page.get_by_role("navigation", name="設定の分類")
            picker = categories.get_by_label("分類", exact=True)
            await playwright.async_api.expect(categories).to_be_visible()
            if await picker.is_visible():
                await picker.select_option("repos")
            else:
                await categories.get_by_role("button", name="リポジトリ", exact=True).click()
            summary = page.locator(f'[data-repository="{repo}"] > summary')
            short = repo.split("/")[-1]
            await playwright.async_api.expect(summary).to_have_text(short)
            await summary.click()
            url = page.locator(f'[data-repository="{repo}"] .settings-repository-url')
            await playwright.async_api.expect(url).to_have_text(repo)
            assert await measure(url, "url => url.scrollWidth <= url.clientWidth")
            await _screenshot(page, f"settings-long-repository-{width}")


@pytest.mark.parametrize("width", (1280, 390))
@pytest.mark.asyncio(loop_scope="session")
async def test_repository_display_order(screen_harness: _ScreenHarness, width: int) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.set_viewport_size({"width": width, "height": 844})
    repos = [f"github.com/example/{name}" for name in ("b", "c", "d")]

    for repo in repos:
        config_screen.update_settings({"action": "repo", "operation": "add", "repo": repo, "edit": "awi"})
        wi_entry_files.entry_path(screen_harness.root.parent, f"{repo[-1]}.md").write_text(
            f"---\ntype: awi\nstate: inbox\ntarget_repo: {repo}\n---\n\n# Repository\n", encoding="utf-8"
        )
    await screen_harness.prepare_values()
    await _observe_settings_reads(page)
    await page.goto(screen_harness.base_url + "/settings")
    rows = page.locator("#settings-content details[data-repository]")
    await expect(rows).to_have_count(3)
    picker = page.locator("#settings-group-picker")
    if await picker.is_visible():
        await picker.select_option("repos")
    else:
        await page.locator('[data-group="repos"]').click()
    last = page.locator(f'[data-repository="{repos[-1]}"]')
    await _open_setting(last)
    await expect(last).not_to_contain_text("このブラウザーに保存")
    await expect(last.get_by_role("button", name="dを下へ", exact=True)).to_be_disabled()
    move = last.get_by_role("button", name="dを上へ", exact=True)
    await move.focus()
    await _screenshot(page, f"move-before-{width}")
    for _ in range(2):
        await page.keyboard.press("Enter")
    await expect(move).to_be_disabled()
    await _screenshot(page, f"move-after-{width}")
    expected = [repos[2], repos[0], repos[1]]
    for reload_page in (False, True):
        if reload_page:
            await page.reload()
        await expect(rows.first).to_have_attribute("data-repository", expected[0])
        assert await rows.evaluate_all("rows => rows.map(row => row.dataset.repository)") == expected
        for selector in ("#create-target", "#target-filter"):
            await page.locator(f'{selector} option:nth-child(2)[value="{expected[0]}"]').wait_for(state="attached")
            assert await page.locator(selector).evaluate("s => [...s.options].slice(1,4).map(o => o.value)") == expected
    await _wait_settings_read(page)
    await page.locator("#create-target").evaluate("(s, value) => s.value = value", repos[0])
    config_screen.update_settings({"action": "repo", "operation": "remove", "repo": repos[1]})
    config_screen.update_settings({"action": "repo", "operation": "add", "repo": "github.com/example/a", "edit": "awi"})
    await page.evaluate("""() => document.dispatchEvent(new CustomEvent("atk-observation", {detail: {kind: "resync"}}))""")
    await expect(rows.last).to_have_attribute("data-repository", "github.com/example/a")
    await page.locator('#create-target option[value="github.com/example/a"]').wait_for(state="attached")
    await expect(page.locator("#create-target option").last).to_have_attribute("value", "github.com/example/a")
    await expect(page.locator("#create-target")).to_have_value(repos[0])


@pytest.mark.parametrize("width", (1280, 390, 320))
@pytest.mark.asyncio(loop_scope="session")
async def test_change_publisher(
    screen_harness: _ScreenHarness, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    from agent_toolkit._atk import publisher  # noqa: PLC0415

    repo = "github.com/example/long-name"
    _seed_shared_repository(tmp_path, monkeypatch, repo)
    here = publisher.Publisher("browser-test", "dev", "Linux")
    peer = publisher.Publisher("peer-a", "dev", "Windows")
    requested = []

    def destination(value: str) -> publisher.Publisher:
        requested.append(value)
        return {"here": here, "dev@peer-a": peer}[value]

    monkeypatch.setattr(publisher, "here", lambda: here)
    monkeypatch.setattr(publisher, "_destination", destination)
    old = publisher.Publisher("retired", "dev", "Linux")
    settings = config_settings.shared_settings_path()
    assert settings is not None
    publisher._save(settings, repo, old, initial=False)
    remotes = _remotes(tmp_path, monkeypatch, ("peer-a",))
    remotes.local["publisher_here"] = str(peer)
    page = screen_harness.page
    await page.set_viewport_size({"width": width, "height": 900})
    await screen_harness.prepare_values()
    item = await _open_repository(page, screen_harness.base_url, repo)
    expect = playwright.async_api.expect
    places = item.get_by_label("publisher", exact=True)
    save = item.get_by_role("button", name="保存", exact=True)
    short_name = item.get_by_label("short_name", exact=True)
    await expect(places).to_have_value(str(old))
    await expect(places.locator("option")).to_have_text([str(old), str(here), str(peer)])
    await expect(save).to_have_attribute("aria-disabled", "true")
    confirmation = page.get_by_role("dialog", name="公開担当の変更の確認")
    for target in (peer, here):
        await short_name.fill(f"略称-{target.host}")
        await places.focus()
        await page.keyboard.type(str(target))
        await expect(places).to_have_value(str(target))
        await _screenshot(page, f"publisher-selected-{target.host}-{width}")
        await save.focus()
        await page.keyboard.press("Enter")
        await expect(confirmation).to_contain_text(str(target))
        await page.keyboard.press("Escape")
        await expect(confirmation).to_be_hidden()
        assert publisher.get_publisher(repo) != target
        assert config_settings.repository_settings(check_paths=False)[repo].get("short_name") != f"略称-{target.host}"
        await expect(places).to_have_value(str(target))
        await save.click()
        await confirmation.get_by_role("button", name="保存").click()
        await expect(item).to_contain_text("保存しました。")
        await expect(save).to_have_attribute("aria-disabled", "true")
        await expect(places).to_have_value(str(target))
        assert publisher.get_publisher(repo) == target
        assert config_settings.repository_settings(check_paths=False)[repo]["short_name"] == f"略称-{target.host}"
        assert await measure(places, "node => node.getBoundingClientRect().right <= window.innerWidth")
    assert requested == ["dev@peer-a", "here"]
    await expect(places.locator("option")).to_have_text([str(here), str(peer)])
    await _screenshot(page, f"publisher-{width}")

    monkeypatch.setattr(publisher, "_destination", _refused_destination)
    await short_name.fill("残る略称")
    await places.select_option(str(peer))
    await save.click()
    await confirmation.get_by_role("button", name="保存").click()
    await expect(item.get_by_role("alert")).to_contain_text("publisherを保存できません。")
    await expect(short_name).to_have_value("残る略称")
    await expect(places).to_have_value(str(peer))
    await expect(save).to_have_attribute("aria-disabled", "false")
    assert config_settings.repository_settings(check_paths=False)[repo]["short_name"] == "残る略称"
    assert publisher.get_publisher(repo) == here


@pytest.mark.cpu_limit(2.0, reason="確認のダイアログに重なる位置まで送って、2つの幅で続けて押す")
@pytest.mark.parametrize("phone", (False, True))
@pytest.mark.asyncio(loop_scope="session")
async def test_pressing_save_twice_does_not_confirm_the_publisher_change(
    screen_harness: _ScreenHarness,
    browser: playwright.async_api.Browser,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    phone: bool,
) -> None:
    from agent_toolkit._atk import publisher  # noqa: PLC0415

    repo = "github.com/example/a-first"
    _seed_shared_repository(tmp_path, monkeypatch, repo)
    for index in range(8):
        config_screen.update_settings(
            {"action": "repo", "operation": "add", "repo": f"github.com/example/other-{index}", "edit": "awi"}
        )
    old, here = publisher.Publisher("retired", "dev", "Linux"), publisher.Publisher("browser-test", "dev", "Linux")
    monkeypatch.setattr(publisher, "here", lambda: here)
    monkeypatch.setattr(publisher, "_destination", lambda _value: here)
    settings = config_settings.shared_settings_path()
    assert settings is not None
    publisher._save(settings, repo, old, initial=False)
    await screen_harness.prepare_values()
    context = await browser.new_context(has_touch=phone, is_mobile=phone)
    expect = playwright.async_api.expect
    try:
        for width in (390, 320):
            page = await context.new_page()
            await page.set_viewport_size({"width": width, "height": 800})
            item = await _open_repository(page, screen_harness.base_url, repo)
            save = item.get_by_role("button", name="保存", exact=True)
            await item.get_by_label("publisher", exact=True).select_option(str(here))
            dialog = page.get_by_role("dialog", name="公開担当の変更の確認")
            confirm = dialog.get_by_role("button", name="保存", exact=True)
            await save.click()
            end = await measured_box(confirm)
            await page.keyboard.press("Escape")
            await expect(dialog).to_be_hidden()
            start = await measured_box(save)
            assert start and end
            await save.evaluate(
                """(node, distance) => {
                  for (let area = node.parentElement; area; area = area.parentElement) area.scrollTop += distance;
                }""",
                start["y"] - end["y"],
            )
            start = await measured_box(save)
            assert start
            left, right = max(start["x"], end["x"]), min(start["x"] + start["width"], end["x"] + end["width"])
            assert left < right and abs(start["y"] - end["y"]) < 20, "2つの「保存」が重ならない"
            spot = (left + right) / 2, end["y"] + end["height"] / 2
            if phone:
                await page.touchscreen.tap(*spot)
                await page.touchscreen.tap(*spot)
            else:
                await page.mouse.dblclick(*spot)
            await page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
            await expect(dialog).to_be_visible()
            assert publisher.get_publisher(repo) == old
            if width == 320:
                await page.wait_for_function(
                    "start => performance.now() - start > 600", arg=await page.evaluate("performance.now()")
                )
                await (confirm.tap() if phone else confirm.click())
                await expect(item).to_contain_text("保存しました。")
                assert publisher.get_publisher(repo) == here
            await page.close()
    finally:
        await context.close()


def _refused_destination(_value: str) -> typing.NoReturn:
    raise ValueError("接続できません")
