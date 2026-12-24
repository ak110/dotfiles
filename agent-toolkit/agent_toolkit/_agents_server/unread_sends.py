"""エンジンの入力へ書いただけの追送は、担当が読む前にturnが終わるか、エンジンを始め直すと失われる。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterable
from typing import Literal

from agent_toolkit._agents_server import conversation_inputs
from agent_toolkit._agents_server.session_state import SessionState
from agent_toolkit._common import agents_db, message_format

type Outcome = Literal["read", "recorded", "missing"]


def attach(text: str, followups: Iterable[str]) -> str:
    return text + "".join(f"\n待っている間に届いた追送（未読）:\n{followup}" for followup in followups)


def marked(request: sqlite3.Row) -> str:
    return f"{json.loads(request['body'])['prompt']}\n{message_format.request_marker(request['id'])}"


async def prompts(connection: sqlite3.Connection, session: SessionState, message_ids: Iterable[int]) -> tuple[str, ...] | None:
    found = []
    for message_id in sorted(message_ids):
        recorded = await asyncio.to_thread(conversation_inputs.recorded, session.engine, session.session_id, message_id)
        if recorded is None:
            return None
        if not recorded:
            found.append(marked(agents_db.message(connection, message_id)))
    return tuple(found)


async def outcomes(session: SessionState, message_ids: Iterable[int]) -> dict[int, Outcome]:
    found: dict[int, Outcome] = {}
    for message_id in sorted(message_ids):
        arguments = (session.engine, session.session_id, message_id)
        if await asyncio.to_thread(conversation_inputs.read, *arguments) is not False:
            found[message_id] = "read"
        elif await asyncio.to_thread(conversation_inputs.recorded, *arguments):
            found[message_id] = "recorded"
        else:
            found[message_id] = "missing"
    return found
