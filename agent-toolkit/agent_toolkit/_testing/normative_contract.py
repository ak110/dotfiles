import pathlib
import re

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
