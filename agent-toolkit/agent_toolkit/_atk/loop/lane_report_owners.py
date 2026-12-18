"""前回のWIの処置を終えたレーンの、再統合準備報告の所属を確かめる。pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

from agent_toolkit._atk import lane_report
from agent_toolkit._common import session_launchers, session_registry, task_documents
from agent_toolkit._common.session_registry_records import recorded_owner_root
from agent_toolkit._common.session_registry_state import released_source


def delivered_reports(journal: Iterable[Mapping[str, Any]], supervisor_directory: pathlib.Path) -> dict[pathlib.Path, set[str]]:
    reports: dict[pathlib.Path, set[str]] = defaultdict(set)
    for event in journal:
        keys = event.get("keys")
        if not isinstance(keys, list) or not any(isinstance(key, str) and key.startswith(("notice:", "end:")) for key in keys):
            continue
        row = event.get("row")
        stamp = event.get("seq")
        if not isinstance(row, Mapping) or type(stamp) is not int:
            continue
        sender = session_launchers.valid_launcher(row.get("session_id"))
        if sender is None:
            continue
        for field in ("notice_path", "agent_message_path"):
            if not isinstance(source := row.get(field), str):
                continue
            copies = [pathlib.Path(source), supervisor_directory / "events" / f"{stamp}.md"]
            if field == "notice_path":
                copies.append(supervisor_directory / "events" / f"{stamp}-notices.md")
            for body in copies:
                if not body.is_absolute():
                    continue
                try:
                    lines = body.read_text(encoding="utf-8").splitlines()
                except OSError, UnicodeError:
                    continue
                for line in lines:
                    if not line.startswith(lane_report.RETURN_LINE):
                        continue
                    path = pathlib.Path(line.removeprefix(lane_report.RETURN_LINE).strip())
                    if (
                        path.is_absolute()
                        and path.parent.name == lane_report.REPORTS
                        and path.name.endswith("-integration_ready.json")
                    ):
                        reports[path].add(sender)
    return dict(reports)


def worker_identity(payload: dict[str, Any]) -> tuple[str | None, str] | None:
    """レーン担当が起動された時点のスーパーバイザーとレーンを返す。 pyfltr: allow-comment"""
    info = released_source(payload)
    if not isinstance(info, dict) or info.get("task_role") != "exec.subagent.md" or not isinstance(info.get("prompt"), str):
        return None
    try:
        lane = task_documents.task_prompt_inputs(info["prompt"]).get("レーン識別子")
    except ValueError:
        return None
    return (recorded_owner_root(payload) or recorded_owner_root(info), lane) if lane else None


def belongs_to_lane(sender: str, supervisor: str, lane: str) -> bool:
    path = session_registry.registry_directory() / f"{sender}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, ValueError:
        return False
    return bool(supervisor) and isinstance(payload, dict) and worker_identity(payload) == (supervisor, lane)
