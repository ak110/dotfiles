"""runnerで動く担当を、担当のDBから進捗の判定の入力として読む。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import sqlite3
from collections.abc import Iterable
from typing import Any

import psutil

from agent_toolkit._agents_server import peer_sessions
from agent_toolkit._common import agents_db, process_scan, task_documents
from agent_toolkit._common.session_registry import LaunchInfo, ResumeInfo

_HISTORY_ROLES = frozenset({"exec", "exec-review", "publication"})
"""終わった後の結果も判定に使う役割。  pyfltr: allow-comment"""
_RESUME_FIELDS = ("engine", "model", "effort", "model_type", "launch_kind", "turn_seq", "started_at")


@dataclasses.dataclass(frozen=True)
class RunnerAgent:
    session: str
    active: bool
    engine: tuple[int, float] | None
    activity: str
    row: dict[str, Any]
    """公開用の項目に、起動した担当のIDを`parent_session_id`で加えたもの。  pyfltr: allow-comment"""
    conversation: str | None = None
    info: ResumeInfo | None = None
    """動作中の担当と、作業ディレクトリごとに最後の`_HISTORY_ROLES`の担当だけが持つ。  pyfltr: allow-comment"""

    @property
    def result_waiting(self) -> bool:
        return self.row["result_available"]


def owners() -> dict[str, bool]:
    """担当を起動した会話ごとに、動作中の担当がいるかを返す。  pyfltr: allow-comment"""
    if not agents_db.exists():
        return {}
    found: dict[str, bool] = {}
    with agents_db.connect() as connection:
        for row in connection.execute("SELECT id, owner_root, state FROM agents WHERE state<>'closed'").fetchall():
            found[row["owner_root"]] = found.get(row["owner_root"], False) or agents_db.working(connection, row)
    return found


def read(owner_root: str) -> list[RunnerAgent]:
    """`owner_root`の担当を、起動した順に返す。  pyfltr: allow-comment"""
    if not agents_db.exists():
        return []
    with agents_db.connect() as connection:
        rows = connection.execute(
            "SELECT id, parent_id, cwd, state, conv_id, row, engine_pid, engine_start, updated_at FROM agents"
            " WHERE owner_root=? ORDER BY created_at",
            (owner_root,),
        ).fetchall()
        waiting = {
            report["agent_id"]
            for report in connection.execute("SELECT agent_id FROM messages WHERE consumed_at IS NULL AND kind='result'")
        }
        working = {row["id"] for row in rows if agents_db.working(connection, row)}
        needed = working | _last_results(rows, working)
        return [_agent(connection, row, row["id"] in working, row["id"] in waiting, row["id"] in needed) for row in rows]


_COMPANION_SECONDS = 60.0


def engine_processes(engine: tuple[int, float] | None) -> set[int]:
    """担当のCLIと、CLIが起動と同時に始めて終わるまで残すMCPサーバーなどのPIDを返す。  pyfltr: allow-comment

    作業ディレクトリに残るプロセスから、担当が今動かしているコマンドだけを見分けるために除く。
    """
    if engine is None:
        return set()
    pid, started = engine
    found = {pid}
    with contextlib.suppress(psutil.Error, OSError):
        for child in psutil.Process(pid).children():
            if child.create_time() - started < _COMPANION_SECONDS:
                found.update({child.pid, *(process.pid for process in process_scan.descendants_of(child))})
    return found


def _last_results(rows: Iterable[sqlite3.Row], working: set[str]) -> set[str]:
    latest: dict[tuple[str, str], tuple[str, str]] = {}
    for row in rows:
        role = (json.loads(row["row"]).get("task_role") or "").removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
        if row["id"] not in working and role in _HISTORY_ROLES:
            key = role, row["cwd"]
            latest[key] = max(latest.get(key, ("", "")), (row["updated_at"], row["id"]))
    return {agent_id for _, agent_id in latest.values()}


def _agent(
    connection: sqlite3.Connection, selected: sqlite3.Row, active: bool, result_waiting: bool, needed: bool
) -> RunnerAgent:
    row = json.loads(selected["row"])
    row.update(parent_session_id=selected["parent_id"], result_available=result_waiting, updated_at=selected["updated_at"])
    if active and row.get("status") not in {"starting", "running"}:
        row["status"] = "running"
    agent = RunnerAgent(
        selected["id"],
        active,
        None if selected["engine_pid"] is None else (selected["engine_pid"], selected["engine_start"]),
        selected["updated_at"],
        row,
        selected["conv_id"],
    )
    if not needed:
        return agent
    resume = peer_sessions.decode_resume(
        connection.execute("SELECT resume FROM agents WHERE id=?", (agent.session,)).fetchone()
    )
    if resume is None:
        return agent
    return dataclasses.replace(
        agent,
        info=ResumeInfo(
            **{name: getattr(resume, name) for name in _RESUME_FIELDS},
            cwd=selected["cwd"],
            status=row["status"],
            launch_info=LaunchInfo.of(resume),
            session_updated_at=resume.updated_at,
        ),
    )
