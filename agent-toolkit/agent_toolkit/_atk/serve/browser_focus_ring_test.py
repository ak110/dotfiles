import io
import json
from urllib.parse import urlencode

import PIL.Image
import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import _at_viewport, _browser_fixture  # noqa: F401

pytestmark = [pytest.mark.browser]

# 祖先が切り取る枠の辺を返す。スクリプトがフォーカスを移すだけの領域（tabindex=-1）は、Tabキーで届かないため除く。
# pyfltr: allow-comment(判断の理由)
_CUT_RINGS_SCRIPT = """() => {
  const found = [];
  const check = element => {
    element.scrollIntoView({block: "center", inline: "nearest"});
    const style = getComputedStyle(element);
    const reach = parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset);
    const box = element.getBoundingClientRect();
    if (style.outlineStyle === "none" || !box.width) return;
    if (element.matches("[role=tab], summary a")) {
      const text = document.createRange();
      text.selectNodeContents(element);
      const letters = text.getBoundingClientRect(), mark = getComputedStyle(element, "::after");
      const space = letters.width ?
        Math.min(letters.left - box.left, box.right - letters.right, letters.top - box.top, box.bottom - letters.bottom) :
        Math.min(parseFloat(mark.paddingLeft), parseFloat(mark.paddingTop));
      if (space + parseFloat(style.outlineOffset) < -0.1) found.push(`枠が文字に重なる: ${element.outerHTML.slice(0, 120)}`);
    }
    let shortened = false;
    for (let clip = element.parentElement; clip && clip !== document.body; clip = clip.parentElement) {
      if (getComputedStyle(clip).overflow === "visible") continue;
      const edge = clip.getBoundingClientRect();
      const left = edge.left + clip.clientLeft, top = edge.top + clip.clientTop;
      // 省略記号で縮めた長い番号は、枠の横も省略と一緒に切れる。 pyfltr: allow-comment(判断の理由)
      shortened ||= clip.matches(".text-clip") && box.width > clip.clientWidth;
      const sides = shortened ? [] : [left - box.left, box.right - left - clip.clientWidth];
      const cut = Math.max(...sides, top - box.top, box.bottom - top - clip.clientHeight) + reach;
      if (cut > 0.6) found.push(`${element.outerHTML.slice(0, 120)}: ${cut.toFixed(1)}px`);
      if (clip.tagName === "DIALOG") break;
    }
  };
  document.querySelectorAll(".event-linked").forEach(check);
  const root = document.querySelector("dialog[open]") || document;
  for (const element of root.querySelectorAll("a[href], button, input, select, textarea, summary, [tabindex='0']")) {
    if (element.disabled || !element.checkVisibility({visibilityProperty: true}) || element.closest(".skip-content")) continue;
    element.focus({preventScroll: true, focusVisible: true});
    if (document.activeElement === element) check(element);
  }
  return found;
}"""


@pytest.mark.cpu_limit(3.0, reason="全画面のフォーカスできる要素に順にフォーカスを当てて測る")
@pytest.mark.asyncio(loop_scope="session")
async def test_ancestors_do_not_cut_focus_rings_and_target_marks(screen_harness: _ScreenHarness) -> None:
    await screen_harness.prepare_values()
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    calls = (("bash", "Bash", {"command": "20261222-215459-201.md"}), ("report", "send_to_user", {"message": "報告"}))
    entries: list[dict] = [{"type": "user", "cwd": "/home/aki/proj", "message": {"content": "依頼"}}]
    for key, name, value in calls:
        full = name if name == "Bash" else f"mcp__plugin_agent-toolkit_agents_server__{name}"
        entries += [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": key, "name": full, "input": value}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": key, "content": '{"ok": true}'}]}},
        ]
    record.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    target = {"host": "browser-test", "engine": "claude", "path": record.as_posix(), "view": "all", "line": 5}
    places = {
        "/": ".entry-copy",
        "/?filename=awi.md": "#detail-close-button",
        "/plans": "#files .file",
        "/sessions?" + urlencode(target): ".kind-user_report .event-linked",
        "/process-loop": "#process-loop-log-button",
        "/settings": ".settings-guide",
    }
    page = screen_harness.page
    for width in (320, 390, 481, 1280):
        async with _at_viewport(page, width, 800):
            for path, ready in places.items():
                await page.goto(screen_harness.base_url + path)
                await playwright.async_api.expect(page.locator(ready).filter(visible=True).first).to_be_visible()
                await playwright.async_api.expect(page.locator("[data-starting]").filter(visible=True)).to_have_count(0)
                found = await page.evaluate(_CUT_RINGS_SCRIPT)
                assert not found, (path, found)


@pytest.mark.asyncio(loop_scope="session")
async def test_colored_rows_stay_under_the_table_focus_ring_and_can_be_pressed(screen_harness: _ScreenHarness) -> None:
    await screen_harness.prepare_values()
    page = screen_harness.page
    expect = playwright.async_api.expect
    table = page.locator(".wi-table-scroll")
    row = page.locator('.entry-row:has([data-unanswered-uwi="true"])')
    for width in (700, 1280):
        async with _at_viewport(page, width, 800):
            await page.goto(screen_harness.base_url + "/")
            await expect(row).to_be_visible()
            if width == 700:
                # 横にはみ出すかは番号の長さとフォントで変わるため、必ず横に送れる幅にする。 pyfltr: allow-comment(判断の理由)
                await page.add_style_tag(content=".wi-entry-table { min-inline-size: 900px; }")
            for position in (0, 0.5, 1):
                await table.evaluate("element => element.focus({focusVisible: true})")
                size = await measure(
                    table,
                    """(element, position) => {
                      element.scrollLeft = (element.scrollWidth - element.clientWidth) * position;
                      return {
                        color: getComputedStyle(element).outlineColor.match(/\\d+/g).slice(0, 3).map(Number),
                        height: element.clientHeight,
                        wide: element.scrollWidth > element.clientWidth,
                      };
                    }""",
                    position,
                )
                assert size["wide"] == (width == 700)
                image = PIL.Image.open(io.BytesIO(await table.screenshot(animations="disabled"))).convert("RGB")
                for x in (1, image.width - 2):
                    covered = [y for y in range(3, size["height"] - 3) if image.getpixel((x, y)) != tuple(size["color"])]
                    assert not covered, (position, x, covered)
            await row.locator(".entry-copy").click()
            await expect(row.locator(".entry-copy")).to_have_attribute("data-copied", "true")
            await table.evaluate("element => element.focus({focusVisible: true})")
            # 行の全面を覆うリンクが受けるため、セルの位置を押す。 pyfltr: allow-comment(判断の理由)
            await row.locator(".target-repo-cell").click(force=True)
            await expect(page.locator("#detail-dialog")).to_be_visible()
