"""`atk serve`の画面で、間隔・配置を部品の外に書いた箇所を見つける。 pyfltr: allow-comment

共有の部品のファイル（`SHARED_PART_FILES`）の部品が間隔と整列を持ち、画面の側では値を書かない規約を機械的に保つ。
間隔を書ける場所は層とファイルの両方で限る。
層だけで判定すると、画面のファイルの層`components`に書いた画面固有の間隔を数えない抜け道になる（工程3の後の実行レビュー01725d27の指摘）。
例外を許す一覧は持たず、違反は部品を使うか部品を広げて解消する。
`uv run --frozen python -m agent_toolkit._testing.serve_layout_guard`で違反を1行ずつ表示する。
"""

import collections
import pathlib
import re
import sys

STATIC = pathlib.Path(__file__).parents[1] / "_atk" / "serve" / "static"
SPACING_LAYERS = frozenset({"reset", "tokens", "base", "primitives", "components"})
# 間隔を書ける共有の部品のファイル。画面のファイルは層によらず間隔を書かず、部品を選んで並べる。 pyfltr: allow-comment
SHARED_PART_FILES = frozenset({"app.css", "app_ui.css", "app_ui_parts.css", "app_markdown.css", "app_events.css"})
_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_SPACING = re.compile(r"(?:margin|padding|gap|row-gap|column-gap)(?:-[a-z-]+)?")
_PLACEMENT = re.compile(
    r"(?:margin|padding|gap|row-gap|column-gap|inset|grid|flex|justify|align|place)(?:-[a-z-]+)?|"
    r"position|top|right|bottom|left|display|order|float|"
    r"(?:min-|max-)?(?:width|height|inline-size|block-size)"
)
_ID = re.compile(r"#[A-Za-z_][\w-]*")
_DECLARATION = re.compile(r"([a-z-]+)\s*:")
_JS_STYLE = re.compile(r"\.style\b(?!Sheets)|setAttribute\(\s*[\"']style[\"']|\bstyle\s*=\s*\\?[\"']")
_HTML_STYLE = re.compile(r"\sstyle\s*=")
# 層の外へ規則を足しうる書き方（style要素、規則の挿入、構築したスタイルシート）。 pyfltr: allow-comment
_STYLESHEET = re.compile(r"<style\b|createElement\(\s*[\"']style[\"']|\binsertRule\b|adoptedStyleSheets|new\s+CSSStyleSheet")

# 実ブラウザーで、文書の全てのスタイルシート（style要素を含む）の最上位で層の外にある規則を返す。 pyfltr: allow-comment
UNLAYERED_RULES_SCRIPT = """() => [...document.styleSheets].flatMap(sheet => [...sheet.cssRules])
  .filter(rule => !(rule instanceof CSSLayerBlockRule || rule instanceof CSSLayerStatementRule))
  .map(rule => rule.cssText.slice(0, 120))"""


# 引数の要素の中で表示中の操作群（`ui-actions`）ごとに、入れ子の群を畳んだ操作の並びと間隔を測る。 pyfltr: allow-comment
# 結果は群ごとの{labels, gaps, tops}。gapsは同じ行で隣り合う操作の間隔（px）。 pyfltr: allow-comment
ACTION_GAPS_SCRIPT = """root => [...root.querySelectorAll('.ui-actions:not(.ui-actions > .ui-actions)')]
  .filter(group => group.getClientRects().length)
  .map(group => {
    const items = [...group.querySelectorAll(':scope > :not(.ui-actions), :scope > .ui-actions > *')]
      .filter(item => item.getClientRects().length)
      .sort((a, b) => a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1);
    const rects = items.map(item => item.getBoundingClientRect());
    return {
      labels: items.map(item => item.getAttribute('aria-label') || item.textContent.trim()),
      gaps: rects.slice(1).flatMap((rect, index) =>
        Math.abs(rect.top - rects[index].top) < 1 ? [Math.round((rect.left - rects[index].right) * 100) / 100] : []),
      tops: rects.map(rect => Math.round(rect.top * 100) / 100),
    };
  })"""


def _css_violations(name: str, text: str) -> list[tuple[str, ...]]:
    """CSSの宣言のうち、層の外か画面の層の間隔と、IDセレクターでの配置を返す。 pyfltr: allow-comment"""
    found: list[tuple[str, ...]] = []
    stack: list[str] = []
    prelude = ""
    for token in re.finditer(r"[{}]|[^{}]+", _COMMENT.sub("", text)):
        part = token.group(0)
        if part == "{":
            stack.append(" ".join(prelude.split(";")[-1].split()))
            prelude = ""
            continue
        if part == "}":
            stack.pop()
            prelude = ""
            continue
        prelude = part
        if not stack or stack[-1].startswith("@"):
            continue
        selector = stack[-1]
        layers = [match.group(1) for item in stack if (match := re.fullmatch(r"@layer\s+([\w-]+)", item))]
        layer = layers[0] if layers else "(なし)"
        conditions = " ".join(item for item in stack[:-1] if not item.startswith("@layer"))
        place = f"{conditions} {selector}".strip()
        for prop in _DECLARATION.findall(part):
            if prop.startswith("--"):
                continue
            if _SPACING.fullmatch(prop) and (layer not in SPACING_LAYERS or name not in SHARED_PART_FILES):
                found.append(("spacing", name, layer, place, prop))
            if _PLACEMENT.fullmatch(prop) and _ID.search(selector):
                found.append(("id-placement", name, layer, place, prop))
    return found


def _script_violations(name: str, text: str) -> list[tuple[str, ...]]:
    """JSでstyleを直接操作する行と、HTMLのstyle属性を返す。 pyfltr: allow-comment"""
    pattern = _HTML_STYLE if name.endswith(".html") else _JS_STYLE
    found = [("style", name, " ".join(line.split())) for line in text.splitlines() if pattern.search(line)]
    return found + [("stylesheet", name, " ".join(line.split())) for line in text.splitlines() if _STYLESHEET.search(line)]


def unlayered_rules(css: str) -> list[str]:
    """CSSの最上位で層（`@layer`の区画）に入っていない規則の前置き（選択子かat規則）を返す。 pyfltr: allow-comment"""
    found: list[str] = []
    depth = 0
    prelude = ""
    for token in re.finditer(r"[{}]|[^{}]+", _COMMENT.sub("", css)):
        part = token.group(0)
        if part == "{":
            head = " ".join(prelude.split(";")[-1].split())
            if depth == 0 and not re.fullmatch(r"@layer\s+[\w-]+", head):
                found.append(head)
            depth += 1
            prelude = ""
        elif part == "}":
            depth -= 1
            prelude = ""
        else:
            prelude = part
            if depth == 0:
                statements = [" ".join(item.split()) for item in part.split(";")[:-1]]
                found += [item for item in statements if item and not item.startswith("@layer ")]
    return found


def violations(static: pathlib.Path | None = None) -> collections.Counter[str]:
    """静的資産の違反を1行ずつの文字列で数える。CSSは同じ場所の属性を1行へまとめる。 pyfltr: allow-comment"""
    static = static or STATIC
    css: dict[tuple[str, ...], set[str]] = collections.defaultdict(set)
    found: collections.Counter[str] = collections.Counter()
    for path in sorted(static.iterdir()):
        text = path.read_text(encoding="utf-8") if path.suffix in {".css", ".js", ".html"} else ""
        if path.suffix == ".css":
            for kind, name, layer, place, prop in _css_violations(path.name, text):
                css[name, layer, place].add(f"{kind}:{prop}")
        elif text:
            found.update("\t".join(row) for row in _script_violations(path.name, text))
    found.update("\t".join(("css", *key, ",".join(sorted(props)))) for key, props in css.items())
    return found


def declared_layers(static: pathlib.Path | None = None) -> tuple[str, ...]:
    """`app.css`の先頭で宣言した層の順序を返す。 pyfltr: allow-comment"""
    text = _COMMENT.sub("", ((static or STATIC) / "app.css").read_text(encoding="utf-8"))
    match = re.search(r"@layer\s+([\w\s,-]+);", text)
    return tuple(name.strip() for name in match.group(1).split(",")) if match else ()


def used_layers(static: pathlib.Path | None = None) -> dict[str, set[str]]:
    """静的資産のCSSとJSが規則を入れる層ごとに、使うファイルの名前を返す。 pyfltr: allow-comment"""
    found: dict[str, set[str]] = collections.defaultdict(set)
    for path in sorted((static or STATIC).iterdir()):
        if path.suffix in {".css", ".js"}:
            for layer in re.findall(r"@layer\s+([\w-]+)\s*\{", _COMMENT.sub("", path.read_text(encoding="utf-8"))):
                found[layer].add(path.name)
    return dict(found)


def main() -> int:
    found = violations()
    for row in sorted(found.elements()):
        print(row)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
