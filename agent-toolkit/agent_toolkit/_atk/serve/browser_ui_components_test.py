import playwright.async_api
import pytest

from agent_toolkit._atk.serve import assets
from agent_toolkit._testing.serve_browser_layout_support import measure, measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
)
from agent_toolkit._testing.serve_layout_guard import ACTION_GAPS_SCRIPT, DANGER_ROLES_SCRIPT, GROUP_GAPS_SCRIPT

pytestmark = [pytest.mark.browser]

_PAGE = """<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><style>{css}</style></head>
<body><main class="ui-stack">
  <div class="ui-actions" data-align="end" id="actions">
    <button type="button">ファイル名をコピー</button>
    <span class="ui-actions"><button type="button">先頭へ</button><button type="button">末尾へ</button></span>
    <button type="button">閉じる</button>
  </div>
  <p class="ui-split" id="split"><span>alpha: 取得に失敗しました</span><button type="button" id="retry">再取得</button></p>
  <div class="ui-stack" id="hidden-stack" hidden>隠す</div>
  <button type="button" id="hidden-action" hidden><svg class="app-icon"></svg>再取得</button>
  <button type="button" id="open">保存ダイアログを開く</button>
</main>
<dialog class="ui-dialog" id="dialog" aria-labelledby="dialog-title">
  <header class="ui-dialog-header"><h2 id="dialog-title">WIを保存</h2></header>
  <div class="ui-dialog-body">
    <div class="ui-notice" data-tone="error" role="alert" id="notice">
      <button type="button" class="button-icon ui-notice-dismiss" aria-label="操作通知を閉じる">×</button>
      <span class="ui-notice-text">保存できませんでした。対象のWIは別の担当が更新済みのため、
今回の変更は保存していません。次の操作: 最新の内容を読み込み、変更を入れ直してから保存してください。</span>
    </div>
    <p>本文を保存します。</p>
  </div>
  <footer class="ui-dialog-footer ui-actions">
    <button type="button">キャンセル</button><button type="button" id="save">保存</button>
  </footer>
</dialog></body></html>"""


_SIZES = ((1280, 800), (320, 640))


async def _page(browser: playwright.async_api.Browser) -> playwright.async_api.Page:
    context = await browser.new_context()
    page = await context.new_page()
    await page.set_content(_PAGE.format(css=assets.CSS))
    return page


@pytest.mark.asyncio(loop_scope="session")
async def test_nested_action_groups_are_evenly_spaced(browser: playwright.async_api.Browser) -> None:
    page = await _page(browser)
    for width, height in _SIZES:
        async with _at_viewport(page, width, height):
            groups = await measure(page.locator("main"), ACTION_GAPS_SCRIPT)
            actions = [group for group in groups if group["labels"][0] == "ファイル名をコピー"]
            assert actions[0]["labels"] == ["ファイル名をコピー", "先頭へ", "末尾へ", "閉じる"]
            assert actions[0]["gaps"] and set(actions[0]["gaps"]) == {8}, actions
            assert await page.locator("#hidden-stack").is_hidden()
            assert await page.locator("#hidden-action").is_hidden()
            assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.asyncio(loop_scope="session")
async def test_busy_button_keeps_size_position_and_focus(browser: playwright.async_api.Browser) -> None:
    page = await _page(browser)
    await page.set_viewport_size({"width": 320, "height": 640})
    retry = page.locator("#retry")
    before = await measured_box(retry)
    await retry.focus()
    await retry.evaluate(
        "button => { button.setAttribute('aria-busy', 'true'); button.setAttribute('aria-disabled', 'true'); }"
    )
    await playwright.async_api.expect(retry).to_be_focused()
    assert await measured_box(retry) == before
    assert await measure(retry, "button => getComputedStyle(button, '::before').content") == '""'


@pytest.mark.asyncio(loop_scope="session")
async def test_dialog_is_centered_and_notice_wraps_without_scroll(browser: playwright.async_api.Browser) -> None:
    page = await _page(browser)
    for width, height in _SIZES:
        async with _at_viewport(page, width, height):
            opener = page.locator("#open")
            await opener.focus()
            await page.evaluate("document.getElementById('dialog').showModal()")
            metrics = await measure(
                page.locator("#dialog"),
                """dialog => {
                  const box = dialog.getBoundingClientRect();
                  const notice = document.getElementById('notice');
                  const style = getComputedStyle(notice);
                  const content = notice.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
                  const lines = [...notice.querySelector('.ui-notice-text').getClientRects()];
                  const dismiss = notice.querySelector('.ui-notice-dismiss');
                  const dismissStyle = getComputedStyle(dismiss);
                  const beside = dismiss.getBoundingClientRect().width
                    + parseFloat(dismissStyle.marginLeft) + parseFloat(dismissStyle.marginRight);
                  const body = dialog.querySelector('.ui-dialog-body');
                  return {
                    left: box.left, right: innerWidth - box.right, top: box.top, bottom: innerHeight - box.bottom,
                    widest: Math.max(...lines.map(line => line.width)), content, beside,
                    widestBelow: Math.max(0, ...lines
                      .filter(line => line.top >= dismiss.getBoundingClientRect().bottom)
                      .filter(line => line.top < Math.max(...lines.map(other => other.top)))
                      .map(line => line.width)),
                    lineCount: new Set(lines.map(line => Math.round(line.top))).size,
                    noticeScrolls: notice.scrollHeight > notice.clientHeight + 1,
                    bodyScrolls: body.scrollHeight > body.clientHeight + 1,
                  };
                }""",
            )
            assert abs(metrics["left"] - metrics["right"]) <= 1 and abs(metrics["top"] - metrics["bottom"]) <= 1, metrics
            assert not metrics["noticeScrolls"] and not metrics["bodyScrolls"], metrics
            assert metrics["widest"] <= metrics["content"] + 1, metrics
            if width == 320:
                assert metrics["widestBelow"] > 0, metrics
            if metrics["widestBelow"] > 0:
                assert metrics["widestBelow"] >= metrics["content"] * 0.9, metrics
            elif metrics["lineCount"] > 1:
                assert metrics["widest"] >= (metrics["content"] - metrics["beside"]) * 0.9, metrics
            await page.keyboard.press("Escape")
            await playwright.async_api.expect(page.locator("#dialog")).to_be_hidden()
            await playwright.async_api.expect(opener).to_be_focused()


@pytest.mark.asyncio(loop_scope="session")
async def test_irreversible_actions_require_the_danger_part(browser: playwright.async_api.Browser) -> None:
    page = await (await browser.new_context()).new_page()
    await page.set_content("""
      <button class="button-secondary">WIを削除</button>
      <button class="button-primary wide" hidden>受け付けを止めて、終わったら停止</button>
      <button class="button-secondary">受け付けを止める</button>
      <button aria-label="登録を削除"></button>
      <button class="button-secondary">一時指定を全解除</button><button class="button-secondary">解除</button>
      <button class="button-secondary">保留を解除</button>
      <button class="button-danger">削除</button>
      <button class="button-danger-confirm">本文を置き換える</button>
      <button class="button-primary">確認した</button><button class="button-secondary">確認した</button>
      <button role="tab">停止</button>
      <button class="subagent-item ui-bar">古い記録を削除する担当</button>
      <div id="answer-choices"><button class="button-secondary">削除する</button></div>
    """)
    assert await page.evaluate(DANGER_ROLES_SCRIPT) == [
        "WIを削除: button-secondary",
        "受け付けを止めて、終わったら停止: button-primary wide",
        "受け付けを止める: button-secondary",
        "登録を削除: 部品なし",
        "一時指定を全解除: button-secondary",
        "解除: button-secondary",
    ]


@pytest.mark.asyncio(loop_scope="session")
async def test_parts_of_one_group_must_be_closer_than_the_next_group(browser: playwright.async_api.Browser) -> None:
    context = await browser.new_context(viewport={"width": 390, "height": 844})
    page = await context.new_page()
    fields = """<div class="ui-field"><label for="a">名前</label><input id="a" aria-describedby="note error">
      <p id="note">補足</p><p id="error">名前を入力してください。</p></div>
      <div class="ui-field"><label for="b">場所</label><input id="b"></div>"""
    body = f'<main><h2>見出し</h2><div class="ui-stack" id="fields">{fields}</div></main>'
    await page.set_content(f'<style>{assets.CSS}</style><section class="screen">{body}</section>')
    assert await page.evaluate(GROUP_GAPS_SCRIPT) == []
    await page.locator("#fields").evaluate("fields => { fields.style.gap = '4px'; }")
    found = await page.evaluate(GROUP_GAPS_SCRIPT)
    assert [line.split(":")[0] for line in found] == ["場所", "#error 名前を入力してください。"], found
