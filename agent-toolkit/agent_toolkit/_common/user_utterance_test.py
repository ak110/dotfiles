from __future__ import annotations

import contextlib
import datetime
import json
import pathlib
import sqlite3

from agent_toolkit._common import agents_db_storage, user_utterance


def _create_db(
    state_root: pathlib.Path,
    *,
    agent_id: str,
    conv_id: str,
    label: str,
    state: str,
    status: str,
    ended_at: datetime.datetime,
) -> None:
    db_path = agents_db_storage.database_path(state_root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(db_path)) as conn, conn:
        conn.executescript(
            """
                CREATE TABLE agents(id TEXT PRIMARY KEY, state TEXT, conv_id TEXT, row TEXT, resume TEXT, updated_at TEXT);
                CREATE TABLE conversations(conv_id TEXT PRIMARY KEY, agent_id TEXT);
                CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT, kind TEXT, created_at TEXT);
                """
        )
        conn.execute(
            "INSERT INTO agents(id, state, conv_id, row, resume, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                agent_id,
                state,
                conv_id,
                json.dumps({"label": label, "status": status}),
                json.dumps({"fields": {"task_role": {"value": "user-reply.subagent.md"}}}),
                ended_at.isoformat(),
            ),
        )
        conn.execute("INSERT INTO conversations(conv_id, agent_id) VALUES (?, ?)", (conv_id, agent_id))
        conn.execute(
            "INSERT INTO messages(agent_id, kind, created_at) VALUES (?, 'result', ?)",
            (agent_id, ended_at.isoformat()),
        )


def test_launch_for_uwi_guides_send_message_within_60_minutes_on_same_host(tmp_path: pathlib.Path) -> None:
    now = datetime.datetime(2027, 1, 2, 3, 0, tzinfo=datetime.UTC)
    _create_db(
        tmp_path,
        agent_id="a2-prev-reply",
        conv_id="conv-1234",
        label="user-reply-20270102-000318-057",
        state="idle",
        status="completed",
        ended_at=now - datetime.timedelta(minutes=30),
    )
    previous = user_utterance.resolve_previous("euryale", "conv-1234", current_host="euryale", state_root=tmp_path, now=now)
    assert previous is not None and previous.resumable is True and previous.agent_id == "a2-prev-reply"
    text = user_utterance.launch_for_uwi("20270102-000318-057.md", previous=previous)
    assert "atk agents send-message a2-prev-reply" in text
    assert "--param 前の担当=" in text
    assert "conv-1234" in text


def test_launch_for_uwi_guides_new_agent_when_expired_or_remote_or_unresumable(tmp_path: pathlib.Path) -> None:
    now = datetime.datetime(2027, 1, 2, 3, 0, tzinfo=datetime.UTC)
    _create_db(
        tmp_path,
        agent_id="a2-old-reply",
        conv_id="conv-old",
        label="user-reply-20270102-000318-057",
        state="idle",
        status="completed",
        ended_at=now - datetime.timedelta(minutes=61),
    )
    expired = user_utterance.resolve_previous("euryale", "conv-old", current_host="euryale", state_root=tmp_path, now=now)
    assert expired is not None and expired.resumable is False
    expired_text = user_utterance.launch_for_uwi("20270102-000318-057.md", previous=expired)
    assert "atk agents send-message a2-old-reply" not in expired_text
    assert "--param 前の担当=" in expired_text
    assert "conv-old" in expired_text

    remote = user_utterance.resolve_previous("circe", "conv-remote", current_host="euryale", state_root=tmp_path, now=now)
    assert remote is not None and remote.resumable is False
    remote_param = user_utterance.previous_param(remote, current_host="euryale")
    assert "circeへ接続して" in remote_param and "conv-remote" in remote_param
