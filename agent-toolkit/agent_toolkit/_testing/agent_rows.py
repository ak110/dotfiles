from __future__ import annotations

from agent_toolkit._common import agents_db, agents_db_reads


def start(agent_id: str, launcher: str, *, writer: str = "root.json", parent_id: str | None = None) -> None:
    with agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id=agent_id,
            owner_root=launcher,
            owner_writer=writer,
            launcher=launcher,
            parent_id=parent_id,
            cwd="/work",
            caller={"environment": {}},
            plugin_root="/plugin",
            launch={"mode": "explore"},
            row={"turn_seq": 1},
        )


def finish(agent_id: str, turn_seq: int = 1, *, state: agents_db_reads.State = "done") -> None:
    with agents_db.connect() as connection:
        agents_db.finish_turn(
            connection,
            agent_id,
            turn_seq=turn_seq,
            row={"turn_seq": turn_seq},
            result={"status": "completed"},
            state=state,
            answers={request["id"]: {} for request in agents_db.open_requests(connection, agent_id)},
        )


def receive(agent_id: str) -> None:
    with agents_db.connect() as connection:
        agents_db.consume(connection, [row["id"] for row in agents_db.pending_reports(connection, [agent_id])])


def send(agent_id: str, prompt: str = "続ける") -> None:
    with agents_db.connect() as connection:
        assert agents_db.post(connection, agent_id, "send", {"prompt": prompt}) is not None
