from __future__ import annotations

import sys
from collections.abc import Iterable
from pathlib import Path
from typing import TypedDict

from agent_toolkit._atk.wi import archive, constants, formatters, frontmatter, layout, origins
from agent_toolkit._common import wi_archive
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_layout import DATED_NAME


class Origin(TypedDict):
    filename: str
    title: str


def read(notes: Path, names: Iterable[str]) -> list[Origin]:
    """この場所の記録で読めないWIは、題名を空にして名前だけを返す。押せば、読めない理由が子ダイアログに出る。
    pyfltr: allow-comment(判断の理由)
    """
    titles: dict[str, str] = {}

    def load(batch: list[str]) -> dict[str, origins.Node]:
        nodes = {}
        for name in batch:
            try:
                text = _local_text(notes, name)
            except OSError, UnicodeError, ActionableError:
                nodes[name] = origins.Node(True, [])
                continue
            data, _ = frontmatter.parse_frontmatter(text) or ({}, "")
            titles[name] = formatters.body_summary(text, sys.maxsize).lstrip("#").strip()
            nodes[name] = origins.Node(
                constants.normalized_wi_type(data.get("type")) != constants.WI_TYPE_UWI, origins.parents(data)
            )
        return nodes

    traced = origins.trace(names, load)
    roots = dict.fromkeys(root for found in traced.values() for root in found)
    return [{"filename": name, "title": titles.get(name, "")} for name in roots]


def _local_text(notes: Path, name: str) -> str:
    if not DATED_NAME.fullmatch(name):
        raise FileNotFoundError(name)
    path = layout.unique_dated_entry_path(notes, name)
    if path:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            # 探した直後にGitの履歴へ移された時も台帳から読む。 pyfltr: allow-comment(判断の理由)
            pass
    records = wi_archive.records(notes, [name])
    if name not in records:
        raise FileNotFoundError(name)
    return archive.bodies(notes, records, local_only=True)[name]
