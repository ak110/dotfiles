from __future__ import annotations

import datetime
import json
import pathlib

import pytest

from agent_toolkit._common import agents_db_storage, user_utterance


def _seed_agent(
    state_root: pathlib.Path,
    *,
    agent_id: str,
    conv_id: str,
    label: str,
    state: str,
    status: str,
    ended_at: datetime.datetime,
    agent_message: str = "状態: completed\n結果: 返事を終えた",
) -> None:
    db_path = agents_db_storage.database_path(state_root)
    with agents_db_storage.connect(state_root) as conn:
        ts = ended_at.isoformat()
        conn.execute(
            "INSERT INTO agents(id, owner_root, owner_writer, launcher, parent_id, cwd, caller, plugin_root, "
            "state, conv_id, resume, row, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                agent_id,
                "root",
                "writer",
                "launcher",
                None,
                "/tmp/repo",
                "test",
                "/tmp/plugin",
                state,
                conv_id,
                json.dumps({"fields": {"task_role": {"value": "user-reply.subagent.md"}}}),
                json.dumps({"label": label, "status": status, "task_role": "user-reply.subagent.md"}),
                ts,
                ts,
            ),
        )
        conn.execute(
            "INSERT OR REPLACE INTO conversations(conv_id, agent_id) VALUES (?, ?)",
            (conv_id, agent_id),
        )
        conn.execute(
            "INSERT INTO messages(agent_id, kind, body, created_at) VALUES (?, 'result', ?, ?)",
            (agent_id, json.dumps({"status": status, "agent_message": agent_message}), ts),
        )
        conn.commit()
    assert db_path.is_file()


def test_launch_for_uwi_guides_send_message_within_60_minutes_on_same_host(tmp_path: pathlib.Path) -> None:
    now = datetime.datetime(2027, 1, 2, 3, 0, tzinfo=datetime.UTC)
    _seed_agent(
        tmp_path,
        agent_id="a2-prev-reply",
        conv_id="conv-1234",
        label="user-reply-20270102-000318-057",
        state="done",
        status="completed",
        ended_at=now - datetime.timedelta(minutes=30),
    )
    previous = user_utterance.resolve_previous("euryale", "conv-1234", current_host="euryale", state_root=tmp_path, now=now)
    assert previous is not None and previous.resumable is True and previous.agent_id == "a2-prev-reply"
    text = user_utterance.launch_for_uwi("20270102-000318-057.md", previous=previous)
    assert "atk agents send-message a2-prev-reply" in text
    assert "--contract-changes" in text
    assert "--param 前の担当=" in text
    assert "conv-1234" in text


@pytest.mark.parametrize(
    ("state", "status", "minutes_ago", "message"),
    [
        ("done", "completed", 61, "状態: completed"),
        ("active", "running", 5, "状態: running"),
        ("closed", "completed", 5, "状態: completed"),
        ("done", "interrupted", 5, "状態: interrupted"),
        ("done", "failed", 5, "状態: failed"),
        ("done", "completed", 5, "続行できない区分: context_handoff\n続行できない理由: 容量"),
    ],
    ids=["expired", "active", "closed", "interrupted", "failed", "context-handoff"],
)
def test_launch_for_uwi_guides_new_agent_when_not_resumable(
    tmp_path: pathlib.Path, state: str, status: str, minutes_ago: int, message: str
) -> None:
    now = datetime.datetime(2027, 1, 2, 3, 0, tzinfo=datetime.UTC)
    _seed_agent(
        tmp_path,
        agent_id="a2-non-resumable",
        conv_id="conv-non",
        label="user-reply-20270102-000318-057",
        state=state,
        status=status,
        ended_at=now - datetime.timedelta(minutes=minutes_ago),
        agent_message=message,
    )
    previous = user_utterance.resolve_previous("euryale", "conv-non", current_host="euryale", state_root=tmp_path, now=now)
    assert previous is not None and previous.resumable is False
    text = user_utterance.launch_for_uwi("20270102-000318-057.md", previous=previous)
    assert "atk agents send-message a2-non-resumable" not in text
    assert "--param 前の担当=" in text
    assert "conv-non" in text


def test_remote_and_wi_previous_guidance(tmp_path: pathlib.Path) -> None:
    now = datetime.datetime(2027, 1, 2, 3, 0, tzinfo=datetime.UTC)
    remote = user_utterance.resolve_previous("circe", "conv-remote", current_host="euryale", state_root=tmp_path, now=now)
    assert remote is not None and remote.resumable is False
    remote_param = user_utterance.previous_param(remote, current_host="euryale")
    assert "circeへ接続して" in remote_param and "conv-remote" in remote_param

    _seed_agent(
        tmp_path,
        agent_id="a2-wi-reply",
        conv_id="conv-wi",
        label="user-reply-20270102-013317-607",
        state="done",
        status="completed",
        ended_at=now - datetime.timedelta(minutes=10),
    )
    wi_prev = user_utterance.resolve_previous_by_label(
        "user-reply-20270102-013317-607", current_host="euryale", state_root=tmp_path, now=now
    )
    assert wi_prev is not None and wi_prev.resumable is True and wi_prev.agent_id == "a2-wi-reply"
    wi_text = user_utterance.launch_for_wi("20270102-013317-607.md", previous=wi_prev)
    assert "atk agents send-message a2-wi-reply" in wi_text and "--param 前の担当=" in wi_text
