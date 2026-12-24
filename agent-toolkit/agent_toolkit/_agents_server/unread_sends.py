"""動作中の担当へ届けた追送が読まれたかを、会話の記録と照らして決める処理。  pyfltr: allow-comment

エンジンの入力へ書いただけの追送は、担当が読む前にturnが終わるか、エンジンを始め直すと失われる。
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
"""`recorded`は、会話の記録に入ったがモデルが応答していない。  pyfltr: allow-comment"""


def attach(text: str, followups: Iterable[str]) -> str:
    """会話を続ける指示に、まだ読まれていない追送を添える。  pyfltr: allow-comment"""
    return text + "".join(f"\n待っている間に届いた追送（未読）:\n{followup}" for followup in followups)


def marked(request: sqlite3.Row) -> str:
    """追送の本文に、会話の記録と照らす印を付けて返す。  pyfltr: allow-comment"""
    return f"{json.loads(request['body'])['prompt']}\n{message_format.request_marker(request['id'])}"


async def prompts(connection: sqlite3.Connection, session: SessionState, message_ids: Iterable[int]) -> tuple[str, ...] | None:
    """会話の記録にない追送の本文を、記録と照らす印を付けて返す。確かめられない時はNoneを返す。  pyfltr: allow-comment"""
    found = []
    for message_id in sorted(message_ids):
        recorded = await asyncio.to_thread(conversation_inputs.recorded, session.engine, session.session_id, message_id)
        if recorded is None:
            return None
        if not recorded:
            found.append(marked(agents_db.message(connection, message_id)))
    return tuple(found)


async def outcomes(session: SessionState, message_ids: Iterable[int]) -> dict[int, Outcome]:
    """エンジンを止めた後に、追送ごとの扱いを返す。確かめられない追送は、読まれたものとする。  pyfltr: allow-comment"""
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
