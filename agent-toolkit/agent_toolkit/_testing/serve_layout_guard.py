"""`atk serve`の画面で、間隔・配置を部品の外に書いた箇所を見つける。

共有の部品のファイル（`SHARED_PART_FILES`）の部品が間隔と整列を持ち、画面の側では値を書かない規約を機械的に保つ。
間隔を書ける場所は層とファイルの両方で限る。
層だけで判定すると、画面のファイルの層`components`に書いた画面固有の間隔を数えない抜け道になる（工程3の後の実行レビュー01725d27の指摘）。
例外を許す一覧は持たず、違反は部品を使うか部品を広げて解消する。
`uv run --frozen python -m agent_toolkit._testing.serve_layout_guard`で違反を1行ずつ表示する。
pyfltr: allow-comment(判断の理由)
"""

import collections
import pathlib
import re
import sys

STATIC = pathlib.Path(__file__).parents[1] / "_atk" / "serve" / "static"
SPACING_LAYERS = frozenset({"reset", "tokens", "base", "primitives", "components"})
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
_STYLESHEET = re.compile(r"<style\b|createElement\(\s*[\"']style[\"']|\binsertRule\b|adoptedStyleSheets|new\s+CSSStyleSheet")

UNLAYERED_RULES_SCRIPT = """() => [...document.styleSheets].flatMap(sheet => [...sheet.cssRules])
  .filter(rule => !(rule instanceof CSSLayerBlockRule || rule instanceof CSSLayerStatementRule))
  .map(rule => rule.cssText.slice(0, 120))"""


# 取り消せない操作は名前で見分ける。回答の選択肢はWIの本文の文字がそのまま名前になり、タブは画面を選ぶだけなので除く。
# 一覧の行のように独自の部品を持つボタンも、中身がデータなので見ない。 pyfltr: allow-comment(判断の理由)
DANGER_ROLES_SCRIPT = """() => [...document.querySelectorAll('button')]
  .filter(button => !button.closest('#answer-choices') && button.getAttribute('role') !== 'tab')
  .filter(button => !button.className || /(^|\\s)button-/.test(button.className))
  .map(button => ({label: button.textContent.trim() || button.getAttribute('aria-label') || '', part: button.className}))
  .filter(({label, part}) => /削除|破棄|消去|停止|止め|置き換える|全解除|^解除/.test(label))
  .filter(({part}) => !/(^|\\s)button-danger(-confirm)?(\\s|$)/.test(part))
  .map(({label, part}) => `${label}: ${part || '部品なし'}`)"""

# 共用の確認ダイアログのボタンは、次の確認か画面の移動で書き換わるので、開いた時にも見る。 pyfltr: allow-comment(判断の理由)
DANGER_ROLES_ON_DIALOG_SCRIPT = f"""new MutationObserver(() => {{
  const misused = ({DANGER_ROLES_SCRIPT})();
  if (misused.length) window.reportMisusedDangerRoles(misused);
}}).observe(document, {{subtree: true, attributeFilter: ['open']}});"""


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
    pattern = _HTML_STYLE if name.endswith(".html") else _JS_STYLE
    found = [("style", name, " ".join(line.split())) for line in text.splitlines() if pattern.search(line)]
    return found + [("stylesheet", name, " ".join(line.split())) for line in text.splitlines() if _STYLESHEET.search(line)]


def unlayered_rules(css: str) -> list[str]:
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
    text = _COMMENT.sub("", ((static or STATIC) / "app.css").read_text(encoding="utf-8"))
    match = re.search(r"@layer\s+([\w\s,-]+);", text)
    return tuple(name.strip() for name in match.group(1).split(",")) if match else ()


def used_layers(static: pathlib.Path | None = None) -> dict[str, set[str]]:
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
