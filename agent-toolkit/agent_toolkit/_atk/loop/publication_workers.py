import dataclasses
import pathlib
from collections.abc import Iterable, Mapping
from typing import Any

from agent_toolkit._atk import publication_mark
from agent_toolkit._atk.loop.supervisor_records import ACTIVE_STATUSES
from agent_toolkit._common import session_registry, task_documents


@dataclasses.dataclass(frozen=True)
class Publisher:
    name: str
    cwd: pathlib.Path | None = None
    prompt: str = ""


def running(rows: Iterable[Mapping[str, Any]]) -> list[Publisher]:
    """ラベルは起動する側が自由に付けるため、公開後の確認の担当を公開中と数える。判定には使わない。
    pyfltr: allow-comment(判断の理由)
    """
    found: list[Publisher] = []
    for row in rows:
        if row.get("status") not in ACTIVE_STATUSES:
            continue
        session = row["session_id"]
        info = session_registry.resolve(session).resume_info
        launch = info.launch_info if info else None
        role = pathlib.Path(launch.task_role).name if launch and launch.task_role else ""
        if role.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX) == "publication":
            cwd = pathlib.Path(info.cwd).resolve() if info and info.cwd else None
        elif (cwd := publication_mark.repository(session)) is None:
            continue
        found.append(Publisher(str(row.get("label") or session), cwd, launch.prompt if launch else ""))
    return found


def covering(publishers: Iterable[Publisher], repo: pathlib.Path) -> list[Publisher]:
    root = repo.resolve()
    return [item for item in publishers if item.cwd is None or item.cwd.is_relative_to(root)]


def holds(publishers: Iterable[Publisher], record: pathlib.Path) -> bool:
    name = "/".join(record.parts[-3:])
    return any(item.cwd is None or name in item.prompt.replace("\\", "/") for item in publishers)
