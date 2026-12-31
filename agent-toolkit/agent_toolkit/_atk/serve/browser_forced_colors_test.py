import io
from urllib.parse import urlencode

import PIL.Image
import PIL.ImageChops
import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_harness_support import _ScreenHarness

pytestmark = [pytest.mark.browser]

_CURRENT = '[aria-current]:not([aria-current="false"]), [aria-selected="true"], .ui-segmented label:has(:checked)'

_CURRENT_ITEMS_SCRIPT = """selector => {
  document.head.append(Object.assign(document.createElement("style"), {textContent: "dialog { display: none !important; }"}));
  document.activeElement?.blur();
  const shown = [...document.querySelectorAll(selector)].filter(element => element.checkVisibility());
  shown.forEach((element, index) => {
    element.dataset.marked = index;
    (element.closest(".entry-row") || element).dataset.shot = index;
  });
  return shown.map(element => element.closest(".app-nav, .ui-tabs, .ui-segmented, .entry-row, .pane-item")
    ?.className ?? element.className);
}"""

# リンクの並びのタブは、今の文書だけがリンクでない要素になる。 pyfltr: allow-comment(外部制約)
_UNMARK_SCRIPT = """element => {
  if (element.matches(".ui-tabs > span")) {
    const link = Object.assign(document.createElement("a"), {href: "#", textContent: element.textContent});
    link.dataset.shot = element.dataset.shot;
    element.replaceWith(link);
    return;
  }
  for (const name of ["aria-current", "aria-selected"]) if (element.hasAttribute(name)) element.setAttribute(name, "false");
  // 比べている間に届いた読み取りで、画面が印を付け直さないようにする。
  element.setAttribute = () => {};
  for (const input of element.querySelectorAll("input")) input.checked = false;
}"""


async def _shot(locator: playwright.async_api.Locator) -> PIL.Image.Image:
    return PIL.Image.open(io.BytesIO(await locator.screenshot(animations="disabled"))).convert("RGB")


@pytest.mark.cpu_limit(2.5, reason="5画面を開き、現在地と選択中の項目ごとに2回描いて比べる（最大実測1.93秒）")
@pytest.mark.asyncio(loop_scope="session")
async def test_current_items_stay_distinct_in_forced_colors(screen_harness: _ScreenHarness) -> None:
    await screen_harness.prepare_values()
    bugs = screen_harness.plan_path.with_name("plan.bugs.md")
    bugs.write_text("# バグ\n", encoding="utf-8")
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    session = {"host": "browser-test", "engine": "claude", "path": record.as_posix()}
    plan = {"host": "browser-test", "path": screen_harness.plan_path.name}
    places = {
        "/?filename=awi.md": ('.entry-select[aria-current="true"]', {"app-nav", "ui-segmented", "entry-row"}),
        "/plans?" + urlencode(plan): ("#preview .ui-tabs [aria-current]", {"app-nav", "ui-tabs", "pane-item"}),
        "/sessions?" + urlencode(session): ('.session-item[aria-current="true"]', {"app-nav", "pane-item"}),
        "/process-loop": ('[role="tab"][aria-selected="true"]', {"app-nav", "ui-tabs"}),
        "/settings": ('#settings-group-links [aria-current="page"]', {"app-nav", "choice-button"}),
    }
    page = screen_harness.page
    expect = playwright.async_api.expect
    alike: list[tuple[str, str]] = []
    await page.emulate_media(forced_colors="active")
    for path, (ready, parts) in places.items():
        await page.goto(screen_harness.base_url + path)
        await expect(page.locator(ready)).to_have_count(1)
        await expect(page.locator("[data-starting]").filter(visible=True)).to_have_count(0)
        found = await page.evaluate(_CURRENT_ITEMS_SCRIPT, _CURRENT)
        assert parts <= {name for names in found for name in names.split()}, (path, found)
        for index, name in enumerate(found):
            shot = page.locator(f'[data-shot="{index}"]')
            marked = await _shot(shot)
            await page.locator(f'[data-marked="{index}"]').evaluate(_UNMARK_SCRIPT)
            unmarked = await _shot(shot)
            assert marked.size == unmarked.size, (path, name)
            if not PIL.ImageChops.difference(marked, unmarked).getbbox():
                alike.append((path.split("?")[0], name))
    assert not alike
