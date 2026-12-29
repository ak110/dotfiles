import asyncio
import shutil
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import config_settings, config_usage
from agent_toolkit._atk.serve import wi_operations
from agent_toolkit._atk.serve.browser_asset_reload_test import _assert_kept, _serve_newer_assets
from agent_toolkit._atk.serve.browser_drafts_test import _AWI, _offer, _open_target, _thread
from agent_toolkit._atk.serve.browser_settings_test import _open_setting
from agent_toolkit._atk.serve.browser_wi_creation_test import registered_create_targets  # noqa: F401
from agent_toolkit._atk.serve.browser_wi_order_test import _Held, _open, _reopen_while_answering, _write
from agent_toolkit._atk.wi import uwi_thread
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _BrowserHarness,
    _observe_screen_requests,
    _wait_connected,
    _wait_screen_requests_consumed,
    looped_case,
)
from agent_toolkit._testing.serve_browser_transport import SEND_ATTEMPTS, lose_answers, routed_responses, wait_out_resends
from agent_toolkit._testing.serve_browser_wi_support import (
    _AGENT_AWI,
    _allow_asking,
    _entry_path,
    _hold_asking,
    _open_detail_more_if_needed,
    _restore_draft,
    _wait_create_candidates,
)

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect
_DRAFTS = "Object.entries(localStorage).filter(([key]) => key.includes(':draft:')).map(([, value]) => JSON.parse(value))"
_RESYNC = "document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'resync'}}))"


async def _open_edit(page: playwright.async_api.Page) -> playwright.async_api.Locator:
    detail = await _open(page, "target.md")
    await _open_detail_more_if_needed(page, "#edit-button")
    await page.locator("#edit-button").click()
    return detail


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="最新の本文の応答を止めた間の操作を、応答の前後で実ブラウザーで確かめる。")
@pytest.mark.parametrize("action", ["restore", "write"])
@pytest.mark.asyncio(loop_scope="session")
async def test_text_entered_while_the_latest_content_is_read_is_kept(browser_harness: _BrowserHarness, action: str) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write(harness, "target.md", _AGENT_AWI)
    await _observe_screen_requests(page, "/api/entries/target.md")
    await page.goto(harness.base_url + "/")
    await _wait_connected(page)
    detail = await _open_edit(page)
    content = detail.locator("#edit-content")
    typed = await content.input_value() + "\n書きかけ\n"
    await content.fill(typed)
    await detail.locator("#detail-close-button").click()
    await _open_edit(page)
    await _expect(_offer(detail)).to_be_visible()
    path.write_text(path.read_text(encoding="utf-8") + "\n外部の追記\n", encoding="utf-8")
    harness.current_state.publish()
    latest = detail.locator("#reload-edit-button")
    await _expect(latest).to_be_visible()
    held = _Held("GET")
    await page.route("**/api/entries/target.md", held)
    await latest.click()
    await held.started.wait()
    if action == "restore":
        await _restore_draft(detail)
    else:
        await content.fill(typed)
    held.release.set()
    await _wait_screen_requests_consumed(page, ("wi",))
    await _expect(content).to_have_value(typed)
    assert [draft["text"] for draft in await page.evaluate(_DRAFTS)] == [typed]
    await _expect(latest).to_be_visible()
    await latest.click()
    confirmation = page.get_by_role("dialog", name="本文の置き換えの確認")
    await confirmation.get_by_role("button", name="本文を置き換える").click()
    await _expect(content).to_have_value(path.read_text(encoding="utf-8"))


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="回答の応答を止めた間に開き直し、応答の前後を実ブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_offer_is_withdrawn_when_the_reopened_answer_turns_out_to_be_saved(browser_harness: _BrowserHarness) -> None:
    detail, held, path, saved = await _reopen_while_answering(browser_harness)
    await _expect(_offer(detail)).to_be_visible()
    path.write_text(saved, encoding="utf-8")
    held.release.set()
    await _expect(detail.locator("#detail-content")).to_contain_text("自由記述の回答")
    await _expect(_offer(detail)).to_have_count(0)
    assert await browser_harness.page.evaluate(_DRAFTS) == []


@pytest.mark.cpu_limit(4.0, reason="添付の保存を止めた間に書きかけを置き換え、実ブラウザーで読み直して確かめる。")
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.usefixtures("registered_create_targets")
async def test_attachment_of_the_replacing_draft_outlives_the_removal_of_the_old_one(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    opener = page.get_by_role("button", name="新規追加")
    dialog = page.locator("#create-dialog")
    content, picker = dialog.locator("#create-content"), dialog.locator("#create-attachment-input")
    names = dialog.locator("#create-attachment-list .attachment-name")
    await opener.click()
    await picker.set_input_files({"name": "same.txt", "mimeType": "text/plain", "buffer": b"old"})
    await _expect(content).to_have_attribute("data-draft-kept", "")
    await page.reload()
    await page.evaluate(
        """async () => {
          const {name} = (await indexedDB.databases()).find(({name}) => name.endsWith(':drafts'));
          const database = await new Promise(resolve => {
            const opening = indexedDB.open(name);
            opening.onsuccess = () => resolve(opening.result);
          });
          const store = database.transaction('files', 'readwrite').objectStore('files');
          const hold = () => { if (!window.releaseFiles) store.get('hold').onsuccess = hold; };
          hold();
        }"""
    )
    await opener.click()
    await picker.set_input_files({"name": "same.txt", "mimeType": "text/plain", "buffer": b"new"})
    await _expect(names).to_have_text(["same.txt"])
    await _expect(content).not_to_have_attribute("data-draft-kept", "")
    await page.evaluate("window.releaseFiles = true")
    await _expect(content).to_have_attribute("data-draft-kept", "")
    await page.reload()
    await _wait_create_candidates(page)
    await opener.click()
    await _restore_draft(dialog)
    await _expect(names).to_have_text(["same.txt"])
    await dialog.locator("#create-target").select_option("github.com/example/repo")
    await dialog.get_by_role("button", name="追加", exact=True).click()
    await _expect(dialog).to_be_hidden()
    assert [path.read_bytes() for path in browser_harness.root.glob("attachments/*/same.txt")] == [b"new"]


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="追加の応答を止めた間に閉じ、拒否の前後を実ブラウザーで確かめる。")
@pytest.mark.parametrize("reopened", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_refused_creation_is_not_reported_as_unconfirmed(browser_harness: _BrowserHarness, reopened: bool) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    opener, dialog = page.locator("#create-button"), page.locator("#create-dialog")
    held = _Held("POST", {"status": 403, "json": {"error": "合成の理由", "code": "refused"}})
    await page.route("**/api/entries", held)
    await opener.click()
    await dialog.locator("#create-content").fill("---\ntarget_repo: example/repo\n---\n\n本文")
    await dialog.locator("#create-submit-button").click()
    await held.started.wait()
    await dialog.locator("#create-close-button").click()
    warning = dialog.get_by_text("追加できたか確かめられていません。")
    if reopened:
        await opener.click()
        await _expect(warning).to_be_visible()
    held.release.set()
    await _expect(page.get_by_text("項目を追加できませんでした。").first).to_be_visible()
    if not reopened:
        await page.get_by_role("button", name="操作通知を閉じる").click()
        await opener.click()
    await _expect(_offer(dialog)).to_be_visible()
    await _expect(warning).to_have_count(0)
    await _restore_draft(dialog)
    await _expect(dialog.locator("#create-content")).to_have_value("---\ntarget_repo: example/repo\n---\n\n本文")


@pytest.mark.cpu_limit(4.0, reason="欄を選択した間の再描画を、実ブラウザーの選択範囲で確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_redrawing_an_offered_setting_keeps_the_selection(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    await screen_harness.prepare_values()
    port = page.locator('[data-setting="serve_port"]')
    field = port.locator("input").first
    await page.goto(screen_harness.base_url + "/settings?group=serve")
    await _open_setting(port)
    await field.fill("54003")
    await page.reload()
    await _open_setting(port)
    await _expect(_offer(port)).to_be_visible()
    await field.focus()
    await field.press("Control+A")
    config_settings.save_config({**config_settings.load_config(), "serve_host": "redrawn-host"})
    await screen_harness.prepare_values()
    await page.evaluate(_RESYNC)
    await _expect(page.locator('[data-setting="serve_host"] > summary')).to_contain_text("redrawn-host")
    await page.keyboard.type("54004")
    await _expect(field).to_have_value("54004")


@routed_responses
@pytest.mark.cpu_limit(4.0, reason="戻した欄を残したまま新しい資材の応答を受け、実ブラウザーで読み直しの有無を確かめる。")
@pytest.mark.parametrize("form", ["temporary", "repository"])
@pytest.mark.asyncio(loop_scope="session")
async def test_restored_field_blocks_the_reload_for_new_assets(screen_harness: _ScreenHarness, form: str) -> None:
    page = screen_harness.page
    if form == "temporary":
        config_usage.update_temporary("codex_payg_weekly_budget_usd", "5", "2099-01-02T03:04:05+00:00")
    await screen_harness.prepare_values()
    group, selector, name, value = {
        "temporary": ("temporary", '[data-temporary-host=""]', "until", "2099-03-04T05:06:07"),
        "repository": ("repos", "[data-repository-add]", "branches", "develop"),
    }[form]
    editor = page.locator(selector)
    field = editor.get_by_label(name, exact=True)

    async def show() -> None:
        await page.goto(f"{screen_harness.base_url}/settings?group={group}")
        await editor.locator(":scope > summary").click()
        await _expect(field).to_be_visible()

    await show()
    await field.fill(value)
    await page.goto(screen_harness.base_url + "/usage")
    await show()
    await _restore_draft(editor)
    await _expect(field).to_be_focused()
    await _serve_newer_assets(page)
    await _assert_kept(page)
    await _expect(field).to_have_value(value)


@pytest.mark.cpu_limit(2.5, reason="3〜4通りの追記位置と種別を同じサーバーとブラウザーで順に検証する。")
@pytest.mark.parametrize("unsynced", [False, True], ids=["saved", "unsynced"])
@pytest.mark.parametrize(
    "cases",
    [
        ((True, "fill"), (True, "start"), (True, "middle"), (True, "end")),
        ((False, "end"), (True, ""), (False, "")),
    ],
    ids=["answer-edits", "edit-and-unchanged"],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_draft_during_attachment_read(
    browser_harness: _BrowserHarness,
    monkeypatch: pytest.MonkeyPatch,
    unsynced: bool,
    cases: tuple[tuple[bool, str], ...],
) -> None:
    for reply, position in cases:
        shutil.rmtree(browser_harness.root / "attachments" / "target", ignore_errors=True)
        async with looped_case(
            browser_harness.page, f"reply={reply}, unsynced={unsynced}, position={position!r}", clear_storage=True
        ):
            await _verify_draft_during_attachment_read(
                browser_harness, monkeypatch, reply=reply, unsynced=unsynced, position=position
            )


async def _verify_draft_during_attachment_read(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch, *, reply: bool, unsynced: bool, position: str
) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "target.md")
    if reply:
        _thread(path)
    else:
        path.write_text(_AWI, encoding="utf-8")
    if unsynced:
        operations = browser_harness.operations
        save = operations.answer_uwi if reply else operations.edit

        def save_locally(*args: typing.Any, **kwargs: typing.Any) -> None:
            monkeypatch.setattr(operations, save.__name__, save)
            save(*args, **kwargs)
            raise wi_operations.SyncIncompleteError("保存しましたが、同期を終えていません")

        monkeypatch.setattr(operations, save.__name__, save_locally)

    detail = await _open_target(browser_harness)
    await _wait_connected(page)
    if not reply:
        await detail.locator("#edit-button").click()
    control = detail.locator("#answer-input" if reply else "#edit-content")
    await control.fill(await control.input_value() + "送る文。 ")
    await control.press("Control+End")
    await detail.locator("#answer-attachment-input" if reply else "#edit-attachment-input").set_input_files(
        {"name": "note.txt", "mimeType": "text/plain", "buffer": b"note"}
    )
    await _expect(control).to_have_attribute("data-draft-kept", "")
    sent = await control.input_value()
    await page.evaluate("""() => {
      const read = FileReader.prototype.readAsDataURL;
      FileReader.prototype.readAsDataURL = function(file) {
        FileReader.prototype.readAsDataURL = read;
        window.resumeRead = () => read.call(this, file);
      };
    }""")
    await detail.locator("#save-answer-button" if reply else "#save-entry-button").click()
    await page.wait_for_function("!!window.resumeRead")
    addition = " 未送信の追記" if position == "fill" else " 未送信の追記。"
    if position == "fill":
        await control.fill(sent.replace("送る文。", "送る文。" + addition))
    elif position:
        offset = {"start": 0, "middle": len("送る文。"), "end": len(sent)}[position]
        await control.focus()
        await control.evaluate("(field, offset) => field.setSelectionRange(offset, offset)", offset)
        await page.keyboard.insert_text(addition)
        await control.press("Control+Home" if position == "end" else "Control+End")
    await page.evaluate("window.resumeRead()")
    if unsynced:
        await _expect(detail.locator("#detail-alert")).to_contain_text("同期を終えていません")
    elif reply:
        await _expect(detail.locator(".uwi-post-user")).to_contain_text("送る文")
    else:
        await _expect(detail).to_be_hidden()
    saved = path.read_text(encoding="utf-8")
    assert sent.strip() in saved
    assert "未送信の追記" not in saved
    await _open_target(browser_harness)
    if not reply:
        await detail.locator("#edit-button").click()
    await _expect(control).to_be_visible()
    if position:
        await _restore_draft(detail)
        await _expect(control).to_have_value(("" if reply else sent) + addition)
        names = detail.locator(
            "#answer-attachment-list .attachment-name" if reply else "#edit-attachment-list .attachment-name"
        )
        await _expect(names).to_have_text([] if reply else ["note.txt"])
        await detail.locator("#save-answer-button" if reply else "#save-entry-button").click()
        if reply:
            await _expect(detail.locator(".uwi-post-user").last).to_contain_text("未送信の追記")
        else:
            await _expect(detail).to_be_hidden()
        updated = path.read_text(encoding="utf-8")
        assert updated.count("送る文") == updated.count("未送信の追記") == updated.count("attachment:note.txt") == 1
        assert [file.name for file in (browser_harness.root / "attachments/target").iterdir()] == ["note.txt"]
    else:
        await _expect(_offer(detail)).to_have_count(0)


@pytest.mark.parametrize(
    ("mode", "drop"), [("edit", "a"), ("edit", "b"), ("reply", "a"), ("reply", "b"), ("new", "b"), ("unsynced", "b")]
)
@pytest.mark.cpu_limit(3.0, reason="添付の読み込みを止め、実ブラウザーで保存後に再読み込みして再度保存する。")
@pytest.mark.asyncio(loop_scope="session")
async def test_attachment_changes_after_save(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch, mode: str, drop: str
) -> None:
    reply = mode in {"reply", "new"}
    if mode == "unsynced":
        operations = browser_harness.operations
        edit_entry = operations.edit

        def local_save(*args: typing.Any, **kwargs: typing.Any) -> None:
            monkeypatch.setattr(operations, "edit", edit_entry)
            edit_entry(*args, **kwargs)
            raise wi_operations.SyncIncompleteError("保存しましたが、同期を終えていません")

        monkeypatch.setattr(operations, "edit", local_save)

    page = browser_harness.page
    path = _entry_path(browser_harness.root, "target.md")
    folder = browser_harness.root / "attachments/target"
    folder.mkdir(parents=True)
    (folder / "a.txt").write_bytes(b"a")
    body = "元の文 attachment:a.txt"
    if mode == "new":
        _thread(path)
    elif reply:
        _thread(path, uwi_thread.user_post(body))
    else:
        path.write_text(_AWI + body, encoding="utf-8")
    prefix = "answer" if reply else "edit"
    detail = await _open_target(browser_harness)
    await _wait_connected(page)
    edit = detail.locator("#edit-answer-button" if reply else "#edit-button")
    save = detail.locator("#save-answer-button" if reply else "#save-entry-button")
    control = detail.locator("#answer-input" if reply else "#edit-content")

    async def attach(name: str) -> None:
        await control.press("Control+End")
        await detail.locator(f"#{prefix}-attachment-input").set_input_files(
            {"name": name + ".txt", "mimeType": "text/plain", "buffer": name.encode()}
        )
        await _expect(control).to_have_attribute("data-draft-kept", "")

    if mode == "new":
        await control.fill(body)
    else:
        await edit.click()
    await attach("b")
    await page.evaluate("""() => {
      const read = FileReader.prototype.readAsDataURL;
      FileReader.prototype.readAsDataURL = function(file) {
        FileReader.prototype.readAsDataURL = read;
        window.resumeRead = () => read.call(this, file);
      };
    }""")
    await save.press("Enter")
    await page.wait_for_function("!!window.resumeRead")
    await _expect(save).to_have_attribute("aria-busy", "true")
    await detail.get_by_role("button", name=f"{drop}.txtを外す").click()
    add_later = reply or drop == "a"
    if add_later:
        await attach("c")
    await page.evaluate("window.resumeRead()")

    async def check(names: str) -> None:
        if mode == "unsynced" and names == "ab":
            await _expect(detail.locator("#detail-alert")).to_contain_text("同期を終えていません")
        elif reply:
            await _expect(detail.locator(".uwi-post-user")).to_contain_text(names[-1] + ".txt")
        else:
            await _expect(detail).to_be_hidden()
        assert {file.name: file.read_bytes() for file in folder.iterdir()} == {name + ".txt": name.encode() for name in names}
        text = path.read_text(encoding="utf-8")
        for name in "abc":
            assert text.count(f"attachment:{name}.txt") == int(name in names)

    await check("ab")
    await _open_target(browser_harness)
    await _wait_connected(page)
    await edit.click()
    await _restore_draft(detail)
    await save.click()
    await check(("abc" if add_later else "ab").replace(drop, ""))


@pytest.mark.parametrize("when", ["held", "released", "reading"])
@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(2.0, reason="2タブの送信と競合の応答を実ブラウザーで確かめる。")
async def test_edit_keeps_other_tabs_reply(browser_harness: _BrowserHarness, when: str) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "target.md")
    folder = browser_harness.root / "attachments/target"
    folder.mkdir(parents=True)
    (folder / "a.txt").write_bytes(b"a")
    original = "最初の回答 attachment:a.txt"
    _thread(path, uwi_thread.user_post(original))
    detail = await _open_target(browser_harness)
    await _wait_connected(page)
    other = await page.context.new_page()
    held = _Held("POST")
    try:
        await other.goto(page.url)
        await _wait_connected(other)
        await detail.locator("#edit-answer-button").click()
        await detail.get_by_role("button", name="a.txtを外す").click()
        await detail.locator("#answer-input").fill("修正した文")
        if when == "reading":
            await detail.locator("#answer-attachment-input").set_input_files(
                {"name": "c.txt", "mimeType": "text/plain", "buffer": b"c"}
            )
            await page.evaluate("""() => {
              const read = FileReader.prototype.readAsDataURL;
              FileReader.prototype.readAsDataURL = function(file) {
                FileReader.prototype.readAsDataURL = read;
                window.resumeRead = () => read.call(this, file);
              };
            }""")
            await detail.locator("#save-answer-button").click()
            await page.wait_for_function("!!window.resumeRead")
        typed = await detail.locator("#answer-input").input_value()
        await other.route("**/api/entries/answer", held)
        await other.locator("#answer-input").fill("別の回答")
        await other.locator("#save-answer-button").click()
        await held.started.wait()
        assert "別の回答" in path.read_text(encoding="utf-8")
        if when == "released":
            held.release.set()
            await _expect(other.locator("#answer-input")).to_have_value("")
            await other.locator("#answer-input").fill("別の回答")
        await page.bring_to_front()
        browser_harness.current_state.publish()
        await page.evaluate(_RESYNC)
        await _expect(detail.get_by_text("別の回答", exact=True)).to_be_visible()
        await _expect(detail.locator("#detail-status")).to_contain_text("新しい投稿として送れます")
        if when == "reading":
            await page.evaluate("window.resumeRead()")
        await _expect(detail.locator("#answer-input")).to_have_value(typed)
        await _expect(detail.locator("#cancel-answer-edit-button")).to_be_hidden()
        await detail.locator("#save-answer-button").click()
        await _expect(detail.locator(".uwi-post-user").filter(has_text="修正した文")).to_be_visible()
        if when == "released":
            await _restore_draft(detail)
            await _expect(detail.locator("#answer-input")).to_have_value("別の回答")
        else:
            await _expect(_offer(detail)).to_have_count(0)
        posts = uwi_thread.parse(uwi_thread.body_of(path.read_text(encoding="utf-8"))).posts
        assert [post.body for post in posts if post.is_user] == [original, "別の回答", typed.strip("\n")]
        assert (folder / "a.txt").read_bytes() == b"a"
        if when == "reading":
            assert (folder / "c.txt").read_bytes() == b"c"
    finally:
        held.release.set()
        await other.close()


@pytest.mark.asyncio(loop_scope="session")
async def test_draft_kept_after_another_item_failed_to_keep_its_file(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    for name in ("target.md", "other.md"):
        _entry_path(browser_harness.root, name).write_text(_AWI, encoding="utf-8")
    detail = await _open_target(browser_harness)
    await _wait_connected(page)
    control = detail.locator("#edit-content")
    await detail.locator("#edit-button").click()
    await page.evaluate("""() => {
      window.put = IDBObjectStore.prototype.put;
      IDBObjectStore.prototype.put = () => { window.refused = true; throw new DOMException("合成の失敗", "QuotaExceededError"); };
    }""")
    await detail.locator("#edit-attachment-input").set_input_files(
        {"name": "note.txt", "mimeType": "text/plain", "buffer": b"note"}
    )
    await page.wait_for_function("window.refused")
    await _expect(control).not_to_have_attribute("data-draft-kept", "")
    await page.evaluate("() => { IDBObjectStore.prototype.put = window.put; }")
    await detail.locator(".dialog-close").first.click()
    await _expect(detail).to_be_hidden()
    await _open(page, "other.md")
    await detail.locator("#edit-button").click()
    await control.press_sequentially("追記")
    await _expect(control).to_have_attribute("data-draft-kept", "")


async def _press_while_reading(
    harness: _BrowserHarness, *, reply: bool
) -> tuple[playwright.async_api.Locator, playwright.async_api.Locator]:
    page = harness.page
    detail = page.locator("#detail-dialog")
    await _wait_connected(page)
    if not reply:
        await detail.locator("#edit-button").click()
    control = detail.locator("#answer-input" if reply else "#edit-content")
    await control.press_sequentially("送る文")
    await detail.locator(f"#{'answer' if reply else 'edit'}-attachment-input").set_input_files(
        {"name": "note.txt", "mimeType": "text/plain", "buffer": b"note"}
    )
    await _expect(control).to_have_attribute("data-draft-kept", "")
    await page.evaluate("""() => {
      const read = FileReader.prototype.readAsDataURL;
      FileReader.prototype.readAsDataURL = function(file) {
        FileReader.prototype.readAsDataURL = read;
        window.resumeRead = () => read.call(this, file);
        window.failRead = () => this.onerror();
      };
    }""")
    await detail.locator("#save-answer-button" if reply else "#save-entry-button").click()
    await page.wait_for_function("!!window.resumeRead")
    return detail, control


@pytest.mark.parametrize("reply", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_other_operations_wait_while_the_attachment_is_read(browser_harness: _BrowserHarness, reply: bool) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "target.md")
    if reply:
        _thread(path)
        await page.goto(f"{browser_harness.base_url}/?view=waiting&filename=target.md")
    else:
        path.write_text(_AWI, encoding="utf-8")
        await _open_target(browser_harness)
    prefix = "answer" if reply else "edit"
    detail, control = await _press_while_reading(browser_harness, reply=reply)
    other = detail.locator("#waiting-previous-button" if reply else "#cancel-detail-edit-button")
    await _expect(other).to_be_disabled()
    assert await detail.locator("button:visible:enabled:not(.dialog-close):not([aria-busy])").evaluate_all(
        "buttons => buttons.map(button => button.id || button.getAttribute('aria-label')).sort()"
    ) == sorted([f"{prefix}-attachment-button", "note.txtを外す"])
    await _expect(control).to_be_enabled()
    await page.evaluate("window.resumeRead()")
    if reply:
        await _expect(detail.locator(".uwi-post-user")).to_contain_text("送る文")
        await _expect(other).to_be_enabled()
    else:
        await _expect(detail).to_be_hidden()
    assert "送る文" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("reply", [False, True])
@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_closing_while_the_attachment_is_read_does_not_drop_the_save(
    browser_harness: _BrowserHarness, reply: bool, fails: bool
) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "target.md")
    if reply:
        _thread(path)
    else:
        path.write_text(_AWI, encoding="utf-8")
    _entry_path(browser_harness.root, "other.md").write_text(_AWI, encoding="utf-8")
    await _open_target(browser_harness)
    detail, control = await _press_while_reading(browser_harness, reply=reply)

    async def clipped() -> list[list[int]]:
        return await page.evaluate("""() => [...document.querySelectorAll('.ui-toast, .ui-toast *')]
          .filter(node => node.checkVisibility() && node.scrollHeight > node.clientHeight + 1 && node.clientHeight > 0
            && getComputedStyle(node).overflowY !== 'visible')
          .map(node => [node.clientHeight, node.scrollHeight])""")

    await control.press("Control+End")
    await control.press_sequentially("、続き")
    if reply:
        await page.keyboard.press("Escape")
    else:
        await detail.locator(".dialog-close").first.click()
    await _expect(detail).to_be_hidden()
    await _open(page, "other.md")
    await detail.locator("#edit-button").click()
    other = detail.locator("#edit-content")
    await other.press_sequentially("別のWIの入力")
    typed = await other.input_value()
    await page.evaluate("fails => fails ? window.failRead() : window.resumeRead()", fails)
    if fails:
        shown = page.locator("#detail-alert, #operation-notice").filter(has_text="target.md")
        await _expect(shown).to_contain_text("添付を読めず、")
        await _expect(shown).to_contain_text("開き直して書きかけを戻し、添付し直してください。")
        async with _at_viewport(page, 320, 640):
            assert not await clipped()
            await detail.locator(".dialog-close").first.click()
            await _expect(detail).to_be_hidden()
            await _expect(page.locator(".ui-toast-item").filter(has_text="target.md")).to_be_visible()
            await page.locator(".ui-toast-item .identifier, .ui-toast-item a, .ui-toast-item .ui-toast-text").last.evaluate(
                "node => { node.textContent = node.textContent.replace('target.md', '20261229-174418-015.md'); }"
            )
            assert not await clipped()
    else:
        result = page.locator(".ui-toast-result").filter(has_text="target.md")
        await _expect(result).to_contain_text("回答しました。" if reply else "保存しました。")
    await _expect(other).to_have_value(typed)
    saved = path.read_text(encoding="utf-8")
    assert ("送る文" in saved) is not fails
    assert "、続き" not in saved
    kept = await page.evaluate(f"{_DRAFTS}.map(draft => draft.text).filter(text => text.includes('、続き'))")
    assert len(kept) == 1
    assert ("送る文" in kept[0]) is (fails or not reply)


@routed_responses
@pytest.mark.parametrize("reply", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_pressing_again_while_the_lost_answer_is_asked_does_not_write_twice(
    browser_harness: _BrowserHarness, reply: bool
) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "target.md")
    if reply:
        _thread(path)
    else:
        path.write_text(_AWI, encoding="utf-8")
    await page.clock.install()
    detail = await _open_target(browser_harness)
    asked, answer = asyncio.Event(), asyncio.Event()

    async def hold(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        asked.set()
        await answer.wait()
        await route.fulfill(response=response)

    await page.route("**/api/write-answers/*", hold)
    sent = await lose_answers(page, "**/api/entries/answer" if reply else "**/api/entries/target.md", SEND_ATTEMPTS)
    await _hold_asking(page)
    _detail, _control = await _press_while_reading(browser_harness, reply=reply)
    await page.evaluate("window.resumeRead()")
    await wait_out_resends(page, detail.locator("#detail-alert"), "確かめられません")
    await _allow_asking(page)
    browser_harness.current_state.publish()
    await asyncio.wait_for(asked.wait(), 20)
    await page.evaluate("""() => {
      window.resumeRead = undefined;
      const read = FileReader.prototype.readAsDataURL;
      FileReader.prototype.readAsDataURL = function(file) {
        FileReader.prototype.readAsDataURL = read;
        window.resumeRead = () => read.call(this, file);
      };
    }""")
    await detail.locator("#save-answer-button" if reply else "#save-entry-button").click()
    await page.wait_for_function("!!window.resumeRead")
    async with page.expect_response("**/api/write-answers/*"):
        answer.set()
    await page.evaluate("window.resumeRead()")
    if reply:
        await _expect(detail.locator("#answer-input")).to_have_value("")
    else:
        await _expect(detail).to_be_hidden()
    assert len(set(sent)) == 1
    assert path.read_text(encoding="utf-8").count("送る文") == 1


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(2.0, reason="応答を失った訂正の結果を尋ねる間の続きを、実ブラウザーで再読み込みの後まで確かめる。")
async def test_text_added_to_an_edited_answer_before_its_result_moves_to_the_saved_post(
    browser_harness: _BrowserHarness,
) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "target.md")
    _thread(path, uwi_thread.user_post("元の回答"))
    await page.clock.install()
    detail = await _open_target(browser_harness)
    await _wait_connected(page)
    await detail.locator("#edit-answer-button").click()
    control = detail.locator("#answer-input")
    await control.fill("訂正した回答")
    await lose_answers(page, "**/api/entries/answer", SEND_ATTEMPTS)
    asking = _Held("GET")
    await page.route("**/api/write-answers/*", asking)
    await detail.locator("#save-answer-button").click()
    await wait_out_resends(page, detail.locator("#detail-alert"), "確かめられません")
    browser_harness.current_state.publish()
    await asyncio.wait_for(asking.started.wait(), 20)
    await control.press("Control+End")
    await control.press_sequentially("、続き")
    asking.release.set()
    await wait_out_resends(page, page.locator("body"), "target.mdへ回答しました。")
    await _expect(control).to_have_value("訂正した回答、続き")
    await _expect(detail.locator("#cancel-answer-edit-button")).to_be_visible()
    saved = uwi_thread.parse(uwi_thread.body_of(path.read_text(encoding="utf-8"))).posts[-1]
    assert saved.body == "訂正した回答"
    await _open_target(browser_harness)
    await detail.locator("#edit-answer-button").click()
    await _restore_draft(detail)
    await _expect(control).to_have_value("訂正した回答、続き")
    await detail.locator("#save-answer-button").click()
    await _expect(detail.locator(".uwi-post-user")).to_contain_text("、続き")
    posts = uwi_thread.parse(uwi_thread.body_of(path.read_text(encoding="utf-8"))).posts
    assert [post.body for post in posts if post.is_user] == ["訂正した回答、続き"]
