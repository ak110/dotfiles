"""同時に動く担当の数え方と、満員で断った会話の記録を、担当のDBから読み書きする。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import json
import pathlib
import sqlite3
from typing import Any, TypedDict

from agent_toolkit._common import agents_db


def occupying(state_root: pathlib.Path | None = None) -> list[dict[str, Any]]:
    """同時に動く数に入る担当の行を返す。始まる前の起動・追送・交代も、必ず始まるため含む。  pyfltr: allow-comment"""
    if not agents_db.exists(state_root):
        return []
    with agents_db.connect(state_root) as connection:
        selected = connection.execute(
            "SELECT id, conv_id, row FROM agents WHERE state IN ('starting','active') OR state='done' AND EXISTS("
            "SELECT 1 FROM messages WHERE agent_id=agents.id AND consumed_at IS NULL AND kind IN ('send','replace'))"
        ).fetchall()
    return [
        {**json.loads(row["row"]), "session_id": row["id"], "conversation_id": row["conv_id"], "status": "running"}
        for row in selected
    ]


def recent_starts(since: float, state_root: pathlib.Path | None = None) -> list[tuple[float, bool]]:
    """`since`の後に始めた担当の、時刻と、process-loopの新しい作業かを返す。  pyfltr: allow-comment"""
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
    """満員で断った会話の記録。頼んだ仕事の中身は持たない。  pyfltr: allow-comment"""

    root: str
    writer: str
    new_work: bool
    """ホストの負荷も下がるまで空いたと知らせない、process-loopの新しい作業か。  pyfltr: allow-comment"""
    claimed_at: float | None
    """空いたと知らせた時刻。まだならNone。  pyfltr: allow-comment"""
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
