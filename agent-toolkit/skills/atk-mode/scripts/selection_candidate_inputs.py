from __future__ import annotations

import typing
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence

from agent_toolkit._atk.selection_validation import is_string_list
from selection_readings import Reading, Resolved, Unresolved, agree, all_values


def _dependency_names(value: object, reason: str) -> Reading[tuple[str, ...]]:
    return Resolved(tuple(sorted(set(value)))) if is_string_list(value) else Unresolved(reason)


def source_dependencies(name: str, raw: object, internal: Sequence[str]) -> Reading[tuple[str, ...]]:
    declared = _dependency_names(raw, f"{name}: 元WIのdepends_onをファイル名のリストへ直す")
    if isinstance(declared, Unresolved) or declared.value:
        return declared
    return _dependency_names(list(internal), f"{name}: 候補の先行依存は文字列の列でない")


def _read_field(rows: Sequence[Mapping[str, typing.Any]], name: str, fields: Sequence[str]) -> Reading[dict[str, typing.Any]]:
    normalized = [Resolved({key: row.get(key) for key in fields}) for row in rows]
    return agree(normalized, f"{name}: 重複候補で{'・'.join(fields)}が一致しない")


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
            name: agree(
                [source_dependencies(name, row.get("depends_on", []), row.get("prerequisites", ())) for row in group],
                f"{name}: 重複候補で公開待ちの依存が一致しない",
            )
            for name, group in grouped.items()
        }
        self.priority_basis = {
            name: _read_field(group, name, ("priority", "priority_reason")) for name, group in grouped.items()
        }
        self.priority_order = {
            name: _read_field(group, name, ("type", "state", "priority", "ready")) for name, group in grouped.items()
        }
        self.output_rows = {name: group[0] for name, group in grouped.items() if len(group) == 1}

    def order_facts(self, selected: Collection[str]) -> Reading[dict[str, dict[str, typing.Any]]]:
        fields = all_values({name: self.priority_order[name] for name in selected})
        prerequisites = all_values({name: self.prerequisites[name] for name in selected})
        if isinstance(fields, Unresolved):
            return fields
        if isinstance(prerequisites, Unresolved):
            return prerequisites
        return Resolved({name: {**field, "prerequisites": prerequisites.value[name]} for name, field in fields.value.items()})
