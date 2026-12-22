"""動いている公開の担当の判定。便の開始と、未公開の変更の知らせが同じ条件を使う。  pyfltr: allow-comment"""

import pathlib
from collections.abc import Iterable, Mapping
from typing import Any

from agent_toolkit._atk.loop.supervisor_records import ACTIVE_STATUSES
from agent_toolkit._common import session_registry, task_documents

_LABELS = ("公開", "publication", "release", "リリース", "定時便")
"""役割の記録がない担当を公開の担当と見分ける名前（オーケストレーターの`release-0300`など）。  pyfltr: allow-comment"""


def running(rows: Iterable[Mapping[str, Any]]) -> list[pathlib.Path | None]:
    """`atk agents list --json`の行のうち、動いている公開の担当の作業場所。名前だけで見分けた担当は`None`とする。

    pyfltr: allow-comment
    """
    found: list[pathlib.Path | None] = []
    for row in rows:
        if row.get("status") not in ACTIVE_STATUSES:
            continue
        info = session_registry.resolve(row["session_id"]).resume_info
        if info and info.launch_info.task_role:
            role = pathlib.Path(info.launch_info.task_role).name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
            if role == "publication":
                found.append(pathlib.Path(info.cwd).resolve() if info.cwd else None)
        elif any(term in str(row.get("label")) for term in _LABELS):
            found.append(None)
    return found


def covers(publishers: Iterable[pathlib.Path | None], repo: pathlib.Path) -> bool:
    """作業場所が分からない担当は、どのリポジトリも公開しうるものとする。  pyfltr: allow-comment"""
    root = repo.resolve()
    return any(place is None or place.is_relative_to(root) for place in publishers)
