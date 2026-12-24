from __future__ import annotations

import json
import pathlib
import sqlite3
from collections.abc import Iterable
from typing import Any, Literal, NamedTuple

from agent_toolkit._common.agents_db_storage import (
    connect,
    exists,
    snapshot,
)
from agent_toolkit._common.session_registry_state import ACTIVE_PHASES, Phase

ID_PREFIX = "a2-"
type State = Literal["starting", "active", "done", "closed"]
type Kind = Literal["start", "replace", "send", "interrupt", "close", "effort", "result", "notice"]
OPENINGS: tuple[Kind, ...] = ("start", "replace")
STOPS: tuple[Kind, ...] = ("interrupt", "close")
OPEN_STATES: tuple[State, ...] = ("starting", "active")


def is_agent_id(value: object) -> bool:
    return isinstance(value, str) and value.startswith(ID_PREFIX)


def launched_by(
    connection: sqlite3.Connection, launchers: Iterable[str], agent_id: str | None = None, *, successor: str | None = None
) -> list[sqlite3.Row]:
    """`successor`は引き取る側の担当で、自身とその親は、親子の対応が輪にならないよう除く。
    pyfltr: allow-comment(判断の理由)
    """
    names = sorted(set(launchers))
    parents = [name for name in names if is_agent_id(name)]
    parents += [row["id"] for name in names if (row := agent_of_conversation(connection, name)) is not None]
    marks = ",".join("?" * len(names))
    found = connection.execute(
        f"SELECT * FROM agents WHERE (launcher IN ({marks}) AND parent_id IS NULL"  # noqa: S608
        f" OR parent_id IN ({','.join('?' * len(parents))})) AND state<>'closed' ORDER BY created_at",
        (*names, *parents),
    ).fetchall()
    lineage: set[str] = set()
    while successor is not None and successor not in lineage:
        lineage.add(successor)
        selected = agent(connection, successor)
        successor = None if selected is None else selected["parent_id"]
    return [row for row in found if row["id"] not in lineage and agent_id in {None, row["id"]}]


def stop_requested(connection: sqlite3.Connection, agent_id: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM messages WHERE agent_id=? AND kind IN ('interrupt','close') LIMIT 1", (agent_id,)
        ).fetchone()
        is not None
    )


def message(connection: sqlite3.Connection, message_id: int) -> sqlite3.Row:
    return connection.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()


def agent(connection: sqlite3.Connection, agent_id: str) -> sqlite3.Row | None:
    return connection.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()


def has_work(connection: sqlite3.Connection, selected: sqlite3.Row) -> bool:
    return selected["state"] in OPEN_STATES or bool(open_requests(connection, selected["id"]))


def open_requests(connection: sqlite3.Connection, agent_id: str) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM messages WHERE agent_id=? AND consumed_at IS NULL"
        " AND kind IN ('start','replace','send','interrupt','close','effort')"
        " ORDER BY id",
        (agent_id,),
    ).fetchall()


def opening_request(connection: sqlite3.Connection, agent_id: str) -> int | None:
    opened = connection.execute(
        "SELECT opening_id FROM conversations JOIN agents USING(conv_id) WHERE agents.id=? AND opening_id IS NOT NULL",
        (agent_id,),
    ).fetchone()
    if opened is not None:
        return opened["opening_id"]
    started = connection.execute("SELECT id FROM messages WHERE agent_id=? AND kind='start'", (agent_id,)).fetchone()
    return None if started is None else started["id"]


def owned(connection: sqlite3.Connection, owner_root: str, owner_writer: str | None = None) -> list[sqlite3.Row]:
    if owner_writer is None:
        return connection.execute("SELECT * FROM agents WHERE owner_root=? ORDER BY created_at", (owner_root,)).fetchall()
    return connection.execute(
        "SELECT * FROM agents WHERE owner_root=? AND owner_writer=? ORDER BY created_at", (owner_root, owner_writer)
    ).fetchall()


def children(connection: sqlite3.Connection, parent_id: str) -> list[sqlite3.Row]:
    return connection.execute("SELECT * FROM agents WHERE parent_id=? ORDER BY created_at", (parent_id,)).fetchall()


def public_status(connection: sqlite3.Connection, selected: sqlite3.Row, recorded: str | None) -> str | None:
    live = recorded in {"starting", "running"}
    if selected["state"] == "closed":
        # 起動に失敗して閉じた担当には終わったturnがなく、行に動作中の状態が残る。 pyfltr: allow-comment(判断の理由)
        return recorded if not live else "interrupted" if stop_requested(connection, selected["id"]) else "failed"
    if selected["state"] == "done" and any(
        request["kind"] == "replace" for request in open_requests(connection, selected["id"])
    ):
        # 新しい会話が空きを待つ間に、前の会話の終わりを担当の終わりと見せない。 pyfltr: allow-comment(判断の理由)
        return "starting"
    return "running" if working(connection, selected) and not live else recorded


def public_row(connection: sqlite3.Connection, selected: sqlite3.Row) -> dict[str, Any]:
    row = json.loads(selected["row"])
    row.update(
        session_id=selected["id"],
        owner_status_file=selected["owner_writer"],
        host_session_id=selected["parent_id"],
        conversation_id=selected["conv_id"],
        result_available=result_waiting(connection, selected["id"]),
    )
    recorded = row.get("status")
    row["status"] = public_status(connection, selected, recorded)
    if selected["state"] == "closed" and row["status"] != recorded:
        # 終わったturnがないため、終わり方は起動の返答から示す。 pyfltr: allow-comment(判断の理由)
        opening = opening_request(connection, selected["id"])
        response = None if opening is None else message(connection, opening)["response"]
        if response is not None and (error := json.loads(response).get("error")) is not None:
            row["error"] = {"message": error["message"]}
    return row


def rows(
    owner_root: str | None = None,
    state_root: pathlib.Path | None = None,
    *,
    owner_writer: str | None = None,
    parent_id: str | None = None,
    states: Iterable[State] = ("starting", "active", "done"),
) -> list[dict[str, Any]]:
    if not exists(state_root):
        return []
    wanted = set(states)
    with connect(state_root) as connection, snapshot(connection):
        selected = (
            children(connection, parent_id)
            if parent_id is not None
            else connection.execute("SELECT * FROM agents WHERE state<>'closed' ORDER BY created_at").fetchall()
            if owner_root is None
            else owned(connection, owner_root, owner_writer)
        )
        return [public_row(connection, agent_row) for agent_row in selected if agent_row["state"] in wanted]


def read(agent_id: str, state_root: pathlib.Path | None = None) -> dict[str, Any] | None:
    if not exists(state_root):
        return None
    with connect(state_root) as connection, snapshot(connection):
        selected = agent(connection, agent_id)
        return None if selected is None else public_row(connection, selected)


def current_conversation(session_id: str) -> str:
    if not is_agent_id(session_id):
        return session_id
    return (read(session_id) or {}).get("conversation_id") or session_id


def phase(connection: sqlite3.Connection, selected: sqlite3.Row) -> Phase:
    if selected["state"] == "closed":
        return Phase.STOPPED
    resumes = any(request["kind"] in {"send", "replace"} for request in open_requests(connection, selected["id"]))
    return Phase.RUNNING if selected["state"] in OPEN_STATES or resumes else Phase.ENDED


def working(connection: sqlite3.Connection, selected: sqlite3.Row) -> bool:
    return phase(connection, selected) in ACTIVE_PHASES


def result_waiting(connection: sqlite3.Connection, agent_id: str) -> bool:
    return any(report["kind"] == "result" for report in pending_reports(connection, [agent_id]))


def awaited(connection: sqlite3.Connection, selected: sqlite3.Row) -> bool:
    return working(connection, selected) or bool(pending_reports(connection, [selected["id"]]))


def receivable(
    root: str | None, writer: str | None, recipient: str | None, state_root: pathlib.Path | None = None, *, parent: str | None
) -> dict[str, bool]:
    if not exists(state_root):
        return {}
    with connect(state_root) as connection, snapshot(connection):
        if parent is not None:
            selected = children(connection, parent)
        else:
            selected = connection.execute(
                "SELECT * FROM agents WHERE owner_root=? AND owner_writer=? OR launcher=? ORDER BY created_at",
                (root, writer, recipient),
            ).fetchall()
        return {row["id"]: awaited(connection, row) for row in selected}


def agent_of_conversation(connection: sqlite3.Connection, conversation: str) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM agents WHERE conv_id=? OR id IN (SELECT agent_id FROM conversations WHERE conv_id=?)",
        (conversation, conversation),
    ).fetchone()


def conversations(connection: sqlite3.Connection, agent_id: str) -> tuple[str, ...]:
    return tuple(
        row["conv_id"]
        for row in connection.execute(
            "SELECT conv_id FROM agents WHERE id=? AND conv_id IS NOT NULL"
            " UNION SELECT conv_id FROM conversations WHERE agent_id=?",
            (agent_id, agent_id),
        )
    )


def conversation_history(agent_id: str, state_root: pathlib.Path | None = None) -> list[str]:
    if not exists(state_root):
        return []
    with connect(state_root) as connection:
        known = [
            row["conv_id"]
            for row in connection.execute("SELECT conv_id FROM conversations WHERE agent_id=? ORDER BY rowid", (agent_id,))
        ]
        return known or list(conversations(connection, agent_id))


def records_conversations(connection: sqlite3.Connection, selected: sqlite3.Row) -> bool:
    return connection.execute("SELECT 1 FROM conversations WHERE conv_id=?", (selected["conv_id"],)).fetchone() is not None


def seat(session_id: str, state_root: pathlib.Path | None = None) -> str | None:
    if is_agent_id(session_id):
        return session_id
    if not exists(state_root):
        return None
    with connect(state_root) as connection:
        selected = agent_of_conversation(connection, session_id)
        return None if selected is None else selected["id"]


def same_worker(session_id: str, state_root: pathlib.Path | None = None) -> frozenset[str]:
    if (agent_id := seat(session_id, state_root)) is None:
        return frozenset({session_id})
    with connect(state_root) as connection:
        return frozenset({session_id, *conversations(connection, agent_id)})


def with_conversations(session_ids: Iterable[str], state_root: pathlib.Path | None = None) -> frozenset[str]:
    found = set(session_ids)
    agents = [value for value in found if is_agent_id(value)]
    if agents and exists(state_root):
        with connect(state_root) as connection:
            for agent_id in agents:
                found.update(conversations(connection, agent_id))
    return frozenset(found)


class Launched(NamedTuple):
    agent_id: str
    conversation_id: str | None
    conversations: tuple[str, ...]
    launcher: str | None
    cwd: str
    label: str
    prompt: str
    state: State
    working: bool
    awaited: bool


def launched(state_root: pathlib.Path | None = None) -> list[Launched]:
    if not exists(state_root):
        return []
    with connect(state_root) as connection, snapshot(connection):
        return [
            Launched(
                row["id"],
                row["conv_id"],
                conversations(connection, row["id"]),
                row["launcher"],
                row["cwd"],
                json.loads(row["row"]).get("label") or "",
                json.loads(row["row"]).get("prompt") or "",
                row["state"],
                working(connection, row),
                awaited(connection, row),
            )
            for row in connection.execute("SELECT * FROM agents ORDER BY created_at").fetchall()
        ]


def pending_reports(connection: sqlite3.Connection, agent_ids: Iterable[str]) -> list[sqlite3.Row]:
    return [
        row
        for agent_id in agent_ids
        for row in connection.execute(
            "SELECT * FROM messages WHERE agent_id=? AND consumed_at IS NULL AND kind IN ('result','notice') ORDER BY id",
            (agent_id,),
        )
    ]


def runnable(connection: sqlite3.Connection, moment: float) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM agents WHERE state<>'closed' AND ("
        " (state IN ('starting','active') AND (retry_at IS NULL OR retry_at<=?))"
        " OR EXISTS(SELECT 1 FROM messages WHERE agent_id=agents.id AND consumed_at IS NULL"
        "   AND (kind IN ('interrupt','close')"
        "        OR (kind IN ('start','replace','send') AND (agents.retry_at IS NULL OR agents.retry_at<=?))))"
        ") ORDER BY created_at",
        (moment, moment),
    ).fetchall()


def sent(connection: sqlite3.Connection, dedup_key: str) -> sqlite3.Row | None:
    return connection.execute("SELECT * FROM messages WHERE dedup_key=?", (dedup_key,)).fetchone()
