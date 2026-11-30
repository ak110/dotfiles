import pathlib
import re

from agent_toolkit._common.markdown_headings import parse_headings

REFERENCE = re.compile(r"`([^`]+\.md(?:#[^`]*)?)`")
_LIST_ITEM = re.compile(r"^\s*(?:[-*]|\d+\.)\s+(?P<body>.+)$")
_CONDITION_TAIL = re.compile(r"(?:には|では|は|に)?[、,]?\s*$")


def read_table_rows(text: str) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    columns: dict[str, int] = {}
    for line in text.splitlines():
        if not line.startswith("|"):
            columns = {}
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if "時点または条件" in cells and "全文読む資料" in cells:
            columns = {"condition": cells.index("時点または条件"), "documents": cells.index("全文読む資料")}
        elif columns and not set(cells[0]) <= {"-", ":"}:
            rows.append((cells[columns["condition"]], cells[columns["documents"]]))
    return rows


def read_trigger_rows(text: str) -> list[tuple[str, str]]:
    """読込表の行と、読む時機と資料のパスを1行に書いた箇条を、（条件, 資料）の組で返す。  pyfltr: allow-comment

    箇条は資料のパスを持つ行だけを対象にし、条件は最初の資料のパスより前の文（末尾の助詞と読点を除く）とする。
    資料の欄には箇条の本文全体を返す。
    """
    rows = read_table_rows(text)
    for line in text.splitlines():
        item = _LIST_ITEM.match(line)
        if item is None or line.lstrip().startswith("|"):
            continue
        body = item["body"]
        reference = REFERENCE.search(body)
        if reference is None:
            continue
        rows.append((_CONDITION_TAIL.sub("", body[: reference.start()]), body))
    return rows


def resolve_reference(reference: str, source: pathlib.Path, plugin_root: pathlib.Path) -> pathlib.Path:
    plugin, separator, rest = reference.partition(":")
    if not separator:
        return (source.parent / reference).resolve()
    root = plugin_root if plugin == plugin_root.name else plugin_root.parent / plugin
    rest = rest.lstrip("/")
    return (root / rest if rest.startswith("skills/") else root / "skills" / rest).resolve()


def read_contract(source: pathlib.Path, plugin_root: pathlib.Path, *materials: tuple[str, str]) -> str:
    """入口の読込表の行か読む時機の箇条が指定の条件で資料を指すことを確かめ、入口と資料の全文を返す。  pyfltr: allow-comment

    資料は`agent-toolkit:<スキル>/<相対パス>`の形で指定し、スキルの移動を参照の一括置換だけで追従できるようにする。
    呼出側が検証する判断単位を列挙する。参照先の再帰探索や全規範の連結は行わない。
    節（`#見出し`）を指す参照は資料の全文の経路に数えない。
    """
    text = source.read_text(encoding="utf-8")
    rows = read_trigger_rows(text)
    bodies = [text]
    for material, condition in materials:
        target = resolve_reference(material, source, plugin_root)
        routes = [
            cell
            for row_condition, cell in rows
            if condition in row_condition
            and any(
                "#" not in reference and resolve_reference(reference, source, plugin_root) == target
                for reference in REFERENCE.findall(cell)
            )
        ]
        assert routes, f"条件別の取得経路がない: {source} -> {target}: {condition}"
        body = target.read_text(encoding="utf-8")
        assert body.strip(), target
        bodies.append(body)
    return "\n".join(bodies)


def section_text(path: pathlib.Path, heading: str) -> str:
    text = path.read_text(encoding="utf-8")
    headings = sorted(
        (token.map[0], level, name)
        for level in range(1, 7)
        for token, name in parse_headings(text, level)
        if token.map is not None
    )
    found = [(line, level) for line, level, name in headings if name == heading]
    assert len(found) == 1, f"{path}: 見出し「{heading}」が{len(found)}件ある"
    start, level = found[0]
    end = next((line for line, other, _name in headings if line > start and other <= level), None)
    return "\n".join(text.splitlines()[start + 1 : end])
