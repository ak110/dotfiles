from __future__ import annotations

import re
from pathlib import Path

from agent_toolkit._plan import bundle_kinds as _bundle_kinds

_SECTION_RE = re.compile(r"^## 行([1-9][0-9]*)[ \t]*$", re.MULTILINE)


def section_heading(row_id: int) -> str:
    return f"## 行{row_id}"


def record_path(table: Path) -> Path:
    absolute = table.absolute()
    return absolute.with_name(_bundle_kinds.sibling_name(absolute.name, _bundle_kinds.SIMILAR_REVIEW))


def recorded_rows(table: Path) -> frozenset[int]:
    path = record_path(table)
    if not path.is_file():
        return frozenset()
    return frozenset(int(match[1]) for match in _SECTION_RE.finditer(path.read_text(encoding="utf-8")))
