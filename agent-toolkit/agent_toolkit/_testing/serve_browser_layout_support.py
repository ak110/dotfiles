"""画面の配置の不変条件（操作前後の不動、同種の入力欄の整列）を実ブラウザーで確かめる補助。  pyfltr: allow-comment

画面ごとの試験は、操作の前後で`element_boxes`を取り、`assert_unmoved`で操作していない要素が動かないことを確かめる。
同じ節の同種の入力欄は`assert_aligned`で左端と幅がそろうことを確かめる。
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
    visible: rect.width > 0 && rect.height > 0,
    left: rect.left + scrollX, top: rect.top + scrollY, width: rect.width, height: rect.height,
  };
})"""


async def element_boxes(
    locator: playwright.async_api.Locator, *, key_attribute: str | None = None
) -> dict[str, dict[str, typing.Any]]:
    """表示中の要素の文書座標の矩形を、識別子ごとに返す。  pyfltr: allow-comment"""
    boxes = await locator.evaluate_all(_BOXES_SCRIPT, key_attribute)
    return {box["key"]: box for box in boxes if box["visible"]}


def assert_unmoved(
    before: dict[str, dict[str, typing.Any]],
    after: dict[str, dict[str, typing.Any]],
    *,
    context: str,
    check_size: bool = True,
    may_disappear: typing.Iterable[str] = (),
) -> None:
    """操作の前後で、要素の位置（と大きさ）が変わらず、消えてもいないことを確かめる。  pyfltr: allow-comment

    操作で消えるのが仕様の要素は、識別子を`may_disappear`に挙げて比較から外す。
    """
    assert before, f"{context}: 比べる要素がありません"
    allowed = set(may_disappear)
    moved = []
    for key, box in before.items():
        later = after.get(key)
        if later is None:
            if key not in allowed:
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


def _rect(box: dict[str, typing.Any]) -> str:
    return f"x={box['left']:.1f} y={box['top']:.1f} w={box['width']:.1f} h={box['height']:.1f}"
