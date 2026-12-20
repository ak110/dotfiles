import contextlib
import json
import os
import pathlib
import re
from collections.abc import Generator

import playwright.async_api
import pytest

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.wi import attachments
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
    _write_entries,
)
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _browser_fixture,
    _BrowserHarness,
    _serve,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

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


def _names(root: pathlib.Path, filename: str = _NAME) -> list[str]:
    return [path.name for path in attachments.paths(root, filename)]


def _rows(dialog: playwright.async_api.Locator) -> playwright.async_api.Locator:
    return dialog.locator(".attachment-row:visible .attachment-name")


async def _screenshot(page: playwright.async_api.Page, name: str) -> None:
    """`ATTACHMENT_EVIDENCE`を渡した時だけ、通常幅と狭い幅の画面を保存する。  pyfltr: allow-comment"""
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
    """実際のクリップボードの画像をCtrl+Vで貼り付け、付いた名前を返す。  pyfltr: allow-comment"""
    await page.evaluate(_COPY_IMAGE)
    await content.press("Control+v")
    await _expect(content).to_have_value(re.compile(r"attachment:image-\d{8}-\d{6}(-\d+)?\.png"))
    found = re.findall(r"attachment:(image-[0-9-]+\.png)", await content.input_value())
    return found[-1]


@contextlib.contextmanager
def _dialogs(page: playwright.async_api.Page) -> Generator[list[str]]:
    """確認のダイアログをすべて了承し、その文を集める。  pyfltr: allow-comment"""
    messages: list[str] = []

    async def accept(dialog: playwright.async_api.Dialog) -> None:
        messages.append(dialog.message)
        await dialog.accept()

    page.on("dialog", accept)
    try:
        yield messages
    finally:
        page.remove_listener("dialog", accept)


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
    await _expect(page.locator("#detail-content").get_by_role("link", name="v2-2.txt をダウンロード")).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_creation_cancel_and_batch_keep_no_attachment(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    dialog = await _open_create(page, harness.base_url)
    content = dialog.locator("#create-content")
    await _paste_image(page, content)
    await dialog.get_by_role("button", name="キャンセル").click()
    await page.get_by_role("button", name="新規追加").click()
    await _expect(content).to_have_value("")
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
async def test_limits_and_rejected_saves_keep_the_input(browser_harness: _BrowserHarness, screen: str) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write_target(harness.root)
    dialog = await (_open_create if screen == "create" else _open_edit)(page, harness.base_url)
    saved = [] if screen == "create" else ["old.txt"]
    content = dialog.locator(f"#{screen}-content")
    picker = dialog.locator(f"#{screen}-attachment-input")
    error = dialog.locator(f"#{screen}-attachment-error")
    await picker.set_input_files({"name": "big.bin", "mimeType": "", "buffer": b"x" * (5 * _MIB + 1)})
    await _expect(error).to_contain_text(
        "big.bin（5.1MB）は1ファイルの上限5MBを超えるため、添付していません。小さくするか分割して"
    )
    files: list[playwright.async_api.FilePayload] = [
        {"name": f"{n}.bin", "mimeType": "", "buffer": b"x" * (5 * _MIB - 100)} for n in range(5)
    ]
    await picker.set_input_files(files)
    await _expect(error).to_contain_text(
        "4.bin（5MB）を加えると1件の合計の上限20MBを超えるため、添付していません。ほかの添付を外すか"
    )
    await _expect(_rows(dialog)).to_have_text([*saved, "0.bin", "1.bin", "2.bin", "3.bin"])
    for n in range(4):
        await dialog.get_by_role("button", name=f"{n}.binを外す", exact=True).click()
    await _expect(error).to_be_hidden()

    await picker.set_input_files({"name": "log.txt", "mimeType": "", "buffer": b"password=fake-password"})
    await content.press("Control+End")
    await content.press_sequentially(" keep")
    value = await content.input_value()
    submit = dialog.get_by_role("button", name="追加" if screen == "create" else "保存", exact=True)
    await submit.click()
    alert = dialog.locator("#create-alert" if screen == "create" else "#detail-alert")
    await _expect(alert).to_contain_text("添付に秘匿値が含まれる: log.txt。次の操作: log.txtを外すか、秘匿値を除いた")
    await _expect(content).to_have_value(value)
    await _expect(_rows(dialog)).to_have_text([*saved, "log.txt"])
    assert path.read_text(encoding="utf-8") == _BODY
    assert _names(harness.root) == ["history.md", "old.txt"]

    await dialog.get_by_role("button", name="log.txtを外す", exact=True).click()
    await picker.set_input_files({"name": "ok.txt", "mimeType": "", "buffer": b"ok"})
    await submit.click()
    await _expect(dialog).to_be_hidden()
    assert len(list(harness.root.glob("attachments/*/ok.txt"))) == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_edit_adds_and_removes_attachments_and_cancel_discards(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write_target(harness.root)
    dialog = await _open_edit(page, harness.base_url)
    content = dialog.locator("#edit-content")
    await _expect(_rows(dialog)).to_have_text(["old.txt"])
    await _paste_image(page, content)
    await dialog.get_by_role("button", name="old.txtを外す", exact=True).click()
    with _dialogs(page) as messages:
        await dialog.get_by_role("button", name="キャンセル", exact=True).click()
        await _expect(dialog.locator("#edit-panel")).to_be_hidden()
    assert messages == ["入力した変更を破棄しますか？"]
    assert path.read_text(encoding="utf-8") == _BODY and _names(harness.root) == ["history.md", "old.txt"]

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


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("notified", [False, True])
async def test_edit_conflict_keeps_attachments_and_can_be_retried(browser_harness: _BrowserHarness, notified: bool) -> None:
    harness, page = browser_harness, browser_harness.page
    path = _write_target(harness.root)
    dialog = await _open_edit(page, harness.base_url)
    content = dialog.locator("#edit-content")
    image = await _paste_image(page, content)
    mine = await content.input_value()
    latest = _BODY + "\n別の担当の追記\n"
    path.write_text(latest, encoding="utf-8")
    if notified:
        await _expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
        harness.current_state.publish()
    else:
        await dialog.get_by_role("button", name="保存", exact=True).click()
    await _expect(dialog.locator("#detail-alert")).to_contain_text("「最新の内容を読み込む」で本文を最新へ置き換え")
    await _expect(content).to_have_value(mine)
    await _expect(_rows(dialog)).to_have_text(["old.txt", image])
    assert path.read_text(encoding="utf-8") == latest

    with _dialogs(page) as messages:
        await dialog.get_by_role("button", name="最新の内容を読み込む").click()
        await _expect(content).to_have_value(f"{latest}attachment:{image}")
    assert messages == ["入力した本文を最新の内容に置き換えますか？"]
    await _expect(_rows(dialog)).to_have_text(["old.txt", image])
    await dialog.get_by_role("button", name="保存", exact=True).click()
    await _expect(dialog).to_be_hidden()
    assert "別の担当の追記" in path.read_text(encoding="utf-8")
    assert _names(harness.root) == ["history.md", image, "old.txt"]


@pytest.mark.asyncio(loop_scope="session")
async def test_retry_after_a_lost_response_reports_the_saved_input(browser_harness: _BrowserHarness) -> None:
    harness, page = browser_harness, browser_harness.page
    _write_target(harness.root)
    dialog = await _open_edit(page, harness.base_url)
    # 本文に参照を残さない保存では本文が変わらず、やり直しは競合でなく同名の添付として拒否される。 pyfltr: allow-comment
    await dialog.locator("#edit-attachment-input").set_input_files({"name": "a.txt", "mimeType": "", "buffer": b"a"})
    await dialog.locator("#edit-content").fill(_BODY)

    async def lose(route: playwright.async_api.Route) -> None:
        if route.request.method == "PUT":
            await route.fetch()
            await route.abort()
        else:
            await route.continue_()

    await page.route(f"**/api/entries/{_NAME}", lose)
    save = dialog.get_by_role("button", name="保存", exact=True)
    await save.click()
    await _expect(dialog.locator("#detail-alert")).to_contain_text("保存結果は未確認です")
    await page.unroute(f"**/api/entries/{_NAME}", lose)
    await save.click()
    await _expect(dialog).to_be_hidden()
    await _expect(page.locator("#operation-notice-message")).to_contain_text("入力は保存済みです")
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
        await dialog.locator("#create-attachment-input").set_input_files(
            [{"name": f"{n}.bin", "mimeType": "", "buffer": data} for n in range(4)]
        )
        await dialog.get_by_role("button", name="追加", exact=True).click()
        await _expect(dialog).to_be_hidden(timeout=20000)
        (folder,) = (path for path in (tmp_path / "attachments").iterdir() if path.is_dir())
        await page.locator(f'.entry-select[data-key="{folder.name}.md"]').click()
        await _expect(page.locator(f'#detail-content img[alt="{image}"]')).to_have_js_property("naturalWidth", 480)
    saved = list(tmp_path.glob("attachments/*/*.bin"))
    assert len(saved) == 4 and all(path.read_bytes() == data for path in saved)
