import re

import playwright.async_api
import pytest

from agent_toolkit._atk import config_screen, usage_refresh
from agent_toolkit._atk.serve.browser_settings_test import _open_setting, _screenshot
from agent_toolkit._testing import wi_entry_files
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _open_filters,
)

pytestmark = [pytest.mark.browser]


@pytest.fixture(autouse=True)
def isolate_observation_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_refresh, "refresh", lambda **_kwargs: [])


@pytest.mark.parametrize("width", (1280, 390))
@pytest.mark.cpu_limit(
    1.5, reason="設定画面とワークアイテム画面の両方で、リポジトリの並びと削除の操作を実ブラウザーで確かめる。"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_repositories_are_ordered_by_url_headed_by_short_name_and_removal_is_set_apart(
    screen_harness: _ScreenHarness, width: int
) -> None:
    # pyfltr: allow-comment 登録順（m→z→a）、見出しの短縮名の順（z→m→a）、URLの順（a→m→z）が全て異なる入力にする。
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
    await page.set_viewport_size({"width": width, "height": 900})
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
    # pyfltr: allow-comment 閉じた行は略称だけを出す。短縮名が無ければWI画面と同じくURLの末尾を略称にする。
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
    # pyfltr: allow-comment 削除は保存と反対側の左端に、危険な操作の色で置く。
    boxes = await named.locator(".settings-item-form > .form-actions").evaluate(
        """footer => {
          const box = node => node.getBoundingClientRect();
          const remove = [...footer.querySelectorAll("button")].find(node => node.textContent === "登録を削除");
          const save = footer.querySelector('button[type="submit"]');
          return {footer: box(footer).left, remove: box(remove).left, removeRight: box(remove).right,
            removeBottom: box(remove).bottom, save: box(save).left, saveTop: box(save).top};
        }"""
    )
    assert abs(boxes["remove"] - boxes["footer"]) <= 1, boxes
    # pyfltr: allow-comment 狭い幅は保存の結果の欄を保存ボタンの横に確保するため、削除を保存の上の行へ分ける。
    assert boxes["save"] - boxes["removeRight"] >= width / 6 or boxes["removeBottom"] <= boxes["saveTop"], boxes
    await expect(remove).to_have_class(re.compile(r"\bbutton-danger\b"))
    await expect(save).to_have_class(re.compile(r"\bbutton-primary\b"))
    await remove.scroll_into_view_if_needed()
    await _screenshot(page, f"settings-repositories-{width}")
    messages: list[str] = []

    async def dismiss(dialog: playwright.async_api.Dialog) -> None:
        messages.append(dialog.message)
        await dialog.dismiss()

    page.once("dialog", dismiss)
    await remove.click()
    await expect(rows).to_have_count(3)
    assert messages == ["github.com/m-owner/repoの登録を削除しますか？"]

    await page.goto(screen_harness.base_url + "/")
    await _open_filters(page)
    options = page.locator("#target-filter option:not([value=''])")
    for repo in by_url:
        await expect(page.locator(f'#target-filter option[value="{repo}"]')).to_have_count(1)
    # pyfltr: allow-comment 試験の土台の他のWIのリポジトリも並ぶため、全体がURLの昇順で登録した3件もその順であることを確かめる。
    values = await options.evaluate_all("options => options.map(option => option.value)")
    assert values == sorted(values) and [value for value in values if value in by_url] == by_url, values
    await page.locator("#create-button").click()
    created = page.locator("#create-dialog #create-target option:not([value=''])")
    await expect(created).to_have_count(3)
    assert await created.evaluate_all("options => options.map(option => option.value)") == by_url
