from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from agent_toolkit._common import derived_index, host_homes, launch_tree, session_record_paths, state_paths
from session_evidence_extract import (
    _CollectedRecord,
    _is_subagent_record,
    _load_records_checked,
    _unresolved_events,
    _UnresolvedRecord,
)
from session_evidence_user_events import _query_user_events

_UNRELATED = frozenset(
    {
        "agent_toolkit._common.agents_db",
        "agent_toolkit._common.launch_tree",
        "session_conversation_arrivals",
        "session_evidence_extract_runtimes",
        "session_evidence_records",
        "session_evidence_tool_calls",
        "session_evidence_tool_calls_records",
    }
)
"""発話の取り出しが読み込むだけで、索引に残す発話を変えないモジュール。

これらの先にはパッケージのほぼ全体があり、含めると、発話と関係のない更新のたびに数十GBの記録を読み直す。
ここから名前を借りて発話を選ぶ処理を足す時は、その定義元を直接読み込む。 pyfltr: allow-comment(判断の理由)
"""


def scan_users(pattern: re.Pattern[str]) -> list[dict[str, Any]]:
    roots = (
        host_homes.claude_config_dir() / "projects",
        *session_record_paths.codex_record_roots(host_homes.codex_home().absolute()),
    )
    missing: list[_UnresolvedRecord] = []
    listed = {}

    def unreadable(error: OSError) -> None:
        missing.append(_UnresolvedRecord(str(error.filename), 0, reason=str(error)))

    def readable_stat(path: Path) -> os.stat_result:
        if not os.access(path, os.R_OK):
            path.stat()
            raise PermissionError("読取権限がない")
        return path.stat()

    # 両方向の移動を検出するため、作業中の記録を列挙する前後に保管先を調べる。 pyfltr: allow-comment(判断の理由)
    projects, sessions, archive = roots
    codex_home = sessions.parent
    for root in (projects, archive, sessions, archive):
        for directory, _, names in root.walk(on_error=unreadable):
            for name in names:
                if not name.endswith(".jsonl") or (root != projects and not name.startswith("rollout-")):
                    continue
                path = directory / name
                try:
                    if root == projects:
                        stat = readable_stat(path)
                    else:
                        path, stat = session_record_paths.read_codex_record(path, codex_home, readable_stat)
                except OSError as error:
                    missing.append(_UnresolvedRecord(str(path), 0, reason=str(error)))
                    continue
                listed[str(path) if root == projects else name] = (str(path), path, derived_index.identity(stat))

    relocated: dict[str, list[dict[str, Any]]] = {}

    def derive(key: str, path: Path) -> list[dict[str, Any]] | None:
        listed_key = key
        loaded = _load_records_checked(key)
        if loaded.records is None and not path.is_relative_to(projects) and not path.exists():
            moved = session_record_paths.moved_codex_record(path, codex_home)
            if moved is not None and moved != path:
                key, path = str(moved), moved
                loaded = _load_records_checked(key)
        if loaded.records is None:
            failure = loaded.failure
            missing.append(
                _UnresolvedRecord(
                    key, 0, reason=failure.reason if failure else "読取失敗", failure_line=failure.line if failure else None
                )
            )
            return None
        claude = path.is_relative_to(projects)
        item = _CollectedRecord(key, path, loaded.records, "claude" if claude else "codex", None, None, None, "main")
        users = _query_user_events(item, None, None, None)
        if users and claude:
            automated = {
                row.line
                for row in loaded.records
                if row.entry.get("entrypoint") == "sdk-cli"
                or row.entry.get("promptSource") == "sdk"
                or row.entry.get("turnOrigin") == "sdk"
            }
            users = [event for event in users if event["line"] not in automated or "user_response" in event]
        if users and (
            session_record_paths.is_subagent_record(path)
            or _is_subagent_record([row.entry for row in loaded.records])
            or any(
                row.entry.get("type") == "session_meta"
                and isinstance(payload := row.entry.get("payload"), dict)
                and (
                    payload.get("originator") in ("codex_exec", "codex-exec")
                    or payload.get("source") == "exec"
                    or isinstance(source := payload.get("source"), dict)
                    and "subagent" in source
                )
                for row in loaded.records
            )
        ):
            users = [event for event in users if "user_response" in event]
        events = [
            *users,
            *_unresolved_events([_UnresolvedRecord(key, 0, reason=gap.reason, failure_line=gap.line) for gap in loaded.gaps]),
        ]
        if listed_key != key:
            # 保管を解除して元の場所へ戻した時に、移動先の名前を索引から返さない。 pyfltr: allow-comment(判断の理由)
            relocated[key] = events
            return None
        return events

    index = state_paths.state_dir() / "session-review" / "user-events.json"
    code = derived_index.code_version(__name__, script_root=Path(__file__).parent, executable_only=True, unrelated=_UNRELATED)
    values = derived_index.refreshed(index, code, listed.values(), derive, list, _decode)
    values.update(relocated)
    tree = launch_tree.current()
    matches = []
    diagnostics = _unresolved_events(list(dict.fromkeys(missing)))
    for events in values.values():
        for event in events:
            if event["kind"] != "user":
                diagnostics.append(event)
            elif pattern.search(event["text"]) and (
                tree is None or "user_response" in event or tree.parent(event["session_id"]) is None
            ):
                matches.append(event)
    matches.sort(key=lambda event: (event.get("timestamp") or "", event["record"], event["line"]))
    summary = {
        "kind": "summary",
        "count": len(matches),
        "scan_roots": [str(root) for root in roots],
        "record_count": len(values),
        "unresolved_record_count": len({event["record"] for event in diagnostics}),
    }
    return [*matches, *diagnostics, summary]


def _decode(events: list[Any]) -> list[dict[str, Any]]:
    for event in events:
        if (
            not isinstance(event, dict)
            or not isinstance(event.get("record"), str)
            or (
                event.get("kind") != "unresolved-record"
                and (
                    event.get("kind") != "user"
                    or not isinstance(event.get("text"), str)
                    or not isinstance(event.get("line"), int)
                    or not isinstance(event.get("session_id"), str)
                )
            )
        ):
            raise ValueError("発話の索引が不正")
    return events
