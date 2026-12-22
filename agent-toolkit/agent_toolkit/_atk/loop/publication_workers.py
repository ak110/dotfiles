"""動いている公開の担当の判定。便の開始と、未公開の変更の知らせが同じ条件を使う。  pyfltr: allow-comment"""

import dataclasses
import pathlib
from collections.abc import Iterable, Mapping
from typing import Any

from agent_toolkit._atk.loop.supervisor_records import ACTIVE_STATUSES
from agent_toolkit._common import session_registry, task_documents

_LABELS = ("公開", "publication", "release", "リリース", "定時便")
"""役割の記録がない担当を公開の担当と見分ける名前（オーケストレーターの`release-0300`など）。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Publisher:
    cwd: pathlib.Path | None = None
    """名前だけで見分けた担当は、作業場所が分からないので`None`とする。  pyfltr: allow-comment"""
    prompt: str = ""


def running(rows: Iterable[Mapping[str, Any]]) -> list[Publisher]:
    """`atk agents list --json`の行のうち、動いている公開の担当。  pyfltr: allow-comment"""
    found: list[Publisher] = []
    for row in rows:
        if row.get("status") not in ACTIVE_STATUSES:
            continue
        info = session_registry.resolve(row["session_id"]).resume_info
        if info and info.launch_info.task_role:
            role = pathlib.Path(info.launch_info.task_role).name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
            if role == "publication":
                cwd = pathlib.Path(info.cwd).resolve() if info.cwd else None
                found.append(Publisher(cwd, info.launch_info.prompt))
        elif any(term in str(row.get("label")) for term in _LABELS):
            found.append(Publisher())
    return found


def covers(publishers: Iterable[Publisher], repo: pathlib.Path) -> bool:
    """作業場所が分からない担当は、どのリポジトリも公開しうるものとする。  pyfltr: allow-comment"""
    root = repo.resolve()
    return any(item.cwd is None or item.cwd.is_relative_to(root) for item in publishers)


def holds(publishers: Iterable[Publisher], record: pathlib.Path) -> bool:
    """公開の記録（`publications/<名前>/pending.md`）を、起動の`引き継ぎ記録先`で受け取った担当が動いているか。

    記録には対象のリポジトリの欄がないため、記録そのものを渡されたかで見分ける。  pyfltr: allow-comment
    """
    name = "/".join(record.parts[-3:])
    return any(item.cwd is None or name in item.prompt.replace("\\", "/") for item in publishers)
