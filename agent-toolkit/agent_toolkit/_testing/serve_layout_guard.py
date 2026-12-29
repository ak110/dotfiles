"""`atk serve`の画面で、間隔・配置を部品の外に書いた箇所を見つける。

共有の部品のファイル（`SHARED_PART_FILES`）の部品が間隔と整列を持ち、画面の側では値を書かない規約を機械的に保つ。
間隔を書ける場所は層とファイルの両方で限る。
層だけで判定すると、画面のファイルの層`components`に書いた画面固有の間隔を数えない抜け道になる（工程3の後の実行レビュー01725d27の指摘）。
例外を許す一覧は持たず、違反は部品を使うか部品を広げて解消する。
`uv run --frozen python -m agent_toolkit._testing.serve_layout_guard`で違反を1行ずつ表示する。
pyfltr: allow-comment(判断の理由)
"""

import collections
import collections.abc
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

# 1画面に1つしか置かない画面の骨組み。面と行の余白は、区画（ui-panel）・読む本文（ui-pane-column）・一覧の行（ui-row）・
# 値の表の行（ui-table-row）から選ぶので、ここへは足さない。 pyfltr: allow-comment(判断の理由)
FRAME_PARTS = frozenset(
    {
        "ui-band",
        "ui-column",
        "ui-command-bar",
        "ui-composer",
        "ui-dialog",
        "ui-dialog-body",
        "ui-dialog-close",
        "ui-dialog-footer",
        "ui-dialog-header",
        "ui-grid-table",
        "ui-masthead",
        "ui-page",
        "ui-pane-beside",
        "ui-panes",
        "ui-pinned-status",
        "ui-segmented",
        "ui-sidebar",
        "ui-sidebar-bar",
        "ui-table-grid",
        "ui-tabs",
        "ui-toast",
        "ui-toast-close",
        "ui-toast-item",
        "ui-toast-message",
        "ui-toast-result",
    }
)
_COMPOUND = re.compile(r"(?:[.\[][\w-]+(?:=\"[^\"]*\")?\]?)+")
_VARIANT = re.compile(r"\[data-([\w-]+)(?:=\"([^\"]*)\")?\]")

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


# 見えている名前がないボタンとリンクの、外寸とアイコンの大きさを確かめる。名前を隠して残した文字と、吹き出しは名前とみなさない。
# 高さは、マウスでは隣のボタンと同じ40px、指で押す端末では44pxにする。 pyfltr: allow-comment(判断の理由)
ICON_BUTTONS_SCRIPT = """() => {
  const expected = matchMedia('(any-pointer: coarse)').matches ? '44x44' : '44x40';
  const drawn = node => node.nodeType === 3 ? node.data.trim()
    : node.nodeType === 1 && !node.matches('svg') && node.checkVisibility({visibilityProperty: true})
      && getComputedStyle(node).clipPath === 'none' && [...node.childNodes].some(drawn);
  const captioned = item => {
    const after = getComputedStyle(item, '::after');
    return !['none', 'normal', '""'].includes(after.content) && after.position !== 'absolute';
  };
  return [...document.querySelectorAll('button, a')]
    .filter(item => item.querySelector(':scope > svg') && item.checkVisibility({visibilityProperty: true}))
    .filter(item => ![...item.childNodes].some(drawn) && !captioned(item))
    .map(item => {
      const icon = getComputedStyle(item.querySelector(':scope > svg'));
      return {name: item.getAttribute('aria-label') || item.textContent.trim(), size: `${item.offsetWidth}x${item.offsetHeight}`,
        icon: icon.display === 'none' ? '16px' : icon.inlineSize};
    })
    .filter(({size, icon}) => size !== expected || icon !== '16px')
    .map(({name, size, icon}) => `${name}: ${size}、アイコン${icon}（正しくは${expected}、アイコン16px）`);
}"""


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

# ラベルと欄、欄とその下の補足・エラーの文、見出しと中身のように縦に積む一組と、横に並ぶラベルと欄の間隔が、
# 隣の組までの間隔より狭くない所を返す。
# 見出しのすぐ下に続く組（見出しがその組を含む）、中身がまだない見出しは見ない。
# 上端に留めた通知は、下の内容との間隔が送り位置で変わるため見ない。 pyfltr: allow-comment(判断の理由)
GROUP_GAPS_SCRIPT = """() => {
  const HEADS = 'label, legend, h2, h3, h4, h5, dt';
  const REGION = 'form, section, search, nav, dialog, main';
  const TITLES = 'legend, h1, h2, h3, h4, h5';
  const WHOLE = 'button, select, summary, table, pre, .status-chip';
  const box = item => item.getBoundingClientRect();
  const shown = item => item.checkVisibility({visibilityProperty: true}) && !item.closest('.visually-hidden, svg, .ui-notice[data-pinned]')
    && box(item).width > 1 && box(item).height > 1;
  const visibleItem = item => shown(item) && !item.parentElement.closest(WHOLE)
    && (item.matches(`input, textarea, img, ${WHOLE}`)
      || [...item.childNodes].some(node => node.nodeType === 3 && node.data.trim()));
  const nameOf = item => (item.id ? `#${item.id} ` : '')
    + (item.textContent.trim().replace(/\\s+/g, ' ').slice(0, 24) || item.tagName);
  const precedes = (first, second) => !!(first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING)
    && !first.contains(second);
  const sameColumn = (first, second) => box(first).left < box(second).right && box(second).left < box(first).right;
  const sameRow = (first, second) => box(first).top < box(second).bottom && box(second).top < box(first).bottom;
  const found = [];
  const compare = (part, owner, neighbor, inner, outer) => {
    if (inner >= outer - 0.5) {
      found.push(`${nameOf(part)}: 組の中（${nameOf(owner)}）${inner.toFixed(1)}px、`
        + `隣の組（${nameOf(neighbor)}）${outer.toFixed(1)}px`);
    }
  };
  for (const root of document.querySelectorAll('.screen:not([hidden]) main, .login-panel, dialog[open]')) {
    const items = [...root.querySelectorAll('*')]
      .filter(item => item.closest('dialog, main') === root.closest('dialog, main') && visibleItem(item));
    for (const head of items.filter(item => item.matches(HEADS) && !item.control?.closest('label'))) {
      const body = head.matches('label') ? head.control : items.find(item => precedes(head, item));
      if (head.matches('label') && body && shown(body) && sameRow(head, body) && box(body).left >= box(head).right - 1) {
        const left = items.filter(item => item.matches('input, select, textarea') && precedes(item, head))
          .filter(item => item.closest(REGION) === head.closest(REGION))
          .filter(item => sameRow(item, head) && box(item).right <= box(head).left + 1)
          .reduce((nearest, item) => !nearest || box(item).right > box(nearest).right ? item : nearest, null);
        if (left) compare(head, body, left, box(body).left - box(head).right, box(head).left - box(left).right);
      }
      if (!body || !shown(body) || body.matches(TITLES) || box(body).top < box(head).bottom - 1) continue;
      const notes = (body.getAttribute('aria-describedby') || '').split(/\\s+/);
      const next = head.matches('label')
        && items.find(item => notes.includes(item.id) && precedes(head, item) && precedes(item, body)) || body;
      const text = head.closest('.markdown-body');
      const above = items
        .filter(item => !text || text.contains(item))
        .filter(item => precedes(item, head) && box(item).bottom <= box(head).top + 1 && sameColumn(item, head))
        .reduce((nearest, item) => !nearest || box(item).bottom > box(nearest).bottom ? item : nearest, null);
      if (above && !above.matches(TITLES) && !(above.matches('summary') && above.parentElement.contains(head))) {
        compare(head, next, above, box(next).top - box(head).bottom, box(head).top - box(above).bottom);
      }
    }
    for (const control of items.filter(item => item.matches('input, select, textarea'))) {
      for (const id of (control.getAttribute('aria-describedby') || '').split(/\\s+/).filter(Boolean)) {
        const note = document.getElementById(id);
        if (!note || !shown(note) || box(note).top < box(control).bottom - 1) continue;
        const below = items
          .filter(item => item.matches(`${HEADS}, input, select, textarea`) && precedes(note, item))
          .filter(item => box(item).top >= box(note).bottom - 1 && sameColumn(item, note))
          .reduce((nearest, item) => !nearest || box(item).top < box(nearest).top ? item : nearest, null);
        const joined = items
          .filter(item => precedes(item, note) && box(item).bottom <= box(note).top + 1 && sameColumn(item, note))
          .reduce((nearest, item) => box(item).bottom > box(nearest).bottom ? item : nearest, control);
        if (below) compare(note, joined, below, box(note).top - box(joined).bottom, box(below).top - box(note).bottom);
      }
    }
  }
  return found;
}"""

END_OF_TEST_CHECKS_SCRIPT = f"() => [({DANGER_ROLES_SCRIPT})(), ({GROUP_GAPS_SCRIPT})(), ({ICON_BUTTONS_SCRIPT})()]"

# 組の並び（ui-fields）ごとに、欄の右端と左端の差、組の中（ラベル・欄・文・ボタンの間）と組の間の間隔を返す。
# 欄の直後にない文（awayFromControl）と、組を入れ子にした組どうしの間隔（betweenNested）も返す。
# 組の欄の側に入れた並びは、広い幅では1行になるため、行の右端だけを見る。その外側の組の名前は見出しなので、組の中の間隔に含めない。 pyfltr: allow-comment(判断の理由)
FIELD_GRID_SCRIPT = """section => {
  const frame = section.getBoundingClientRect();
  const round = value => Math.round(value * 10) / 10;
  const box = item => item.getBoundingClientRect();
  const shown = item => item.checkVisibility() && box(item).height > 0;
  const stacked = items => items.slice(1).flatMap((item, index) =>
    box(item).top >= box(items[index]).bottom - 1 ? [round(box(item).top - box(items[index]).bottom)] : []);
  const wide = matchMedia('(width > 48rem)').matches;
  const NOTES = '.ui-result, .settings-row-note';
  const found = {lefts: [], rights: [], inside: [], between: [], betweenNested: [], awayFromControl: []};
  for (const fields of [...section.querySelectorAll('.ui-fields')].filter(shown)) {
    const groups = [...fields.children].filter(shown);
    const nested = groups.some(group => group.querySelector('.ui-fields'));
    found[nested ? 'betweenNested' : 'between'].push(...stacked(groups));
    for (const group of groups) {
      const parts = [...group.children].filter(shown).flatMap(part =>
        part.childElementCount && !part.matches('button, select, label, .ui-fields, ' + NOTES) ? [...part.children].filter(shown) : [part])
        .filter(part => getComputedStyle(part).visibility === 'visible');
      if (!nested) {
        found.inside.push(...stacked(parts));
        found.awayFromControl.push(...parts.filter((part, index) => part.matches(NOTES)
          && !parts[index - 1].matches('input, textarea, select, ' + NOTES)
          && parts.some(other => other.matches('input, textarea, select'))).map(part => part.textContent));
      }
      if (parts.length > 1 && !(wide && (nested || fields.parentElement.matches('.ui-field')))) {
        found.lefts.push(round(box(parts[1]).left - frame.left));
      }
    }
    for (const control of [...fields.querySelectorAll('input, select, textarea')].filter(shown)) {
      const row = control.closest('.ui-fields').parentElement.closest('.ui-field');
      const last = row && [...row.querySelectorAll('input, select, textarea')].at(-1);
      if (!last || last === control || box(control).bottom <= box(last).top) found.rights.push(round(frame.right - box(control).right));
    }
  }
  return Object.fromEntries(Object.entries(found).map(([name, values]) => [name, [...new Set(values)].sort((a, b) => a - b)]));
}"""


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


def _css_rules(text: str) -> collections.abc.Iterator[tuple[str, str]]:
    prelude = ""
    selector = ""
    for token in re.finditer(r"[{}]|[^{}]+", _COMMENT.sub("", text)):
        part = token.group(0)
        if part == "{":
            selector = " ".join(prelude.split(";")[-1].split())
        elif part == "}":
            selector = ""
        else:
            if selector and not selector.startswith("@"):
                yield selector, part
            prelude = part


def _uses(sources: str, attribute: str, value: str) -> int:
    script = "dataset\\." + re.sub(r"-(\w)", lambda match: match.group(1).upper(), attribute)
    if not value:
        return len(re.findall(rf"\bdata-{attribute}(?![\w=-])|\b{script}\s*=(?!=)", sources))
    return len(re.findall(rf"\bdata-{attribute}=\\?\"{value}\\?\"|\b{script}\s*=[^=;]*[\"']{value}[\"']", sources))


def _html_sources(static: pathlib.Path) -> str:
    """画面のHTMLを作る全ファイルの本文を返す。

    サーバーのPythonも、計画や質問の本文に部品のclassを書く。
    pyfltr: allow-comment(判断の理由)
    """
    paths = [path for path in static.iterdir() if path.suffix in {".js", ".html"}]
    paths += [path for path in static.parent.rglob("*.py") if not path.name.endswith("_test.py")]
    return "\n".join(path.read_text(encoding="utf-8") for path in paths)


def undefined_parts(static: pathlib.Path | None = None) -> list[str]:
    static = static or STATIC
    css = "\n".join(_COMMENT.sub("", path.read_text(encoding="utf-8")) for path in static.glob("*.css"))
    used = set(re.findall(r"(?<![\w-])ui-[a-z][\w-]*", _html_sources(static)))
    return sorted(used - set(re.findall(r"\.(ui-[\w-]+)", css)))


def single_use_parts(static: pathlib.Path | None = None) -> list[str]:
    """間隔を持つ部品と変種のうち、使う所が1か所以下で、画面の骨組みではないものを返す。

    宣言が共有のファイルにあるかだけを見ると、1つの画面のための余白を共有のファイルへ足す抜け道が残る。
    pyfltr: allow-comment(判断の理由)
    """
    static = static or STATIC
    sources = _html_sources(static)
    found: set[str] = set()
    for path in static.glob("*.css"):
        if path.name not in SHARED_PART_FILES:
            continue
        for selector, body in _css_rules(path.read_text(encoding="utf-8")):
            if not any(_SPACING.fullmatch(prop) for prop in _DECLARATION.findall(body)):
                continue
            for compound in _COMPOUND.findall(re.sub(r":not\([^()]*\)", "", selector)):
                parts = set(re.findall(r"\.(ui-[\w-]+)", compound))
                if not parts or parts & FRAME_PARTS:
                    continue
                found |= {part for part in parts if len(re.findall(rf"(?<![\w-]){part}(?![\w-])", sources)) < 2}
                found |= {
                    f"{'.'.join(sorted(parts))}[data-{attribute}{f'={value}' if value else ''}]"
                    for attribute, value in _VARIANT.findall(compound)
                    if _uses(sources, attribute, value) < 2
                }
    return sorted(found)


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
    single = single_use_parts()
    for row in single:
        print(f"single-use\t{row}")
    undefined = undefined_parts()
    for row in undefined:
        print(f"undefined\t{row}")
    return 1 if found or single or undefined else 0


if __name__ == "__main__":
    sys.exit(main())
