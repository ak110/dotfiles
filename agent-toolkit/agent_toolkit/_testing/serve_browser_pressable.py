import asyncio
import typing

import playwright.async_api

from agent_toolkit._testing.serve_browser_layout_support import measure

PHONE = playwright.async_api.ViewportSize(width=390, height=844)
_SIZES = (PHONE, playwright.async_api.ViewportSize(width=1280, height=800))

# 0.55は、押せない状態のボタン（app_ui.css）と読み込みが終わるまでのボタン（app.css）が使う最も薄い表示。
# 使う人が自分で送れない向き（横と、overflow: hiddenの縦）へ送って初めて見える位置は、画面の外とみなす。
# pyfltr: allow-comment(判断の理由)
_PROBLEM_SCRIPT = """element => {
  if (!element.checkVisibility({visibilityProperty: true})) return '消えている';
  const ancestors = [];
  for (let node = element; node; node = node.parentElement) ancestors.push(node);
  const opacity = ancestors.reduce((value, node) => value * parseFloat(getComputedStyle(node).opacity), 1);
  if (opacity < 0.5) return `透明になっている（不透明度${opacity}）`;
  const scrolled = ancestors.slice(1).map(node => ({node, left: node.scrollLeft, top: node.scrollTop}));
  element.scrollIntoView({behavior: 'instant', block: 'center', inline: 'nearest'});
  try {
    for (const {node, left, top} of scrolled) {
      const clipped = node !== document.scrollingElement && ['hidden', 'clip'].includes(getComputedStyle(node).overflowY);
      if (Math.abs(node.scrollLeft - left) > 1 || (clipped && Math.abs(node.scrollTop - top) > 1)) return '画面の外にある';
    }
    const rect = element.getBoundingClientRect();
    if (rect.width < 1 || rect.height < 1) return '大きさがない';
    const outside = rect.left < -1 || rect.top < -1 || rect.right > innerWidth + 1 || rect.bottom > innerHeight + 1;
    if (outside) return '画面の外にある';
    for (const ratio of [0.25, 0.5, 0.75]) {
      const hit = document.elementFromPoint(rect.left + rect.width * ratio, rect.top + rect.height / 2);
      if (!element.contains(hit)) return `ほかの物に隠れている（${hit?.id || hit?.className || hit?.tagName}）`;
    }
    return '';
  } finally {
    for (const {node, left, top} of scrolled) node.scrollTo({behavior: 'instant', left, top});
  }
}"""


async def assert_shown_and_pressable(action: playwright.async_api.Locator, name: str, *, timeout: float = 15.0) -> None:
    """使う人が、その操作をPCとスマートフォンの幅で、見て押せることを確かめる。

    Playwrightの`to_be_visible`と`click`は透明な要素も見えるとみなし、`click`は使う人が送れない位置へも画面を送って押す。
    pyfltr: allow-comment(外部制約)
    """
    await action.wait_for(state="attached")
    for size in _SIZES:
        await action.page.set_viewport_size(size)
        problem: typing.Any = None
        try:
            async with asyncio.timeout(timeout):
                while problem := await measure(action, _PROBLEM_SCRIPT):
                    await asyncio.sleep(0.05)
        except TimeoutError:
            raise AssertionError(f"主な操作「{name}」が、幅{size['width']}pxで見えないか押せない: {problem}") from None
