from __future__ import annotations

import datetime
import json
import pathlib
import sqlite3
from collections.abc import Mapping
from typing import Any, TypedDict

from agent_toolkit._common import agents_db

LEAVE_VACANCY_ENV = "AGENT_TOOLKIT_WAIT_LEAVES_VACANCY"
"""スーパーバイザーが動かす`atk agents wait`は、出力を誰も読まない。
空きの知らせをこの待機が受け取ると、オーケストレーターを起こす点検へ届かないため、受け取らせない。
pyfltr: allow-comment(判断の理由)
"""


def occupying(state_root: pathlib.Path | None = None) -> list[dict[str, Any]]:
    """始まる前の起動・追送・交代も、必ず始まるため含む。 pyfltr: allow-comment(判断の理由)"""
    if not agents_db.exists(state_root):
        return []
    with agents_db.connect(state_root) as connection, agents_db.snapshot(connection):
        working = [place["id"] for place in agents_db.unsettled(connection) if agents_db.working(connection, place)]
        selected = [row for agent_id in working if (row := agents_db.agent(connection, agent_id)) is not None]
    return [
        {
            **json.loads(row["row"]),
            "session_id": row["id"],
            "conversation_id": row["conv_id"],
            "parent_id": row["parent_id"],
            "status": "running",
        }
        for row in selected
    ]


def recent_starts(since: float, state_root: pathlib.Path | None = None) -> list[tuple[float, bool]]:
    if not agents_db.exists(state_root):
        return []
    found = []
    with agents_db.connect(state_root) as connection:
        for row in connection.execute(
            "SELECT kind, created_at, CASE kind WHEN 'start' THEN json_extract(body, '$.new_work') END AS new_work"
            " FROM messages ORDER BY id DESC"
        ):
            if (moment := datetime.datetime.fromisoformat(row["created_at"]).timestamp()) <= since:
                break
            if row["kind"] == "start":
                found.append((moment, bool(row["new_work"])))
    return found


class Refusal(TypedDict):
    root: str
    writer: str
    new_work: bool
    claimed_at: float | None
    at: str


def refusals(connection: sqlite3.Connection) -> dict[str, Refusal]:
    return {
        row["key"].removeprefix(agents_db.REFUSAL_PREFIX): json.loads(row["value"])
        for row in connection.execute("SELECT key, value FROM settings WHERE key GLOB ?", (f"{agents_db.REFUSAL_PREFIX}*",))
    }


def remember_refusal(connection: sqlite3.Connection, asker: str, refusal: Refusal) -> None:
    agents_db.set_setting(connection, agents_db.REFUSAL_PREFIX + asker, json.dumps(refusal, ensure_ascii=False))


def forget_refusal(connection: sqlite3.Connection, asker: str) -> None:
    connection.execute("DELETE FROM settings WHERE key=?", (agents_db.REFUSAL_PREFIX + asker,))


class RefusedStart(TypedDict):
    arguments: dict[str, Any]
    at: str
    agent_id: str | None


def refused_starts(connection: sqlite3.Connection, asker: str) -> list[RefusedStart]:
    rows = connection.execute("SELECT value FROM settings WHERE key GLOB ?", (_refused_start_key(asker, "*"),))
    starts: list[RefusedStart] = [json.loads(row["value"]) for row in rows]
    return sorted((start for start in starts if not _opened(connection, start["agent_id"])), key=lambda start: start["at"])


def _opened(connection: sqlite3.Connection, agent_id: str | None) -> bool:
    """枠を通った後に、保存の失敗や全候補の拒否で始まらないことがあるため、起動の結果で決める。
    pyfltr: allow-comment(判断の理由)
    """
    opening = connection.execute("SELECT response FROM messages WHERE agent_id=? AND kind='start'", (agent_id,)).fetchone()
    return opening is not None and "error" not in json.loads(opening["response"] or "{}")


def remember_refused_start(connection: sqlite3.Connection, asker: str, name: str, arguments: Mapping[str, Any]) -> None:
    value: RefusedStart = {"arguments": dict(arguments), "at": agents_db.now(), "agent_id": None}
    agents_db.set_setting(connection, _refused_start_key(asker, name), json.dumps(value, ensure_ascii=False))


def retry_refused_start(connection: sqlite3.Connection, asker: str, name: str, agent_id: str) -> None:
    connection.execute(
        "UPDATE settings SET value=json_set(value, '$.agent_id', ?) WHERE key=?", (agent_id, _refused_start_key(asker, name))
    )


def forget_refused_starts(connection: sqlite3.Connection, asker: str) -> None:
    connection.execute("DELETE FROM settings WHERE key GLOB ?", (_refused_start_key(asker, "*"),))


def _refused_start_key(asker: str, name: str) -> str:
    return f"{agents_db.REFUSED_START_PREFIX}{asker}:{name}"
