import asyncio
import pathlib
import re

import playwright.async_api
import pytest

from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import (
    _at_viewport,
    _BrowserHarness,
    _hold_route,
    _wait_connected,
)
from agent_toolkit._testing.serve_browser_transport import (
    routed_responses,
)
from agent_toolkit._testing.serve_browser_wi_support import (
    _question,
)

pytestmark = [pytest.mark.browser]


@pytest.mark.asyncio(loop_scope="session")
async def test_origins_are_titled_links_above_the_body(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    expect = playwright.async_api.expect
    titled, plain, absent = (wi_entry_files.entry_path(harness.root, f"20200101-000000-00{i}.md") for i in range(1, 4))
    header = "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/a\n---\n\n"
    titled.write_text(header + "# 画像を変換する\n\n詳しい依頼", encoding="utf-8")
    plain.write_text(header + "向きを保って\n\n補足", encoding="utf-8")
    question = _question(harness.root, "20200101-000000-004.md")
    question.write_text(
        question.read_text(encoding="utf-8").replace(
            "type: uwi", f"type: uwi\norigin_awi: [{titled.name}, {plain.name}, {absent.name}]"
        ),
        encoding="utf-8",
    )
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{question.name}"]').press("Enter")
    origins = page.locator("#detail-dialog .wi-origins")
    items = origins.get_by_role("listitem")
    await expect(items).to_have_text([f"{titled.name} 画像を変換する", f"{plain.name} 向きを保って", absent.name])
    await expect(page.locator("#detail-dialog")).not_to_contain_text("詳しい依頼")
    for width, height in ((1280, 800), (390, 844)):
        async with _at_viewport(page, width, height):
            await origins.scroll_into_view_if_needed()
            gap = await measure(
                origins,
                "o => document.getElementById('detail-content').getBoundingClientRect().top - o.getBoundingClientRect().bottom",
            )
            assert gap >= 8
            assert await measure(origins, "o => o.scrollWidth <= o.clientWidth")
            link = origins.get_by_role("link", name=titled.name)
            await link.press("Enter")
            child = page.locator(".wi-reference-dialog[open]")
            await expect(child).to_contain_text("詳しい依頼")
            await page.keyboard.press("Escape")
            await expect(link).to_be_focused()
    answer = page.locator("#answer-input")
    await answer.fill("下書き")
    absent.write_text(header + "# 後から届いた依頼", encoding="utf-8")
    question.write_text(question.read_text(encoding="utf-8").replace("## 質問", "## 質問\n\n追記"), encoding="utf-8")
    harness.current_state.publish()
    await expect(items.last).to_have_text(f"{absent.name} 後から届いた依頼")
    await expect(answer).to_have_value("下書き")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_text_attachments_in_question(browser_harness: _BrowserHarness) -> None:
    root, page = browser_harness.root, browser_harness.page
    expect = playwright.async_api.expect
    question = _question(root, "20200101-000000-002.md")
    refs = "attachment:notes.MD attachment:log.txt attachment:diff.patch"
    question.write_text(
        question.read_text(encoding="utf-8").replace("## 質問", f"## 質問\n\n{refs}"),
        encoding="utf-8",
    )
    samples = {}
    for path, selector in ((question, "#detail-content"),):
        folder = root / "attachments" / path.stem
        folder.mkdir(parents=True)
        (folder / "diff.patch").write_bytes(b"patch")
        for name in ("notes.MD", "log.txt"):
            text = path.stem
            if name == "notes.MD":
                text = (
                    f"# {path.name}\n\n- 項目\n- [相対](other.md)と[節](#top)[^1]\n\n[^1]: 脚注の文\n\n| 列 |\n| --- |\n| 値 |\n\n<button>{name}</button>\n"
                    + ("a" * 300 + "\n") * 16
                )
            (folder / name).write_bytes(text.encode())
            samples[path, name] = (page.locator(selector).get_by_role("link", name=name, exact=True), text)
    git_repository.init_repository(root, commit_message="同名の添付")
    await page.goto(f"{browser_harness.base_url}/?filename={question.name}")
    await _wait_connected(page)
    await page.locator("#answer-input").fill("書きかけ")
    downloads: asyncio.Queue[playwright.async_api.Download] = asyncio.Queue()
    page.context.on("page", lambda opened: opened.on("download", downloads.put_nowait))
    page.on("download", downloads.put_nowait)
    for (path, name), (link, text) in samples.items():
        await link.press("Enter")
        dialog = page.get_by_role("dialog", name=name)
        body = dialog.locator(".dialog-body")
        if name == "log.txt":
            await expect(body).to_have_js_property("textContent", text)
        else:
            await expect(body.get_by_role("heading", level=1)).to_have_text(path.name)
            await expect(body.locator("ul > li")).to_have_text(["項目", "相対と節[1]"])
            await expect(body.get_by_role("link", name=re.compile("相対|節"))).to_have_count(0)
            await body.get_by_role("link", name="[1]").click()
            await expect(body.get_by_text("脚注の文")).to_be_in_viewport()
            await expect(body.get_by_role("cell")).to_have_text("値")
            await expect(body).to_contain_text(f"<button>{name}</button>")
        assert await measure(body, "e => e.scrollWidth <= e.clientWidth")
        await dialog.get_by_role("link", name="ダウンロード").press("Enter")
        download = await downloads.get()
        assert download.suggested_filename == name
        assert pathlib.Path(await download.path()).read_bytes() == text.encode()
        await page.keyboard.press("Escape")
        await expect(link).to_be_focused()
    await expect(page.locator("#answer-input")).to_have_value("書きかけ")
    await page.locator("#detail-content").get_by_role("link", name="diff.patch をダウンロード").click()
    patch = await downloads.get()
    assert pathlib.Path(await patch.path()).read_bytes() == b"patch"

    original, short_text = samples[question, "log.txt"]
    other, _ = samples[question, "notes.MD"]
    url = f"**/api/wi-attachments/{question.name}/log.txt"
    async with _hold_route(page, url, first_only=True) as (started, _):
        await original.click()
        await started.wait()
        pending = page.get_by_role("dialog", name="log.txt")
        await expect(pending.get_by_role("status")).to_be_visible()
        await pending.get_by_role("button", name="閉じる").click()
        await other.click()
        current = page.get_by_role("dialog", name="notes.MD")
        await expect(current.get_by_role("heading", level=1)).to_have_text(question.name)
    await expect(pending).to_be_hidden()
    await expect(current.get_by_role("heading", level=1)).to_have_text(question.name)
    await page.keyboard.press("Escape")
    await page.route(url, lambda route: route.fulfill(status=404, body="not found"), times=1)
    await original.click()
    await expect(pending.get_by_role("alert")).to_contain_text("見つかりません")
    await expect(pending).not_to_contain_text("not found")
    await page.keyboard.press("Escape")
    for width, height in ((844, 390), (320, 256)):
        async with _at_viewport(page, width, height):
            await original.press("Enter")
            await expect(pending.locator(".dialog-body")).to_have_js_property("textContent", short_text)
            bottom_gap = await measure(
                pending, "d => d.getBoundingClientRect().bottom - d.querySelector('footer').getBoundingClientRect().bottom"
            )
            assert bottom_gap == pytest.approx(0, abs=1)
            await page.keyboard.press("Escape")
            await other.press("Enter")
            await expect(current.get_by_role("heading", level=1)).to_have_text(question.name)
            await current.evaluate("d => d.scrollTop = 900")
            assert await measure(current, "d => d.scrollTop") == 900
            close = current.get_by_role("button", name="閉じる")
            await expect(close).to_be_in_viewport(ratio=1)
            await expect(current.get_by_role("link", name="ダウンロード")).to_be_in_viewport(ratio=1)
            await close.click()
            await expect(other).to_be_focused()
