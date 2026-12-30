import asyncio
import json
import os
import pathlib
import re
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.wi import attachments
from agent_toolkit._testing.screen_order import stale_screen
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _write_entries,
)
from agent_toolkit._testing.serve_browser_layout_support import measure, measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _browser_fixture,
    _BrowserHarness,
    _serve,
    _wait_connected,
)
from agent_toolkit._testing.serve_browser_transport import SEND_ATTEMPTS, lose_answers, routed_responses, wait_out_resends
from agent_toolkit._testing.serve_browser_wi_support import (
    _entry_path,
    _hold_asking,
    _restore_draft,
    _wait_create_candidates,
)

pytestmark = [pytest.mark.browser]

_MIB = 1024 * 1024
_NAME = "20261220-010203-001.md"
_BODY = "---\nstate: inbox\ntype: awi\ntarget_repo: github.com/example/repo\n---\n\n# 添付の対象\n\nattachment:old.txt\n"
_expect = playwright.async_api.expect

_COPY_IMAGE = """async () => {
  const canvas = new OffscreenCanvas(480, 270);
  const context = canvas.getContext('2d');
  context.fillStyle = '#3157d5';
  context.fillRect(0, 0, 480, 270);
  context.fillStyle = '#ffd24a';
  context.fillRect(60, 50, 200, 120);
  const blob = await canvas.convertToBlob({type: 'image/png'});
  await navigator.clipboard.write([new ClipboardItem({'image/png': blob})]);
}"""

_DROP = """(element, files) => {
  const transfer = new DataTransfer();
  for (const [name, text] of files) transfer.items.add(new File([text], name));
  for (const type of ['dragover', 'drop']) {
    element.dispatchEvent(new DragEvent(type, {dataTransfer: transfer, bubbles: true, cancelable: true}));
  }
}"""


@pytest.fixture(autouse=True)
def _targets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        config_settings.config_env_name("repositories"), json.dumps({"github.com/example/repo": {"edit": "awi"}})
    )


def _write_target(root: pathlib.Path) -> pathlib.Path:
    path = _entry_path(root, _NAME)
    path.write_text(_BODY, encoding="utf-8")
    folder = root / "attachments" / _NAME.removesuffix(".md")
    folder.mkdir(parents=True)
    (folder / "old.txt").write_bytes(b"old")
    (folder / "history.md").write_text("<!-- atk:history:2026-12-20T00:00:00+00:00 -->\n経緯\n", encoding="utf-8")
    return path


@pytest.mark.asyncio(loop_scope="session")
async def test_sync_warning_follows_text_attachment(browser_harness: _BrowserHarness) -> None:
    _write_target(browser_harness.root)
    page = browser_harness.page
    await page.goto(f"{browser_harness.base_url}/?filename={_NAME}")
    await _wait_connected(page)
    link = page.locator("#detail-content").get_by_role("link", name="old.txt")
    attachment = page.get_by_role("dialog", name="old.txt")
    parent_status = page.locator("#detail-dialog > #update-status")
    child_status = attachment.locator("#update-status")
    await link.press("Enter")
    await _expect(attachment.locator(".dialog-body")).to_have_text("old")
    browser_harness.current_state.publish("sync-error")
    await _expect(child_status).to_contain_text("WIを同期できません。")
    await page.keyboard.press("Escape")
    await _expect(link).to_be_focused()
    await _expect(parent_status.get_by_role("button", name="再取得")).to_be_visible()
    await link.press("Enter")
    await _expect(child_status.get_by_role("button", name="再取得")).to_be_visible()
    await attachment.get_by_role("button", name="閉じる").click()
    await _expect(link).to_be_focused()
    async with page.expect_response("**/api/sync") as sync:
        await parent_status.get_by_role("button", name="再取得").click()
    assert (await sync.value).ok
    await _expect(parent_status).to_be_hidden()


def _names(root: pathlib.Path, filename: str = _NAME) -> list[str]:
    return [path.name for path in attachments.paths(root, filename)]


def _rows(dialog: playwright.async_api.Locator) -> playwright.async_api.Locator:
    return dialog.locator(".attachment-row:visible .attachment-name")


async def _screenshot(page: playwright.async_api.Page, name: str) -> None:
    if not (directory := os.environ.get("ATTACHMENT_EVIDENCE")):
        return
    original = page.viewport_size
    assert original is not None
    for label, width, height in (("wide", 1280, 900), ("narrow", 390, 844)):
        await page.set_viewport_size({"width": width, "height": height})
        await page.locator(".attachment-list:visible").scroll_into_view_if_needed()
        await page.screenshot(path=pathlib.Path(directory) / f"{name}-{label}.png")
    await page.set_viewport_size(original)


async def _open_create(page: playwright.async_api.Page, base_url: str) -> playwright.async_api.Locator:
    await page.goto(base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    await _wait_create_candidates(page)
    await page.get_by_role("button", name="新規追加").click()
    dialog = page.locator("#create-dialog")
    await dialog.locator("#create-target").select_option("github.com/example/repo")
    return dialog


async def _open_edit(page: playwright.async_api.Page, base_url: str) -> playwright.async_api.Locator:
    await page.goto(f"{base_url}/?filename={_NAME}")
    dialog = page.locator("#detail-dialog")
    await dialog.locator("#edit-button").click()
    return dialog


async def _paste_image(page: playwright.async_api.Page, content: playwright.async_api.Locator) -> str:
    await page.evaluate(_COPY_IMAGE)
    await content.press("Control+v")
    await _expect(content).to_have_value(re.compile(r"attachment:image-\d{8}-\d{6}(-\d+)?\.png"))
    found = re.findall(r"attachment:(image-[0-9-]+\.png)", await content.input_value())
    return found[-1]


@pytest.mark.asyncio(loop_scope="session")
async def test_creation_accepts_paste_drop_and_picker_and_shows_the_image(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    dialog = await _open_create(page, harness.base_url)
    content = dialog.locator("#create-content")
    await content.fill("前の文後の文")
    await content.evaluate("element => element.setSelectionRange(3, 3)")
    image = await _paste_image(page, content)
    await _expect(content).to_have_value(f"前の文 attachment:{image} 後の文")
    await _expect(dialog.locator("img.attachment-preview")).to_have_js_property("naturalWidth", 480)

    await page.evaluate("navigator.clipboard.writeText('貼った文字')")
    await content.press("Control+End")
    await content.press("Control+v")
    await _expect(content).to_have_value(f"前の文 attachment:{image} 後の文貼った文字")

    await dialog.evaluate(_DROP, [["報告 v2.txt", "a"], ["日本語.log", "b"], ["history.md", "c"]])
    async with page.expect_file_chooser() as chooser:
        await dialog.get_by_role("button", name="ファイルを選ぶ").click()
    await (await chooser.value).set_files(
        [{"name": name, "mimeType": "text/plain", "buffer": b"x"} for name in ("v2.txt", "con.txt")]
    )
    await _expect(_rows(dialog)).to_have_text(
        [image, "v2.txt", re.compile(r"^file-\d{8}-\d{6}\.log$"), "history-2.md", "v2-2.txt", "file-con.txt"]
    )
    for name in ("v2.txt", "history-2.md"):
        await dialog.get_by_role("button", name=f"{name}を外す", exact=True).click()
    value = await content.input_value()
    assert "attachment:v2.txt" not in value and "history-2" not in value and "attachment:v2-2.txt" in value
    await _screenshot(page, "create")

    async with page.expect_response(lambda item: item.url.endswith("/api/entries") and item.request.method == "POST") as saved:
        await dialog.get_by_role("button", name="追加", exact=True).click()
    filename = (await (await saved.value).json())["filenames"][0]
    await _expect(dialog).to_be_hidden()
    assert len(_names(harness.root, filename)) == 4
    await page.locator(f'.entry-select[data-key="{filename}"]').click()
    await _expect(page.locator(f'#detail-content img[alt="{image}"]')).to_have_js_property("naturalWidth", 480)
    await _expect(page.locator("#detail-content").get_by_role("link", name="v2-2.txt", exact=True)).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_ignored_creation_and_batch_keep_no_attachment(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    dialog = await _open_create(page, harness.base_url)
    content = dialog.locator("#create-content")
    image = await _paste_image(page, content)
    await dialog.get_by_role("button", name="キャンセル").click()
    await page.get_by_role("button", name="新規追加").click()
    await _expect(content).to_have_value("")
    await _expect(_rows(dialog)).to_have_count(0)
    await _restore_draft(dialog)
    await _expect(_rows(dialog)).to_have_text([image])
    await dialog.get_by_role("button", name="キャンセル").click()
    await page.get_by_role("button", name="新規追加").click()
    await _expect(_rows(dialog)).to_have_count(0)

    await dialog.locator("#create-kind").select_option("batch")
    await _expect(dialog.locator("#create-attachments")).to_be_hidden()
    await dialog.evaluate(_DROP, [["a.txt", "a"]])
    await _expect(dialog.get_by_role("alert").filter(has_text="一括登録では添付できません")).to_be_visible()
    await dialog.locator("#create-kind").select_option("awi")
    await dialog.evaluate(_DROP, [["a.txt", "a"]])
    await dialog.locator("#create-kind").select_option("batch")
    await dialog.get_by_role("button", name="追加", exact=True).click()
    await _expect(dialog.get_by_role("alert").filter(has_text="添付を外してから追加")).to_be_visible()
    assert harness.operations.batch_calls == [] and harness.operations.add_calls == []
    assert not (harness.root / "attachments").exists()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("screen", ["create", "edit"])
async def test_limits_and_rejected_saves_keep_the_input(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch, screen: str
) -> None:
    # 実際の上限の大きさは、画面へ渡すだけで時間の多くを使う。 pyfltr: allow-comment(判断の理由)
    assert attachments.SCREEN_LIMITS == {"file": 5 * _MIB, "item": 20 * _MIB}
    for kind, size in {"file": 1, "item": 4}.items():
        monkeypatch.setitem(attachments._LIMIT_MIB, kind, size)
        monkeypatch.setitem(attachments.SCREEN_LIMITS, kind, size * _MIB)
    harness, page = browser_harness, browser_harness.page
    path = _write_target(harness.root)
    dialog = await (_open_create if screen == "create" else _open_edit)(page, harness.base_url)
    saved = [] if screen == "create" else ["old.txt"]
    content = dialog.locator(f"#{screen}-content")
    picker = dialog.locator(f"#{screen}-attachment-input")
    error = dialog.locator(f"#{screen}-attachment-error")
    await picker.set_input_files({"name": "big.bin", "mimeType": "", "buffer": b"x" * (_MIB + 1)})
    await _expect(error).to_contain_text(
        "big.bin（1.1MB）は1ファイルの上限1MBを超えるため、添付していません。小さくするか分割して"
    )
    files: list[playwright.async_api.FilePayload] = [
        {"name": f"{n}.bin", "mimeType": "", "buffer": b"x" * (_MIB - 100)} for n in range(5)
    ]
    await picker.set_input_files(files)
    await _expect(error).to_contain_text(
        "4.bin（1MB）を加えると1件の合計の上限4MBを超えるため、添付していません。ほかの添付を外すか"
    )
    await _expect(_rows(dialog)).to_have_text([*saved, "0.bin", "1.bin", "2.bin", "3.bin"])
    for n in range(4):
        await dialog.get_by_role("button", name=f"{n}.binを外す", exact=True).click()
    await _expect(error).to_be_hidden()

    await picker.set_input_files({"name": "log.bin", "mimeType": "", "buffer": b"\0password=k7Qzk7Qzk7Qzk7Qzk7Qz\0"})
    await content.press("Control+End")
    await content.press_sequentially(" keep")
    value = await content.input_value()
    submit = dialog.get_by_role("button", name="追加" if screen == "create" else "保存", exact=True)
    await submit.click()
    alert = dialog.locator("#create-alert" if screen == "create" else "#detail-alert")
    await _expect(alert).to_contain_text(
        "文字でない添付に秘匿値が含まれ、伏せられない: log.bin。次の操作: log.binを外すか、秘匿値を除いた"
    )
    assert (await alert.inner_text()).index("次の操作") < (await alert.inner_text()).index("［WI")
    await _expect(content).to_have_value(value)
    await _expect(_rows(dialog)).to_have_text([*saved, "log.bin"])
    assert path.read_text(encoding="utf-8") == _BODY
    assert _names(harness.root) == ["history.md", "old.txt"]

    await dialog.get_by_role("button", name="log.binを外す", exact=True).click()
    await picker.set_input_files({"name": "ok.txt", "mimeType": "", "buffer": b"password=k7Qzk7Qzk7Qzk7Qzk7Qz"})
    await submit.click()
    await _expect(dialog).to_be_hidden()
    await _expect(page.get_by_text("秘匿値を伏せて保存した添付: ok.txt")).to_be_visible()
    assert len(list(harness.root.glob("attachments/*/ok.txt"))) == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_edit_adds_and_removes_attachments_and_draft_can_be_ignored(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write_target(harness.root)
    dialog = await _open_edit(page, harness.base_url)
    content = dialog.locator("#edit-content")
    await _expect(_rows(dialog)).to_have_text(["old.txt"])
    await _paste_image(page, content)
    await dialog.get_by_role("button", name="old.txtを外す", exact=True).click()
    draft = await content.input_value()
    added = await _rows(dialog).all_inner_texts()
    await dialog.get_by_role("button", name="キャンセル", exact=True).click()
    await _expect(dialog.locator("#edit-panel")).to_be_hidden()
    assert path.read_text(encoding="utf-8") == _BODY and _names(harness.root) == ["history.md", "old.txt"]

    await dialog.locator("#edit-button").click()
    await _restore_draft(dialog)
    await _expect(content).to_have_value(draft)
    await _expect(_rows(dialog)).to_have_text(added)
    await dialog.get_by_role("button", name="キャンセル", exact=True).click()
    await dialog.locator("#edit-button").click()
    await _expect(content).to_have_value(_BODY)
    await _expect(_rows(dialog)).to_have_text(["old.txt"])
    image = await _paste_image(page, content)
    await dialog.evaluate(_DROP, [["drop.txt", "d"]])
    await dialog.locator("#edit-attachment-input").set_input_files({"name": "pick.txt", "mimeType": "", "buffer": b"p"})
    await _expect(_rows(dialog)).to_have_text(["old.txt", image, "drop.txt", "pick.txt"])
    await _screenshot(page, "edit")
    await dialog.get_by_role("button", name="old.txtを外す", exact=True).click()
    await dialog.get_by_role("button", name="保存", exact=True).click()
    await _expect(dialog).to_be_hidden()
    assert _names(harness.root) == ["drop.txt", "history.md", image, "pick.txt"]
    saved = path.read_text(encoding="utf-8")
    assert "old.txt" not in saved and all(f"attachment:{name}" in saved for name in (image, "drop.txt", "pick.txt"))
    await page.locator(f'.entry-select[data-key="{_NAME}"]').click()
    await _expect(page.locator(f'#detail-content img[alt="{image}"]')).to_have_js_property("naturalWidth", 480)


def _replace_body_on_save(harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch, path: pathlib.Path, latest: str) -> None:
    edit = harness.operations.edit

    def replace(*args: typing.Any, **kwargs: typing.Any) -> bool:
        monkeypatch.setattr(harness.operations, "edit", edit)
        path.write_text(latest, encoding="utf-8")
        return edit(*args, **kwargs)

    monkeypatch.setattr(harness.operations, "edit", replace)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("notified", [False, True])
async def test_edit_conflict_keeps_attachments_and_can_be_retried(
    browser_harness: _BrowserHarness, notified: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write_target(harness.root)
    dialog = await _open_edit(page, harness.base_url)
    content = dialog.locator("#edit-content")
    image = await _paste_image(page, content)
    mine = await content.input_value()
    latest = _BODY + "\n別の担当の追記\n"
    if notified:
        await _wait_connected(page)
        path.write_text(latest, encoding="utf-8")
        harness.current_state.publish()
    else:
        _replace_body_on_save(harness, monkeypatch, path, latest)
        await page.set_viewport_size({"width": 320, "height": 640})
        await dialog.get_by_role("button", name="保存", exact=True).click()
    alert = dialog.locator("#detail-alert")
    await _expect(alert).to_contain_text("本文をコピーして退避してください。最新の本文を読み込んでも添付の変更は残ります。")
    await _expect(alert).to_be_in_viewport(ratio=1)
    assert await measure(alert, "e => e.scrollHeight <= e.clientHeight + 1")
    if not notified:
        assert (await alert.inner_text()).count(_NAME) == 1
        await _expect(content).to_be_focused()
        for key, target in [("Tab", dialog.locator("#reload-edit-button")), ("Shift+Tab", content)]:
            await page.keyboard.press(key)
            await _expect(target).to_be_focused()
            notice, focused = await measured_box(alert), await measured_box(target)
            assert notice and focused
            assert notice["y"] + notice["height"] < focused["y"], (notice, focused)
            await _expect(target).to_be_in_viewport(ratio=1)
    await _expect(content).to_have_value(mine)
    await _expect(_rows(dialog)).to_have_text(["old.txt", image])
    assert path.read_text(encoding="utf-8") == latest

    confirmation = page.locator("#confirm-dialog")
    await dialog.get_by_role("button", name="最新の内容を読み込む").click()
    await _expect(confirmation).to_contain_text("入力した本文を最新の内容に置き換えますか？")
    await page.keyboard.press("Escape")
    await _expect(confirmation).to_be_hidden()
    await _expect(content).to_have_value(mine)
    await dialog.get_by_role("button", name="最新の内容を読み込む").click()
    await confirmation.get_by_role("button", name="本文を置き換える").click()
    await _expect(content).to_have_value(f"{latest}attachment:{image}")
    await _expect(_rows(dialog)).to_have_text(["old.txt", image])
    await dialog.get_by_role("button", name="保存", exact=True).click()
    await _expect(dialog).to_be_hidden()
    assert "別の担当の追記" in path.read_text(encoding="utf-8")
    assert _names(harness.root) == ["history.md", image, "old.txt"]


@pytest.mark.asyncio(loop_scope="session")
async def test_conflicting_attachment_survives_restoring_the_latest_body(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write_target(harness.root)
    folder = harness.root / "attachments" / _NAME.removesuffix(".md")
    dialog = await _open_edit(page, harness.base_url)
    content = dialog.locator("#edit-content")
    await content.press("Control+End")
    await dialog.evaluate(_DROP, [["new.txt", "mine"]])
    await _expect(content).to_have_attribute("data-draft-kept", "")
    latest = _BODY + "別の担当の追記 attachment:new.txt\n"
    (folder / "new.txt").write_bytes(b"other")
    _replace_body_on_save(harness, monkeypatch, path, latest)
    save = dialog.get_by_role("button", name="保存", exact=True)
    await save.click()
    await dialog.get_by_role("button", name="最新の内容を読み込む").click()
    await page.locator("#confirm-dialog").get_by_role("button", name="本文を置き換える").click()
    expected = latest + "attachment:new-2.txt"
    await _expect(content).to_have_value(expected)
    await _expect(content).to_have_attribute("data-draft-kept", "")
    await page.reload()
    await dialog.locator("#edit-button").click()
    await _restore_draft(dialog)
    await _expect(_rows(dialog)).to_have_text(["new.txt", "old.txt", "new-2.txt"])
    await _expect(content).to_have_value(expected)
    await _expect(dialog.locator("#edit-attachment-error")).to_be_hidden()
    await save.click()
    await _expect(dialog).to_be_hidden()
    assert path.read_text(encoding="utf-8").rstrip() == expected
    assert (folder / "new.txt").read_bytes() == b"other"
    assert (folder / "new-2.txt").read_bytes() == b"mine"


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_retry_after_a_lost_response_reports_the_saved_input(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    _write_target(harness.root)
    await page.clock.install()
    dialog = await _open_edit(page, harness.base_url)
    await _wait_connected(page)
    await dialog.locator("#edit-attachment-input").set_input_files(
        {"name": "a.txt", "mimeType": "", "buffer": b"password=k7Qzk7Qzk7Qzk7Qzk7Qz"}
    )
    await dialog.locator("#edit-content").fill(_BODY)

    sent = await lose_answers(page, f"**/api/entries/{_NAME}", SEND_ATTEMPTS)
    await _hold_asking(page)
    save = dialog.get_by_role("button", name="保存", exact=True)
    await save.click()
    await wait_out_resends(page, dialog.locator("#detail-alert"), "確かめられません")
    await save.click()
    await _expect(dialog).to_be_hidden()
    await _expect(page.locator("#operation-notice-message")).to_contain_text(
        "を保存しました。秘匿値を伏せて保存した添付: a.txt"
    )
    assert len(sent) == SEND_ATTEMPTS + 1 and len(set(sent)) == 1
    assert _names(harness.root) == ["a.txt", "history.md", "old.txt"]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.cpu_limit(3.0, reason="暗号化した通信で1件の上限に近い約20MBの添付を送る。")
async def test_encrypted_transport_saves_an_item_sized_upload(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path
) -> None:
    _write_entries(tmp_path)
    plans = tmp_path / "plans"
    plans.mkdir()
    app = _browser_app(tmp_path, plans, encrypted_transport=True)
    async with _serve(app, browser) as (_context, page, port):
        dialog = await _open_create(page, f"http://127.0.0.1:{port}")
        assert await page.evaluate("Boolean(navigator.serviceWorker.controller)")
        content = dialog.locator("#create-content")
        image = await _paste_image(page, content)
        data = b"x" * (5 * _MIB - 10000)
        files = [tmp_path / f"{n}.bin" for n in range(4)]
        for path in files:
            path.write_bytes(data)
        await dialog.locator("#create-attachment-input").set_input_files(files)
        await dialog.get_by_role("button", name="追加", exact=True).click()
        await _expect(dialog).to_be_hidden(timeout=60000)
        (folder,) = (path for path in (tmp_path / "attachments").iterdir() if path.is_dir())
        await page.locator(f'.entry-select[data-key="{folder.name}.md"]').click()
        await _expect(page.locator(f'#detail-content img[alt="{image}"]')).to_have_js_property("naturalWidth", 480)
    saved = list(tmp_path.glob("attachments/*/*.bin"))
    assert len(saved) == 4 and all(path.read_bytes() == data for path in saved)


@pytest.mark.asyncio(loop_scope="session")
async def test_changed_attachments_can_be_saved_again_on_the_screen(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write_target(harness.root)
    folder = harness.root / "attachments" / _NAME.removesuffix(".md")
    dialog = await _open_edit(page, harness.base_url)
    content = dialog.locator("#edit-content")
    alert = dialog.locator("#detail-alert")
    save = dialog.get_by_role("button", name="保存", exact=True)
    await content.press("Control+End")
    await dialog.evaluate(_DROP, [["new.txt", "mine"]])
    (folder / "new.txt").write_bytes(b"other")
    await save.click()
    await _expect(alert).to_contain_text("もう一度「保存」を押して")
    await _expect(_rows(dialog)).to_have_text(["new.txt", "old.txt", "new-2.txt"])
    await _expect(content).to_have_value(_BODY + "attachment:new-2.txt")

    await dialog.get_by_role("button", name="old.txtを外す", exact=True).click()
    mine = await content.input_value()
    (folder / "old.txt").write_bytes(b"new")
    await save.press("Enter")
    await _expect(dialog.locator("#edit-attachment-error")).to_contain_text("old.txt")
    await _expect(_rows(dialog)).to_have_text(["new.txt", "old.txt", "new-2.txt"])
    await _expect(content).to_have_value(mine)
    assert path.read_text(encoding="utf-8") == _BODY
    assert (folder / "old.txt").read_bytes() == b"new" and not (folder / "new-2.txt").exists()
    await dialog.get_by_role("button", name="old.txtを外す", exact=True).click()
    (folder / "old.txt").unlink()
    # 保存を始めるまで1回目の案内が残り、2回目の案内と文が同じになる。 pyfltr: allow-comment(判断の理由)
    async with page.expect_response(lambda response: response.request.method == "PUT"):
        await save.click()
    await _expect(alert).to_contain_text("もう一度「保存」を押して")
    await _expect(_rows(dialog)).to_have_text(["new.txt", "new-2.txt"])
    await save.click()
    await _expect(dialog).to_be_hidden()
    assert _names(harness.root) == ["history.md", "new-2.txt", "new.txt"]
    assert (folder / "new.txt").read_bytes() == b"other" and (folder / "new-2.txt").read_bytes() == b"mine"
    saved = path.read_text(encoding="utf-8")
    assert "attachment:new-2.txt" in saved and "old.txt" not in saved


@pytest.mark.asyncio(loop_scope="session")
async def test_replaced_attachment_is_selected_again_after_restoring_a_draft(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write_target(harness.root)
    dialog = await _open_edit(page, harness.base_url)
    remove = dialog.get_by_role("button", name="old.txtを外す")
    await remove.press("Enter")
    content = dialog.locator("#edit-content")
    await _expect(content).to_have_attribute("data-draft-kept", "")
    mine = await content.input_value()
    old = harness.root / "attachments" / _NAME.removesuffix(".md") / "old.txt"
    old.write_bytes(b"new")
    await page.reload()
    await dialog.locator("#edit-button").click()
    await _restore_draft(dialog)
    await _expect(dialog.locator("#edit-attachment-error")).to_contain_text("old.txt")
    await _expect(content).to_have_value(mine)
    assert path.read_text(encoding="utf-8") == _BODY and old.read_bytes() == b"new"
    await remove.press("Enter")
    await dialog.get_by_role("button", name="保存", exact=True).press("Enter")
    await _expect(dialog).to_be_hidden()
    assert path.read_text(encoding="utf-8").rstrip() == mine.rstrip()
    assert _names(harness.root) == ["history.md"]


@pytest.mark.asyncio(loop_scope="session")
async def test_reloading_the_latest_body_keeps_removed_attachments(
    browser_harness: _BrowserHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write_target(harness.root)
    dialog = await _open_edit(page, harness.base_url)
    await dialog.get_by_role("button", name="old.txtを外す", exact=True).click()
    _replace_body_on_save(harness, monkeypatch, path, _BODY + "\n別の担当の追記\n")
    save = dialog.get_by_role("button", name="保存", exact=True)
    await save.click()
    await _expect(dialog.locator("#detail-alert")).to_contain_text("添付の変更は残ります")
    await dialog.get_by_role("button", name="最新の内容を読み込む").click()
    await page.locator("#confirm-dialog").get_by_role("button", name="本文を置き換える").click()
    await _expect(dialog.locator("#edit-content")).to_have_value(re.compile("別の担当の追記"))
    await _expect(_rows(dialog)).to_have_count(0)
    await _expect(dialog.locator("#edit-content")).not_to_have_value(re.compile("attachment:old"))
    await save.click()
    await _expect(dialog).to_be_hidden()
    assert _names(harness.root) == ["history.md"]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("action", ["drop", "paste"])
async def test_attaching_while_sending_shows_the_reason(browser_harness: _BrowserHarness, action: str) -> None:
    harness, page = browser_harness, browser_harness.page
    _write_target(harness.root)
    dialog = await _open_edit(page, harness.base_url)
    content = dialog.locator("#edit-content")
    await content.press("Control+End")
    await content.press_sequentially("追記")
    await page.evaluate(_COPY_IMAGE)
    harness.operations.arm_edit_delay()
    try:
        await dialog.get_by_role("button", name="保存", exact=True).click()
        await asyncio.to_thread(harness.operations.edit_started.wait)
        await _expect(content).to_be_disabled()
        if action == "drop":
            await dialog.evaluate(_DROP, [["late.txt", "a"]])
        else:
            await page.keyboard.press("Control+v")
        await _expect(dialog.locator("#edit-attachment-error")).to_contain_text("保存中のため添付していません")
        await _expect(_rows(dialog)).to_have_text(["old.txt"])
    finally:
        harness.operations.edit_release.set()
    await _expect(dialog).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_previous_attachment_errors_do_not_remain(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    dialog = await _open_create(page, browser_harness.base_url)
    picker = dialog.locator("#create-attachment-input")
    alert, error = dialog.locator("#create-alert"), dialog.locator("#create-attachment-error")
    submit = dialog.get_by_role("button", name="追加", exact=True)
    await picker.set_input_files({"name": "log.bin", "mimeType": "", "buffer": b"\0password=k7Qzk7Qzk7Qzk7Qzk7Qz\0"})
    await submit.click()
    await _expect(alert).to_contain_text("秘匿値")
    await dialog.locator("#create-kind").select_option("batch")
    await _expect(alert).to_be_hidden()
    await submit.click()
    await _expect(error).to_contain_text("添付を外してから追加")
    await _expect(alert).to_be_hidden()
    await dialog.locator("#create-kind").select_option("awi")
    await _expect(error).to_be_hidden()

    await submit.click()
    await _expect(alert).to_contain_text("秘匿値")
    await picker.set_input_files({"name": "big.bin", "mimeType": "", "buffer": b"x" * (5 * _MIB + 1)})
    await dialog.locator("#create-content").press_sequentially("入力の続き")
    await _expect(error).to_contain_text("big.bin")
    await dialog.locator("#create-content").fill("")
    await submit.click()
    await _expect(alert).to_be_hidden()
    await _expect(error).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("place", ["view", "list"])
async def test_dropping_a_file_outside_the_attachment_area_keeps_the_screen(
    browser_harness: _BrowserHarness, tmp_path: pathlib.Path, place: str
) -> None:
    harness, page = browser_harness, browser_harness.page
    _write_target(harness.root)
    source = tmp_path / "dropped.txt"
    source.write_text("開かれてはいけない", encoding="utf-8")
    await page.goto(f"{harness.base_url}/?filename={_NAME}" if place == "view" else harness.base_url + "/")
    target = page.locator("#detail-dialog" if place == "view" else "#entry-list")
    await _expect(target).to_be_visible()
    box = await measured_box(target)
    assert box is not None
    point = {"x": box["x"] + 200, "y": box["y"] + 50}
    url = page.url
    opened: list[str] = []
    page.on("framenavigated", lambda frame: opened.append(frame.url))
    page.context.on("page", lambda new: opened.append(new.url))
    cdp = await page.context.new_cdp_session(page)
    data = {"items": [], "files": [str(source)], "dragOperationsMask": 1}
    for kind in ("dragEnter", "dragOver", "drop"):
        await cdp.send("Input.dispatchDragEvent", {"type": kind, **point, "data": data})
    await cdp.detach()
    await page.evaluate("() => new Promise(resolve => setTimeout(resolve, 200))")
    assert (page.url, opened) == (url, [])
    await _expect(target).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_rejected_creation_does_not_cover_the_body_on_a_narrow_screen(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    dialog = await _open_create(page, browser_harness.base_url)
    await page.set_viewport_size({"width": 390, "height": 844})
    secrets: list[playwright.async_api.FilePayload] = [
        {"name": f"{n}.bin", "mimeType": "", "buffer": b"\0password=k7Qzk7Qzk7Qzk7Qzk7Qz\0"} for n in range(8)
    ]
    await dialog.locator("#create-attachment-input").set_input_files(secrets)
    await dialog.locator(".dialog-body").evaluate("element => { element.scrollTop = element.scrollHeight; }")
    await dialog.get_by_role("button", name="追加", exact=True).click()
    alert = dialog.locator("#create-alert")
    await _expect(alert).to_contain_text("秘匿値")
    await _expect(dialog.locator("#create-content")).to_be_focused()
    alert_box, input_box = await measured_box(alert), await measured_box(dialog.locator("#create-content"))
    assert alert_box is not None and input_box is not None
    assert alert_box["y"] + alert_box["height"] <= input_box["y"] + 1


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("chosen", "others", "expected"),
    [
        (["log.txt", "log.txt"], ["log.txt"], ["log-3.txt", "log-2.txt"]),
        (["log.txt", "log.txt"], ["log.txt", "log-2.txt"], ["log-3.txt", "log-2-2.txt"]),
        (["log-2.txt", "log.txt"], ["log.txt"], ["log-2.txt", "log-3.txt"]),
        (["log.txt", "log.txt", "log.txt"], ["LOG.txt", "log-3.txt"], ["log-4.txt", "log-2.txt", "log-3-2.txt"]),
    ],
    ids=["new-name-is-taken-by-another", "numbered-branch", "reversed", "three"],
)
async def test_renamed_attachments_keep_their_own_references(
    browser_harness: _BrowserHarness, chosen: list[str], others: list[str], expected: list[str]
) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write_target(harness.root)
    folder = harness.root / "attachments" / _NAME.removesuffix(".md")
    dialog = await _open_edit(page, harness.base_url)
    content = dialog.locator("#edit-content")
    for index, name in enumerate(chosen):
        await content.press("Control+End")
        await content.press_sequentially(f" 説明{index}:")
        await dialog.evaluate(_DROP, [[name, f"data{index}"]])
    for name in others:
        (folder / name).write_bytes(b"other")
    save = dialog.get_by_role("button", name="保存", exact=True)
    await save.click()
    await _expect(dialog.locator("#detail-alert")).to_contain_text("もう一度「保存」を押して")
    await save.click()
    await _expect(dialog).to_be_hidden()
    references = re.findall(r"説明(\d): attachment:(\S+)", path.read_text(encoding="utf-8"))
    assert references == [(str(index), name) for index, name in enumerate(expected)]
    assert [(folder / name).read_text(encoding="utf-8") for name in expected] == [f"data{n}" for n in range(len(chosen))]
    assert all((folder / name).read_bytes() == b"other" for name in others)


@routed_responses
@pytest.mark.parametrize("line", ["slow", "stalled"])
@pytest.mark.asyncio(loop_scope="session")
async def test_large_attachment_is_added_on_a_slow_line_and_gives_up_on_a_stalled_one(
    browser_harness: _BrowserHarness, line: str
) -> None:
    harness, page = browser_harness, browser_harness.page
    data = b"x" * 500_000
    waited = 0

    async def advance() -> None:
        nonlocal waited
        waited += 5
        await page.clock.run_for(5_000)

    async def carry(route: playwright.async_api.Route) -> None:
        if line == "slow":
            for _ in range(len(route.request.post_data_buffer or b"") // 20_000):
                await advance()
            await route.continue_()

    await page.clock.install()
    dialog = await _open_create(page, harness.base_url)
    await dialog.locator("#create-content").fill("遅い回線の添付")
    await dialog.locator("input[type=file]").set_input_files({"name": "big.bin", "mimeType": "text/plain", "buffer": data})
    await page.route("**/api/request-parts/**", carry)
    await dialog.get_by_role("button", name="追加", exact=True).click()
    alert = dialog.locator("#create-alert")
    if line == "slow":
        await _expect(dialog).to_be_hidden(timeout=30_000)
        assert waited > 120, "上限を超える長さの送信を試していない"
        saved = [path for path in (harness.root / "attachments").rglob("big.bin") if path.read_bytes() == data]
        assert len(saved) == 1
        return
    while not await alert.is_visible():
        await advance()
        assert waited <= 150
    await _expect(alert).to_contain_text("項目を追加できたか確かめられません。")
    await _expect(_rows(dialog)).to_have_count(1)


@stale_screen
@pytest.mark.cpu_limit(2.0, reason="暗号化の有無ごとに実サーバーを起動し、保存されたファイルを調べる。")
@pytest.mark.parametrize("encrypted", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_download_saves_the_attachment_and_keeps_the_detail(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, encrypted: bool
) -> None:
    _write_target(tmp_path)
    plans = tmp_path / "plans"
    plans.mkdir()
    async with _serve(_browser_app(tmp_path, plans, encrypted_transport=encrypted), browser) as (context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/?filename={_NAME}")
        origin = page.locator("#detail-content").get_by_role("link", name="old.txt", exact=True)
        await origin.press("Enter")
        preview = page.get_by_role("dialog", name="old.txt")
        await _expect(preview.get_by_text("old", exact=True)).to_be_visible()
        link = preview.get_by_role("link", name="ダウンロード")
        await _expect(link).to_be_visible()
        assert await page.evaluate("navigator.serviceWorker.controller !== null") is encrypted
        loop = asyncio.get_running_loop()
        saved: asyncio.Future[playwright.async_api.Download] = loop.create_future()

        def record(download: playwright.async_api.Download) -> None:
            saved.set_result(download)

        context.on("page", lambda opened: opened.on("download", record))
        page.on("download", record)
        await link.press("Enter")
        download = await saved
        assert download.suggested_filename == "old.txt"
        assert pathlib.Path(await download.path()).read_bytes() == b"old"
        await _expect(page.locator("#detail-filename")).to_have_text(_NAME)

        (tmp_path / "attachments" / _NAME.removesuffix(".md") / "old.txt").unlink()
        async with context.expect_page() as opened:
            await link.click()
        await _expect((await opened.value).locator("body")).to_contain_text("添付「old.txt」が見つかりません。")
        await _expect(page.locator("#detail-dialog")).to_be_visible()
        await _expect(page.locator("#detail-filename")).to_have_text(_NAME)
