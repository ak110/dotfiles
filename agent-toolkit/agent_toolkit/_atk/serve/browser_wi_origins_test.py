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
    _observe_screen_requests,
    _wait_connected,
    _wait_wi_initial_load,
    retry_pressed,
    watch_retry_presses,
)
from agent_toolkit._testing.serve_browser_transport import (
    routed_responses,
)
from agent_toolkit._testing.serve_browser_wi_support import (
    _question,
)

pytestmark = [pytest.mark.browser]


@pytest.mark.parametrize("scroll", [0, 800, None])
@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_request_thread(browser_harness: _BrowserHarness, scroll: int | None) -> None:
    harness = browser_harness
    source = wi_entry_files.entry_path(harness.root, "20200101-000000-001.md")
    header = "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/a\n"
    source.write_text(header + "---\n\n初版", encoding="utf-8")
    git_repository.init_repository(harness.root, commit_message="初版")
    source.write_text(
        header + "---\n\n要約\n\n## ユーザー発言の逐語引用\n\n> 画像を変換したい\n\n## 完成条件\n\n条件",
        encoding="utf-8",
    )
    other = source.with_name("20200101-000000-002.md")
    other.write_text(header + "---\n\n向きを保って\n\n## 追記: メモ\n\n調査\n\n## 処理結果\n\n結果", encoding="utf-8")
    branch = source.with_name("20200101-000000-003.md")
    branch.write_text(header + f"origin_awi: [{source.name}]\n---\n\n途中", encoding="utf-8")
    question = _question(harness.root, "20200101-000000-004.md")
    question.write_text(
        question.read_text(encoding="utf-8")
        .replace("type: uwi", f"type: uwi\norigin_awi: [{source.name}, {branch.name}, {other.name}]")
        .replace("## 質問", "## 質問\n\n" + "説明\n\n" * (60 if scroll != 0 else 0)),
        encoding="utf-8",
    )
    branch.with_name("20200101-000000-005.md").write_text(
        header + f"origin_awi: [{source.name}]\n---\n\n後発", encoding="utf-8"
    )
    git_repository.commit_all(harness.root, "追記と分割")
    page = harness.page
    expect = playwright.async_api.expect
    async with _hold_route(page, "**/api/wi-origins?*") as (started, _):
        if scroll is None:
            await page.set_viewport_size({"width": 844, "height": 390})
        await page.goto(harness.base_url + "/")
        await _wait_connected(page)
        await page.get_by_role("radio", name="判断待ち", exact=True).check()
        await page.locator(f'.entry-select[data-key="{question.name}"]').press("Enter")
        answer = page.locator("#answer-input")
        content = page.locator("#detail-content")
        await expect(content).to_contain_text("この方針で進めてよいか？")
        await started.wait()
        if scroll is not None:
            await answer.fill("はい")
            await page.locator("#detail-dialog-body").evaluate("(b, top) => b.scrollTop = top", scroll)
        top = await measure(content, "c => c.getBoundingClientRect().top")
    requests = page.locator(".wi-origins section")
    await expect(requests.get_by_role("link")).to_have_text([source.name, other.name])
    await expect(requests.locator(".markdown-body")).to_have_text(["画像を変換したい", "向きを保って"])
    assert await measure(content, "c => c.getBoundingClientRect().top") == pytest.approx(top, abs=1)
    if scroll is None:
        await expect(page.locator("#detail-close-button")).to_be_in_viewport(ratio=1)
        await expect(page.locator("#detail-scroll-actions")).to_be_in_viewport(ratio=1)
        return
    await expect(answer).to_have_value("はい")
    await expect(answer).to_be_focused()
    await page.locator("#save-answer-button").press("Enter")
    await expect(page.locator("#detail-announcement")).to_contain_text("回答しました")
    await page.set_viewport_size({"width": 844, "height": 390})
    dialog = page.locator("#detail-dialog")
    actions = page.locator("#detail-scroll-actions")
    await actions.get_by_role("button", name="末尾へ").click()
    assert await measure(dialog, "d => d.scrollTop") > 0
    await actions.get_by_role("button", name="先頭へ").click()
    assert await measure(dialog, "d => d.scrollTop") == 0
    assert question.read_text(encoding="utf-8").endswith("はい\n")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_missing_origin_retry_and_switch(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    expect = playwright.async_api.expect
    source = wi_entry_files.entry_path(harness.root, "20200101-000000-001.md")
    question = _question(harness.root, "20200101-000000-002.md")
    question.write_text(
        question.read_text(encoding="utf-8").replace("type: uwi", f"type: uwi\norigin_awi: [{source.name}]"), encoding="utf-8"
    )
    following = _question(harness.root, "20200101-000000-003.md")
    git_repository.init_repository(harness.root, commit_message="元のAWIが未到着")
    await page.set_viewport_size({"width": 320, "height": 640})
    await _observe_screen_requests(page, "/api/wi-origins")
    await page.goto(harness.base_url + "/")
    await _wait_wi_initial_load(page)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{question.name}"]').click()
    alert = page.locator(".origin-error")
    await expect(alert).to_contain_text("元のAWI")
    await expect(alert).to_contain_text(source.name)
    await expect(alert.get_by_role("button", name="再取得")).to_be_in_viewport(ratio=1)
    await page.locator("#answer-input").fill("下書き")
    await watch_retry_presses(page)

    async def deliver(route: playwright.async_api.Route) -> None:
        if not source.exists() and await retry_pressed(page):
            source.write_text("---\ntype: awi\nstate: inbox\n---\n\n依頼\n\n## 処理結果\n\n結果", encoding="utf-8")
        await route.continue_()

    await page.route("**/api/wi-origins?*", deliver)
    await alert.get_by_role("button", name="再取得").press("Enter")
    await expect(page.locator(".wi-origins .markdown-body")).to_have_text("依頼")
    await page.unroute("**/api/wi-origins?*", deliver)
    await expect(alert).to_be_hidden()
    await expect(page.locator("#answer-input")).to_have_value("下書き")
    await page.locator("#waiting-next-button").click()
    await expect(page.locator("#detail-filename")).to_have_text(following.name)
    await expect(page.locator(".wi-origins")).to_be_hidden()
    async with _hold_route(page, "**/api/wi-origins?*") as (started, _):
        await page.locator("#waiting-previous-button").click()
        await started.wait()
        await page.locator("#answer-input").fill("はい")
        await page.locator("#save-answer-button").press("Enter")
        await expect(page.locator("#detail-announcement")).to_contain_text("回答しました")
        assert question.read_text(encoding="utf-8").endswith("はい\n")
        await page.locator("#waiting-next-button").click()
        await expect(page.locator("#detail-filename")).to_have_text(following.name)
    await page.wait_for_function("() => window.__screenRequests.pending === 0")
    await expect(page.locator(".wi-origins")).to_be_hidden()
    await expect(alert).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_origin_updates_while_answering(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    expect = playwright.async_api.expect
    question = _question(harness.root, "20200101-000000-004.md")
    first, second, third = (question.with_name(f"20200101-000000-00{i}.md") for i in range(1, 4))
    header = "---\ntype: awi\nstate: inbox\n---\n\n"
    first.write_text(header + "元の依頼", encoding="utf-8")
    parents = f"origin_awi: [{first.name}, {second.name}, {third.name}]"
    question.write_text(question.read_text(encoding="utf-8").replace("type: uwi", f"type: uwi\n{parents}"), encoding="utf-8")
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    await page.get_by_role("radio", name="判断待ち", exact=True).check()
    await page.locator(f'.entry-select[data-key="{question.name}"]').press("Enter")
    alert = page.locator(".origin-error")
    requests = page.locator(".wi-origins .markdown-body")
    await expect(alert).to_contain_text(second.name)
    await expect(alert).to_contain_text(third.name)
    await expect(requests).to_have_text(["元の依頼"])
    answer = page.locator("#answer-input")
    await answer.fill("下書き")
    second.write_text(header + "別の依頼", encoding="utf-8")
    harness.current_state.publish()
    await expect(requests).to_have_text(["元の依頼", "別の依頼"])
    await expect(alert).not_to_contain_text(second.name)
    await expect(alert).to_contain_text(third.name)
    first.unlink()
    harness.current_state.publish()
    await expect(alert).to_contain_text(first.name)
    await expect(requests.filter(has_text="元の依頼")).to_be_visible()
    await expect(page.locator(".wi-origins").get_by_role("heading").filter(has_text=first.name)).to_contain_text("前回分")
    first.write_text(header + "最新の依頼", encoding="utf-8")
    third.write_text(header + "最後の依頼", encoding="utf-8")
    harness.current_state.publish()
    await expect(requests).to_have_text(["最新の依頼", "別の依頼", "最後の依頼"])
    await expect(alert).to_be_hidden()
    await expect(answer).to_have_value("下書き")
    await expect(answer).to_be_focused()


@pytest.mark.parametrize("height", [480, 844])
@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_reference_origin_arrives_after_open(browser_harness: _BrowserHarness, height: int) -> None:
    harness = browser_harness
    page = harness.page
    expect = playwright.async_api.expect
    source = wi_entry_files.entry_path(harness.root, "20200101-000000-001.md")
    header = "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/a\n---\n\n"
    source.write_text(header + "元の依頼\n\n" * 40, encoding="utf-8")
    question = _question(harness.root, "20200101-000000-002.md")
    question.write_text(
        question.read_text(encoding="utf-8").replace("type: uwi", f"type: uwi\norigin_awi: [{source.name}]"), encoding="utf-8"
    )
    parent = source.with_name("20200101-000000-003.md")
    parent.write_text(header + question.name, encoding="utf-8")
    git_repository.init_repository(harness.root, commit_message="質問を参照するWI")
    await page.set_viewport_size({"width": 390, "height": height})
    await page.goto(f"{harness.base_url}/?filename={parent.name}")
    await _wait_connected(page)
    async with _hold_route(page, "**/api/wi-origins?*") as (started, _):
        dialog = page.locator(".wi-reference-dialog[open]")
        content = dialog.locator(".detail-body > .entry-content")
        await page.locator("#detail-content").get_by_text(question.name, exact=True).first.press("Enter")
        await expect(content).to_be_visible()
        await started.wait()
        top = await measure(content, "c => c.getBoundingClientRect().top")
    await expect(dialog.locator(".wi-origins section")).to_be_attached()
    await expect(dialog.get_by_role("button", name="閉じる", exact=True)).to_be_in_viewport(ratio=1)
    assert await measure(content, "c => c.getBoundingClientRect().top") == pytest.approx(top, abs=1)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_duplicate_origin_quote_hidden_when_origin_shown(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.set_viewport_size({"width": 390, "height": 844})
    expect = playwright.async_api.expect
    source = wi_entry_files.entry_path(harness.root, "20200101-000000-001.md")
    attachment_dir = harness.root / "attachments" / source.stem
    attachment_dir.mkdir(parents=True, exist_ok=True)
    (attachment_dir / "log.txt").write_text("sample log\n", encoding="utf-8")
    source.write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/a\n---\n\n"
        "余り枠の改善が細かなバグ修正ばかりになっていないか？ attachment:log.txt\n"
        "品質改善にもっと注力してほしい。\n\n"
        "## 追記: UWI回答の反映\n\n"
        "## ユーザー発言の逐語引用\n\n"
        "UWIの回答本文です。\n",
        encoding="utf-8",
    )
    refined = source.with_name("20200101-000000-003.md")
    refined.write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/a\n---\n\n"
        "要約\n\n"
        "## ユーザー発言の逐語引用\n\n"
        "2020-01-01 00:02の発話:\n\n"
        "```text\n"
        "詳細化済みの発話です。\n\n"
        "> 引用行と `code` を含む。\n"
        "- 箇条書きの項目。\n"
        "```\n\n"
        "> 2つ目の発話です。\n",
        encoding="utf-8",
    )
    report = source.with_name("20200101-000000-002.md")
    report.write_text(
        "---\ntype: uwi\nstate: processing\ntarget_repo: github.com/example/a\n"
        f"source: user-reply\norigin_awi: [{source.name}, {refined.name}]\nquestion_type: report\n---\n\n"
        "# 報告: 余り枠の改善\n\n"
        '<!-- atk-uwi-post {"id":"p1","author":"agent","kind":"report","at":"2020-01-01T00:05:00+09:00"} -->\n\n'
        "2020-01-01 00:00の発話:\n\n"
        "> 余り枠の改善が細かなバグ修正ばかりになっていないか？ attachment:log.txt\n"
        "> 品質改善にもっと注力してほしい。\n\n"
        "## 発話の理解\n\n"
        "- 余り枠の使い方を品質改善へ寄せてほしい要望。\n\n"
        f"発話の元: WI {source.name}\n\n"
        '<!-- atk-uwi-post {"id":"p2","author":"agent","kind":"reply","at":"2020-01-01T00:06:00+09:00"} -->\n\n'
        "2020-01-01 00:02の発話:\n\n"
        "> 詳細化済みの発話です。\n"
        ">\n"
        "> > 引用行と `code` を含む。\n"
        "> - 箇条書きの項目。\n\n"
        "## 発話の理解\n\n"
        "- 詳細化済み発話の理解。\n\n"
        f"発話の元: WI {refined.name}\n\n"
        '<!-- atk-uwi-post {"id":"u1","author":"user","kind":"answer","at":"2020-01-01T00:07:00+09:00"} -->\n\n'
        "UWIの回答本文です。余り枠の改善が細かなバグ修正ばかりになっていないか？品質改善にもっと注力してほしい。\n\n"
        '<!-- atk-uwi-post {"id":"p3","author":"agent","kind":"reply","at":"2020-01-01T00:10:00+09:00"} -->\n\n'
        "2020-01-01 00:08の発話:\n\n"
        "> 追記の質問です。\n\n"
        "## 発話の理解\n\n"
        "- 追記への返事。\n\n"
        f"発話の元: WI {source.name}\n\n"
        "<!-- atk-uwi-thread-end -->\n",
        encoding="utf-8",
    )
    git_repository.init_repository(harness.root, commit_message="重複引用のある報告UWI")
    async with _hold_route(page, "**/api/wi-origins?*") as (started, _):
        await page.goto(f"{harness.base_url}/?filename={report.name}")
        await _wait_connected(page)
        first_post = page.locator('#detail-content .uwi-post[data-post-id="p1"] .uwi-post-body')
        second_post = page.locator('#detail-content .uwi-post[data-post-id="p2"] .uwi-post-body')
        third_post = page.locator('#detail-content .uwi-post[data-post-id="p3"] .uwi-post-body')
        await started.wait()
        await expect(first_post.locator("blockquote")).to_be_visible()
        await expect(first_post.get_by_text("2020-01-01 00:00の発話:")).to_be_visible()
        await expect(first_post.get_by_text(f"発話の元: WI {source.name}")).to_be_visible()
        heading = first_post.get_by_text("発話の理解", exact=True)
        await heading.evaluate("h => h.scrollIntoView()")
        top = await measure(heading, "h => h.getBoundingClientRect().top")
    origins = page.locator(".wi-origins")
    await expect(origins).to_contain_text("余り枠の改善が細かなバグ修正ばかりになっていないか？")
    await expect(origins.get_by_role("link", name="log.txt", exact=True)).to_be_visible()
    await expect(origins).not_to_contain_text("UWIの回答本文です。")
    await expect(first_post.locator("blockquote")).to_be_hidden()
    assert await measure(heading, "h => h.getBoundingClientRect().top") == pytest.approx(top, abs=1)
    await expect(first_post.get_by_text("2020-01-01 00:00の発話:")).to_be_hidden()
    await expect(first_post.get_by_text(f"発話の元: WI {source.name}")).to_be_hidden()
    await expect(first_post.get_by_text("余り枠の使い方を品質改善へ寄せてほしい要望。")).to_be_visible()
    await expect(second_post.locator(":scope > blockquote")).to_be_hidden()
    await expect(second_post.get_by_text("2020-01-01 00:02の発話:")).to_be_hidden()
    await expect(second_post.get_by_text(f"発話の元: WI {refined.name}")).to_be_hidden()
    await expect(third_post.locator("blockquote")).to_be_visible()
    await expect(third_post.get_by_text("2020-01-01 00:08の発話:")).to_be_visible()
    await expect(page.locator('#detail-content .uwi-post[data-post-id="u1"] .uwi-post-body')).to_be_visible()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_text_attachments_in_question_and_origin(browser_harness: _BrowserHarness) -> None:
    root, page = browser_harness.root, browser_harness.page
    expect = playwright.async_api.expect
    source = wi_entry_files.entry_path(root, "20200101-000000-001.md")
    question = _question(root, "20200101-000000-002.md")
    refs = "attachment:notes.MD attachment:log.txt attachment:diff.patch"
    source.write_text(f"---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/a\n---\n\n{refs}\n", encoding="utf-8")
    question.write_text(
        question.read_text(encoding="utf-8")
        .replace("type: uwi", f"type: uwi\norigin_awi: [{source.name}]")
        .replace("## 質問", f"## 質問\n\n{refs}"),
        encoding="utf-8",
    )
    samples = {}
    for path, selector in ((source, ".wi-origins"), (question, "#detail-content")):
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

    original, short_text = samples[source, "log.txt"]
    other, _ = samples[question, "notes.MD"]
    url = f"**/api/wi-attachments/{source.name}/log.txt"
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
