"""続けて押した時に、1回目で同じ位置へ出た確定の操作まで押したことにならないことを確かめる。 pyfltr: allow-comment(判断の理由)"""

import pathlib

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
)
from agent_toolkit._testing.serve_browser_layout_support import measured_box
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _BrowserHarness,
)
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [pytest.mark.browser]

# 押した位置に確定のボタンが重なるかを、押す前と後の配置から求める。 pyfltr: allow-comment(判断の理由)
_HIT_SCRIPT = "([x, y]) => document.elementFromPoint(x, y)?.closest('button')?.id ?? ''"


async def _press_twice(page: playwright.async_api.Page, button: playwright.async_api.Locator, phone: bool, side: float) -> str:
    box = await measured_box(button)
    assert box is not None
    x, y = box["x"] + box["width"] * side, box["y"] + box["height"] / 2
    if phone:
        await page.touchscreen.tap(x, y)
        await page.touchscreen.tap(x, y)
    else:
        await page.mouse.dblclick(x, y)
    await page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    return str(await page.evaluate(_HIT_SCRIPT, [x, y]))


async def _open(page: playwright.async_api.Page, base_url: str) -> playwright.async_api.Locator:
    await page.goto(base_url + "/?filename=awi.md")
    detail = page.locator("#detail-dialog")
    await playwright.async_api.expect(detail.locator("#adopt-button")).to_be_visible()
    return detail


@pytest.mark.cpu_limit(3.0, reason="2つの幅で、続けて押す操作と、落ち着いて押し直す操作を確かめる")
@pytest.mark.parametrize("phone", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_pressing_twice_stops_at_the_confirmation(
    browser_harness: _BrowserHarness, browser: playwright.async_api.Browser, phone: bool
) -> None:
    path: pathlib.Path = _entry_path(browser_harness.root, "awi.md")
    # 本文が長く、ダイアログが画面の高さいっぱいの時に、下部のボタンの位置が切り替えの前後で変わらない。
    # pyfltr: allow-comment(判断の理由)
    with path.open("a", encoding="utf-8") as stream:
        stream.write("\n段落\n" * 60)
    before = path.read_text(encoding="utf-8")
    context = await browser.new_context(has_touch=phone, is_mobile=phone)
    page = await context.new_page()
    expect = playwright.async_api.expect
    saves: list[str] = []
    page.on("request", lambda request: saves.append(request.url) if request.method == "POST" else None)
    try:
        for width in (1280, 320):
            async with _at_viewport(page, width, 800):
                for opener, confirm, field in (
                    ("adopt", "confirm-adopt", "decision-note"),
                    ("edit", "save-entry", "edit-content"),
                ):
                    detail = await _open(page, browser_harness.base_url)
                    saves.clear()
                    hit = await _press_twice(page, detail.locator(f"#{opener}-button"), phone, 0.75)
                    await expect(detail.locator(f"#{field}")).to_be_focused()
                    await expect(detail.locator(f"#{confirm}-button")).to_be_visible()
                    assert hit == f"{confirm}-button", "確定のボタンが重ならず、続けて押す操作を確かめられない"
                    assert not [url for url in saves if "/api/entries/" in url], (opener, width)
                    assert path.read_text(encoding="utf-8") == before

                detail = await _open(page, browser_harness.base_url)
                await detail.locator("#adopt-button").focus()
                for _ in range(3):
                    await page.keyboard.press("Enter")
                await expect(detail.locator("#decision-note")).to_be_focused()
                assert path.read_text(encoding="utf-8") == before
                # 間を空けて押せば確定できる。 pyfltr: allow-comment(判断の理由)
                await page.wait_for_function(
                    "start => performance.now() - start > 600", arg=await page.evaluate("performance.now()")
                )
        confirm_adopt = detail.locator("#confirm-adopt-button")
        await (confirm_adopt.tap() if phone else confirm_adopt.click())
        await expect(detail).to_be_hidden()
        assert "state: adopted" in path.read_text(encoding="utf-8")
    finally:
        await context.close()


@pytest.mark.parametrize("phone", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_pressing_twice_reaches_only_the_same_action(
    browser_harness: _BrowserHarness, browser: playwright.async_api.Browser, phone: bool
) -> None:
    context = await browser.new_context(has_touch=phone, is_mobile=phone, viewport={"width": 390, "height": 800})
    page = await context.new_page()
    try:
        await _open(page, browser_harness.base_url)
        await page.evaluate(
            """() => {
              window.pressed = [];
              document.body.insertAdjacentHTML('beforeend', '<dialog id="probe"><form method="dialog">'
                + '<button type="button">増やす</button></form></dialog>');
              const probe = document.getElementById('probe');
              for (const dialog of document.querySelectorAll('dialog[open]')) dialog.close();
              probe.showModal();
              probe.addEventListener('click', event => {
                pressed.push(event.target.textContent);
                if (window.redraw) event.target.replaceWith(event.target.cloneNode(true));
              });
              probe.addEventListener('submit', () => pressed.push('確定'));
            }"""
        )
        button = page.locator("#probe form button")
        await _press_twice(page, button, phone, 0.5)
        assert await page.evaluate("pressed") == ["増やす", "増やす"], "同じ操作の続けた押下を捨てている"
        await page.evaluate("() => { pressed.length = 0; window.redraw = true; }")
        await _press_twice(page, button, phone, 0.5)
        assert await page.evaluate("pressed") == ["増やす", "増やす"], "描き直した同じ操作の続けた押下を捨てている"
        await page.evaluate(
            """() => {
              pressed.length = 0;
              window.redraw = false;
              document.querySelector('#probe form').innerHTML = '<button type="button">削除</button>';
              const opener = document.querySelector('#probe form button');
              opener.addEventListener('click', () => {
                opener.outerHTML = '<button type="submit">実行</button>';
              });
            }"""
        )
        await page.wait_for_function("start => performance.now() - start > 600", arg=await page.evaluate("performance.now()"))
        await _press_twice(page, button, phone, 0.5)
        assert await page.evaluate("pressed") == ["削除"]
        await playwright.async_api.expect(page.locator("#probe")).to_be_visible()
    finally:
        await context.close()
