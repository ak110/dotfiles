import typing

import playwright.async_api

TOLERANCE = 1.0

_BOUNDING_BOX_SCRIPT = """element => {
  if (!element.getClientRects().length) return null;
  const {x, y, width, height} = element.getBoundingClientRect();
  return {x, y, width, height};
}"""

_BOXES_SCRIPT = """(elements, keyAttribute) => elements.map((element, index) => {
  const rect = element.getBoundingClientRect();
  const style = getComputedStyle(element);
  return {
    contentLeft: rect.left + scrollX + parseFloat(style.paddingLeft) + parseFloat(style.borderLeftWidth),
    key: (keyAttribute && element.getAttribute(keyAttribute)) || `${element.tagName}#${element.id || index}`,
    visible: rect.width > 0 && rect.height > 0,
    left: rect.left + scrollX, top: rect.top + scrollY, width: rect.width, height: rect.height,
  };
})"""


async def measure(locator: playwright.async_api.Locator, script: str, arg: typing.Any = None) -> typing.Any:
    """1つの要素を、画面から外れていない時に測る。

    Playwrightは要素の検索とスクリプトの実行を別の呼び出しで行う。
    その間に画面が要素を作り直すと、外れた要素の大きさは0になるため、検索からやり直す。
    pyfltr: allow-comment(外部制約)
    """
    guarded = f"async (element, arg) => element.isConnected ? [await ({script})(element, arg)] : null"
    while (measured := await locator.evaluate(guarded, arg)) is None:
        pass
    return measured[0]


async def measure_all(locator: playwright.async_api.Locator, script: str, arg: typing.Any = None) -> typing.Any:
    guarded = f"async (elements, arg) => elements.every(item => item.isConnected) ? [await ({script})(elements, arg)] : null"
    while (measured := await locator.evaluate_all(guarded, arg)) is None:
        pass
    return measured[0]


async def measured_box(locator: playwright.async_api.Locator) -> playwright.async_api.FloatRect | None:
    return await measure(locator, _BOUNDING_BOX_SCRIPT)


async def element_boxes(
    locator: playwright.async_api.Locator, *, key_attribute: str | None = None
) -> dict[str, dict[str, typing.Any]]:
    boxes = await measure_all(locator, _BOXES_SCRIPT, key_attribute)
    return {box["key"]: box for box in boxes if box["visible"]}


def assert_unmoved(
    before: dict[str, dict[str, typing.Any]],
    after: dict[str, dict[str, typing.Any]],
    *,
    context: str,
    check_size: bool = True,
) -> None:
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
    assert len(boxes) >= 2, f"{context}: 整列を比べる要素が2つ未満です（{list(boxes)}）"
    first_key, first = next(iter(boxes.items()))
    misaligned = [
        f"{key}: {_rect(box)} {edge}={box[edge]:.1f}（基準 {first_key}: {edge}={first[edge]:.1f}）"
        for key, box in boxes.items()
        if abs(box[edge] - first[edge]) > TOLERANCE or (check_width and abs(box["width"] - first["width"]) > TOLERANCE)
    ]
    assert not misaligned, f"{context}: 左端か幅がそろわない: " + "; ".join(misaligned)


# 行は文字の矩形だけで数える（要素の枠の矩形は文字と上端が違い、同じ行を別の行とみなすため）。
# pyfltr: allow-comment(外部制約)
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
    found = await measure_all(page.locator(".identifier"), _IDENTIFIER_LINES_SCRIPT)
    assert len(found) >= minimum, f"{context}: 識別子が{minimum}件未満です（{[item['text'] for item in found]}）"
    texts = {item["text"] for item in found}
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


def _rect(box: dict[str, typing.Any]) -> str:
    return f"x={box['left']:.1f} y={box['top']:.1f} w={box['width']:.1f} h={box['height']:.1f}"


_EVIDENCE = "記録したコマンドの出力と画面の表示を照らし合わせた。" * 8
SHORT_COLUMN_TABLES = f"""\
| 確かめたこと | 判定 | 観測した根拠と残る範囲 | 扱い |
| --- | --- | --- | --- |
| {"保存した直後に画面を読み直しても、入力した内容が残る。" * 3} | 合格 | {_EVIDENCE} | 対応状況 |

段落

| 番号 | 判定 | 状態 | 担当 | 時期 | 根拠 |
| --- | --- | --- | --- | --- | --- |
| A211 | 合格 | 対応状況 | レーン | 公開後 | {_EVIDENCE} |

段落

| コミット | 要点 | 根拠 |
| --- | --- | --- |
| `dd9e975b` | {_EVIDENCE} | {_EVIDENCE} |

段落

| 試験 | 判断 | 根拠 |
| --- | --- | --- |
| test_tables_on_a_phone_keep_words_together_and_scroll_only_themselves | 再試行 | \
`agent_toolkit/_atk/serve/browser_wi_layout_test.py`{_EVIDENCE} |

段落

| 状態 | 確かめたこと | 判定 | 根拠 | 扱い |
| --- | --- | --- | --- | --- |
| 対応状況 | {_EVIDENCE} | 合格 | {_EVIDENCE} | 修正済み |
"""
SHORT_CELLS = ["合格", "対応状況", "A211", "合格", "対応状況", "レーン", "公開後", "dd9e975b", "再試行"]
SHORT_CELLS += ["対応状況", "合格", "修正済み"]
# 横にスクロールして読む表。短い列は、足りない幅を理由に縦へ割れない。 pyfltr: allow-comment(判断の理由)
LONG_COLUMN_TABLE = "\n".join(
    [
        "| # | 止める操作 | 所在 | 識別 | 案内 | 経緯 | 試験 | 例外 | 担当 | 判定 | 区分 |",
        "|" + " --- |" * 11,
        "| 1 | "
        + " | ".join([f"`agent_toolkit/_hooks/pretooluse/shared_command_checks.py`{_EVIDENCE[:60]}"] * 8)
        + " | 残す | 原文照合 |",
    ]
)


async def short_cell_lines(body: playwright.async_api.Locator) -> list[tuple[str, int]]:
    measured = await measure_all(
        body.locator(".table-scroll td"),
        """cells => cells.filter(cell => cell.textContent.trim().length <= 8).map(cell => {
            const range = document.createRange();
            range.selectNodeContents(cell);
            const rects = [...range.getClientRects()];
            return [cell.textContent.trim(), rects.filter(rect => rect.top >= rects[0].bottom).length + 1];
        })""",
    )
    return [(word, lines) for word, lines in measured if word in [*SHORT_CELLS, "残す", "原文照合"]]
