from __future__ import annotations

import pathlib
from typing import Any

from agent_toolkit._common import agents_db, delegated_session


def add_agent(
    state_root: pathlib.Path | None,
    agent_id: str,
    created_at: str,
    *conversations: str,
    launcher: str | None = None,
    parent_id: str | None = None,
    rerun_caller: str | None = None,
    closed: bool = False,
) -> None:
    """`conversations`は「会話のID」か「会話のID@始まった時刻」。2つ目からは交代で始まった会話になる。
    pyfltr: allow-comment(判断の理由)
    """
    caller: dict[str, Any] = {
        "environment": {} if rerun_caller is None else {delegated_session.RERUN_CALLER: rerun_caller},
        "cwd": "/work",
    }
    with agents_db.connect(state_root) as connection:
        opening = agents_db.create(
            connection,
            agent_id=agent_id,
            owner_root="root",
            owner_writer="root.json",
            launcher=launcher,
            parent_id=parent_id,
            cwd="/work",
            caller=caller,
            plugin_root="",
            launch={},
            row={"turn_seq": 1, "status": "completed"},
        )
        for index, value in enumerate(conversations):
            conversation, _, opened = value.partition("@")
            if index:
                opening = agents_db.insert_message(connection, agent_id, "replace", {"options": {}})
            connection.execute("UPDATE messages SET created_at=? WHERE id=?", (opened or created_at, opening))
            agents_db.update(connection, agent_id, conv_id=conversation, opening=opening, state="done")
        if closed:
            agents_db.update(connection, agent_id, state="closed")
        connection.execute("UPDATE agents SET created_at=? WHERE id=?", (created_at, agent_id))
