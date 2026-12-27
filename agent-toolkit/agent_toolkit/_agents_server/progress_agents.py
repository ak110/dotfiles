from __future__ import annotations

import contextlib
import dataclasses
import json
import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any

import psutil

from agent_toolkit._agents_server import peer_sessions
from agent_toolkit._agents_server.state import SessionResumeState
from agent_toolkit._common import agents_db, process_scan, task_documents
from agent_toolkit._common.session_registry import LaunchInfo, ResumeInfo

_HISTORY_ROLES = frozenset({"exec", "exec-review", "publication"})
_RESUME_FIELDS = ("engine", "model", "effort", "model_type", "launch_kind", "turn_seq", "started_at")


@dataclasses.dataclass(frozen=True)
class RunnerAgent:
    session: str
    active: bool
    engine: tuple[int, float] | None
    activity: str
    row: dict[str, Any]
    conversation: str | None = None
    info: ResumeInfo | None = None
    discarded: bool = False

    @property
    def result_waiting(self) -> bool:
        return self.row["result_available"] and not self.discarded


def read() -> list[RunnerAgent]:
    if not agents_db.exists():
        return []
    with agents_db.connect() as connection, agents_db.snapshot(connection):
        rows = connection.execute(
            "SELECT id, owner_writer, parent_id, cwd, state, conv_id, updated_at FROM agents INDEXED BY agents_listing"
            " ORDER BY created_at"
        ).fetchall()
        bodies = _bodies(connection, rows)
        unread = agents_db.unread_kinds(connection)
        working = {row["id"] for row in rows if agents_db.is_working(row["state"], unread.get(row["id"], ()))}
        needed = working | _last_results(rows, bodies, working)
        return [_agent(connection, row, bodies[row["id"]], row["id"] in working, row["id"] in needed) for row in rows]


_COMPANION_SECONDS = 60.0


def engine_processes(engine: tuple[int, float] | None) -> set[int]:
    if engine is None:
        return set()
    pid, started = engine
    found = {pid}
    with contextlib.suppress(psutil.Error, OSError):
        for child in psutil.Process(pid).children():
            if child.create_time() - started < _COMPANION_SECONDS:
                found.update({child.pid, *(process.pid for process in process_scan.descendants_of(child))})
    return found


@dataclasses.dataclass
class _Body:
    updated_at: str
    recorded: dict[str, Any]
    engine: tuple[int, float] | None
    resume: SessionResumeState | None = None


_held: tuple[str, dict[str, _Body]] = "", {}


def _bodies(connection: sqlite3.Connection, listed: Iterable[sqlite3.Row]) -> dict[str, _Body]:
    """画面は数秒ごとに読むので、前と同じ更新時刻の担当は、行の本体を読み直さない。
    pyfltr: allow-comment(判断の理由)
    """
    global _held
    place = str(agents_db.database_path())
    known = _held[1] if _held[0] == place else {}
    current: dict[str, _Body] = {}
    for listing in listed:
        body = known.get(listing["id"])
        if body is None or body.updated_at != listing["updated_at"]:
            row = connection.execute("SELECT row, engine_pid, engine_start FROM agents WHERE id=?", (listing["id"],)).fetchone()
            engine = None if row["engine_pid"] is None else (row["engine_pid"], row["engine_start"])
            body = _Body(listing["updated_at"], json.loads(row["row"]), engine)
        current[listing["id"]] = body
    _held = place, current
    return current


def _last_results(rows: Iterable[sqlite3.Row], bodies: Mapping[str, _Body], working: set[str]) -> set[str]:
    latest: dict[tuple[str, str], tuple[str, str]] = {}
    for row in rows:
        role = (bodies[row["id"]].recorded.get("task_role") or "").removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
        if row["id"] not in working and role in _HISTORY_ROLES:
            key = role, row["cwd"]
            latest[key] = max(latest.get(key, ("", "")), (row["updated_at"], row["id"]))
    return {agent_id for _, agent_id in latest.values()}


def _agent(connection: sqlite3.Connection, selected: sqlite3.Row, body: _Body, active: bool, needed: bool) -> RunnerAgent:
    row = agents_db.public_row(connection, selected, body.recorded)
    row.update(parent_session_id=selected["parent_id"], updated_at=selected["updated_at"])
    agent = RunnerAgent(
        selected["id"],
        active,
        body.engine,
        selected["updated_at"],
        row,
        selected["conv_id"],
        discarded=selected["state"] == "closed",
    )
    if not needed:
        return agent
    if body.resume is None:
        body.resume = peer_sessions.readable_resume(
            connection.execute("SELECT id, resume, row FROM agents WHERE id=?", (agent.session,)).fetchone()
        )
    if (resume := body.resume) is None:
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
