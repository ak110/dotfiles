import playwright.async_api
import pytest

from agent_toolkit._atk.serve import assets
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401
from agent_toolkit._testing.serve_support import _module_body

pytestmark = [pytest.mark.browser]

_BODY = """
<input id="elsewhere">
<div id="list"></div>
<button id="fallback">戻り先</button>
"""

_LIST = """
const list = document.getElementById("list");
const fallback = document.getElementById("fallback");
const row = key => {
  const node = document.createElement("div");
  node.innerHTML = `<a href="#${key}">開く</a><button aria-label="消す">消す</button>`;
  return node;
};
const draw = (keys, {reuse = false} = {}) =>
  renderList(list, keys, key => key, (key, existing) => reuse && existing || row(key), {whenEmpty: () => fallback});
const control = (key, tag) => list.querySelector(`[data-key="${key}"] ${tag}`);
const focused = () => {
  const node = document.activeElement;
  return node.closest("[data-key]") ? `${node.closest("[data-key]").dataset.key}:${node.localName}` : node.id || node.localName;
};
"""


def _render_list_source() -> str:
    source = assets.SCRIPTS["common.js"]
    start = source.index("export function renderList(")
    end = source.index("\n}\n", source.index("export function placeNodes(")) + 3
    return source[start:end].replace("export function", "function")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ('draw(["a", "b", "c"]); control("c", "button").focus(); draw(["c", "a", "b"], {reuse: true});', "c:button"),
        ('draw(["a", "b", "c"]); control("b", "button").focus(); draw(["a", "b", "c"]);', "b:button"),
        ('draw(["a", "b", "c"]); control("b", "button").focus(); draw(["a", "c"]);', "c:a"),
        ('draw(["a", "b", "c"]); control("c", "a").focus(); draw(["a", "b"]);', "b:a"),
        ('draw(["a"]); control("a", "a").focus(); draw([]);', "fallback"),
        ('draw(["a", "b"]); document.getElementById("elsewhere").focus(); draw(["b"]);', "elsewhere"),
        (
            'draw(["a", "b"]); control("a", "a").focus(); const restore = holdFocus(list, {fallback: () => fallback});'
            'document.getElementById("elsewhere").focus(); list.replaceChildren(); restore();',
            "elsewhere",
        ),
        (
            'draw(["a", "b"]); const pressed = control("a", "button"); pressed.focus();'
            "const restore = holdFocus(list, {items: childItems(list), fallback: item => firstControl(item)});"
            "pressed.hidden = true; restore();",
            "a:a",
        ),
        (
            'draw(["a", "b"]); const pressed = control("a", "button"); pressed.focus();'
            "const restore = holdFocus(list, {items: childItems(list), fallback: item => firstControl(item)});"
            'pressed.style.visibility = "hidden"; restore();',
            "a:a",
        ),
        (
            'draw(["a", "b", "c"]); const records = new Map('
            '["c", "b", "a"].map(key => [key, list.querySelector(`[data-key="${key}"]`)]));'
            'control("b", "a").focus();'
            "const restore = holdFocus(list, {items: recordItems(records, node => node), fallback: (_item, near) => near()});"
            'records.get("b").remove(); records.delete("b"); restore();',
            "c:a",
        ),
    ],
    ids=[
        "moved",
        "recreated",
        "removed",
        "removed-last",
        "emptied",
        "outside",
        "left-while-drawing",
        "hidden",
        "invisible",
        "removed-record",
    ],
)
async def test_focus_stays_with_the_same_operation(browser: playwright.async_api.Browser, scenario: str, expected: str) -> None:
    context = await browser.new_context()
    page = await context.new_page()
    await page.set_content(_BODY)
    source = _module_body(assets.SCRIPTS["focus_keeper.js"]) + _render_list_source() + _LIST
    assert await page.evaluate(f"() => {{ {source}\n{scenario}\nreturn focused(); }}") == expected


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("before", "after"),
    [("abc", "bc"), ("bc", "abc"), ("abc", "cab"), ("abc", "bca"), ("abcd", "bd")],
    ids=["removed-before", "added-before", "last-to-first", "first-to-last", "removed-around"],
)
async def test_list_keeps_text_selected_in_a_row_that_stays_in_order(
    browser: playwright.async_api.Browser, before: str, after: str
) -> None:
    context = await browser.new_context()
    page = await context.new_page()
    await page.set_content(_BODY)
    source = _module_body(assets.SCRIPTS["focus_keeper.js"]) + _render_list_source() + _LIST
    shown = await page.evaluate(
        f"""([before, after]) => {{ {source}
        draw([...before], {{reuse: true}});
        getSelection().selectAllChildren(control("b", "a"));
        draw([...after], {{reuse: true}});
        return [getSelection().toString(), [...list.children].map(node => node.dataset.key).join("")]; }}""",
        [before, after],
    )
    assert shown == ["開く", after]
