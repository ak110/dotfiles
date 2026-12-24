"""画面の配置の不変条件（操作前後の不動、同種の入力欄の整列）を実ブラウザーで確かめる補助。  pyfltr: allow-comment

画面ごとの試験は、操作の前後で`element_boxes`を取り、`assert_unmoved`で操作していない要素が動かないことを確かめる。
同じ節の同種の入力欄は`assert_aligned`で左端と幅がそろうことを確かめる。
識別子（`.identifier`）は`assert_identifiers_unbroken`で途中で折れていないことを確かめる。
行頭・行末の括弧と句読点は`assert_no_brackets_at_line_edges`で確かめる。
"""

import typing

import playwright.async_api

# pyfltr: allow-comment 描画の丸めで生じる差を許す幅（CSSピクセル）。
TOLERANCE = 1.0

_BOXES_SCRIPT = """(elements, keyAttribute) => elements.map((element, index) => {
  const rect = element.getBoundingClientRect();
  const style = getComputedStyle(element);
  return {
    contentLeft: rect.left + scrollX + parseFloat(style.paddingLeft) + parseFloat(style.borderLeftWidth),
    key: (keyAttribute && element.getAttribute(keyAttribute)) || `${element.tagName}#${element.id || index}`,
    connected: element.isConnected, visible: rect.width > 0 && rect.height > 0,
    left: rect.left + scrollX, top: rect.top + scrollY, width: rect.width, height: rect.height,
  };
})"""


async def element_boxes(
    locator: playwright.async_api.Locator, *, key_attribute: str | None = None
) -> dict[str, dict[str, typing.Any]]:
    """表示中の要素の文書座標の矩形を、識別子ごとに返す。  pyfltr: allow-comment

    要素の検索と測定は別の呼び出しになる。その間に画面が要素を作り直すと、外れた要素の大きさは0になるため、検索からやり直す。
    """
    boxes = await locator.evaluate_all(_BOXES_SCRIPT, key_attribute)
    while not all(box["connected"] for box in boxes):
        boxes = await locator.evaluate_all(_BOXES_SCRIPT, key_attribute)
    return {box["key"]: box for box in boxes if box["visible"]}


def assert_unmoved(
    before: dict[str, dict[str, typing.Any]],
    after: dict[str, dict[str, typing.Any]],
    *,
    context: str,
    check_size: bool = True,
) -> None:
    """操作の前後で、要素の位置（と大きさ）が変わらず、消えてもいないことを確かめる。  pyfltr: allow-comment"""
    assert before, f"{context}: 比べる要素がありません"
    moved = []
    for key, box in before.items():
        later = after.get(key)
        if later is None:
            moved.append(f"{key}: {_rect(box)} -> 消えた")
            continue
        fields = ("left", "top", "width", "height") if check_size else ("left", "top")
        if any(abs(box[field] - later[field]) > TOLERANCE for field in fields):
            moved.append(f"{key}: {_rect(box)} -> {_rect(later)}")
    assert not moved, f"{context}: 操作していない要素が動いた: " + "; ".join(moved)


def assert_aligned(
    boxes: dict[str, dict[str, typing.Any]], *, context: str, check_width: bool = True, edge: str = "left"
) -> None:
    """同じ並びの同種の要素の左端（と幅）がそろうことを確かめる。  pyfltr: allow-comment

    入力欄は枠の左端（`left`）、文字の始まりは余白の内側の左端（`contentLeft`）で比べる。
    """
    assert len(boxes) >= 2, f"{context}: 整列を比べる要素が2つ未満です（{list(boxes)}）"
    first_key, first = next(iter(boxes.items()))
    misaligned = [
        f"{key}: {_rect(box)} {edge}={box[edge]:.1f}（基準 {first_key}: {edge}={first[edge]:.1f}）"
        for key, box in boxes.items()
        if abs(box[edge] - first[edge]) > TOLERANCE or (check_width and abs(box["width"] - first["width"]) > TOLERANCE)
    ]
    assert not misaligned, f"{context}: 左端か幅がそろわない: " + "; ".join(misaligned)


# pyfltr: allow-comment 行は文字の矩形だけで数える（要素の枠の矩形は文字と上端が違い、同じ行を別の行と数えるため）。
_IDENTIFIER_LINES_SCRIPT = """elements => elements.filter(element => element.checkVisibility()).map(element => {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  const rects = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const range = document.createRange();
    range.selectNodeContents(node);
    rects.push(...range.getClientRects());
  }
  const tops = rects.filter(rect => rect.width > 0).map(rect => rect.top).sort((a, b) => a - b);
  const lines = tops.filter((top, index) => index === 0 || top - tops[index - 1] > 2).length;
  let block = element.parentElement;
  while (block && ["inline", "contents"].includes(getComputedStyle(block).display)) block = block.parentElement;
  const style = getComputedStyle(block);
  const available = block.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  return {text: element.textContent, lines, width: element.getBoundingClientRect().width, available};
})"""


async def assert_identifiers_unbroken(
    page: playwright.async_api.Page, *, context: str, required: typing.Iterable[str] = (), minimum: int = 0
) -> None:
    """表示中の識別子が、行に収まる長さなら1行のまま（途中で折れていない）ことを確かめる。  pyfltr: allow-comment

    `required`は識別子として描かれるべき文字列で、識別子の部品を通らずに描いたときに失敗させる。
    """
    found = await page.locator(".identifier").evaluate_all(_IDENTIFIER_LINES_SCRIPT)
    assert len(found) >= minimum, f"{context}: 識別子が{minimum}件未満です（{[item['text'] for item in found]}）"
    texts = {item["text"] for item in found}
    # pyfltr: allow-comment 英数字を含まない記号だけの連なりを識別子にすると、記号だけが行頭に送られる。
    symbols = sorted(text for text in texts if not any(char.isalnum() for char in text))
    assert not symbols, f"{context}: 英数字を含まない識別子がある: {symbols}"
    missing = [text for text in required if text not in texts]
    assert not missing, f"{context}: 識別子として描かれていない: {missing}（識別子: {sorted(texts)}）"
    broken = [
        f"{item['text']!r}: {item['lines']}行（幅{item['width']:.1f}、使える幅{item['available']:.1f}）"
        for item in found
        if item["lines"] > 1 and item["width"] < item["available"] - TOLERANCE
    ]
    assert not broken, f"{context}: 識別子が途中で折れた: " + "; ".join(broken)


# pyfltr: allow-comment 要素の文字を1文字ずつ測り、表示の行ごとの最初と最後の文字を返す。
_LINE_EDGES_SCRIPT = """element => {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  const lines = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    for (let index = 0; index < node.data.length; index += 1) {
      const range = document.createRange();
      range.setStart(node, index);
      range.setEnd(node, index + 1);
      const rect = [...range.getClientRects()].find(item => item.width > 0);
      if (!rect || !node.data[index].trim()) continue;
      const line = lines.find(item => Math.abs(item.top - rect.top) <= 2);
      if (line) line.text += node.data[index];
      else lines.push({top: rect.top, text: node.data[index]});
    }
  }
  return lines.sort((a, b) => a.top - b.top).map(line => line.text);
}"""

_LINE_START_FORBIDDEN = "）」』】〕］｝〉》、。，．：；！？"
_LINE_END_FORBIDDEN = "（「『【〔［｛〈《"


async def assert_no_brackets_at_line_edges(locator: playwright.async_api.Locator, *, context: str) -> list[str]:
    """表示の行頭に閉じ括弧・句読点、行末に開き括弧が残らないことを確かめ、行の文字を返す。  pyfltr: allow-comment"""
    lines: list[str] = await locator.evaluate(_LINE_EDGES_SCRIPT)
    broken = [line for line in lines if line[0] in _LINE_START_FORBIDDEN or line[-1] in _LINE_END_FORBIDDEN]
    assert not broken, f"{context}: 行頭か行末に括弧・句読点が残った: {broken}（行: {lines}）"
    return lines


def _rect(box: dict[str, typing.Any]) -> str:
    return f"x={box['left']:.1f} y={box['top']:.1f} w={box['width']:.1f} h={box['height']:.1f}"
