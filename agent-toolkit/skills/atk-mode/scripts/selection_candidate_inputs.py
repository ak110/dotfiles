from __future__ import annotations

import typing
from collections import defaultdict
from collections.abc import Sequence

from agent_toolkit._atk.selection_validation import is_string_list
from selection_readings import Possibilities, Reading, Resolved, Unresolved, agree


def _dependency_names(value: object, reason: str) -> Reading[tuple[str, ...]]:
    if isinstance(value, tuple):
        value = list(value)
    return Resolved(tuple(sorted(set(value)))) if is_string_list(value) else Unresolved(reason)


def source_dependencies(name: str, raw: object, internal: object) -> Reading[tuple[str, ...]]:
    if not is_string_list(raw):
        return Unresolved(f"{name}: 元WIのdepends_onをファイル名のリストへ直す")
    source = raw if raw else internal
    return _dependency_names(source, f"{name}: 候補の先行依存は文字列の列でない")


class CandidateInputs:
    def __init__(self, rows: Sequence[dict[str, typing.Any]]) -> None:
        grouped: dict[str, list[dict[str, typing.Any]]] = defaultdict(list)
        for row in rows:
            grouped[row["filename"]].append(row)
        self.names = set(grouped)
        self.has_duplicates = len(grouped) != len(rows)
        self.prerequisites = {
            name: agree(
                [_dependency_names(row.get("prerequisites", []), f"{name}: 候補の先行依存は文字列の列でない") for row in group],
                f"{name}: 重複候補で先行依存が一致しない",
            )
            for name, group in grouped.items()
        }
        self.wait_sources = {
            name: Possibilities(
                tuple(source_dependencies(name, row.get("depends_on", []), row.get("prerequisites", ())) for row in group),
                f"{name}: 重複候補で公開待ちの依存が一致しない",
            )
            for name, group in grouped.items()
        }
        self.output_rows = {name: group[0] for name, group in grouped.items() if len(group) == 1}
