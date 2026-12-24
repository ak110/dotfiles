"""担当のIDを変えずに会話を替える依頼を、担当のDBへ足して引き受ける。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any, TypedDict

from agent_toolkit._common import agents_db, agents_replies


def _accepts_replacement(connection: sqlite3.Connection, selected: sqlite3.Row, *, fresh: bool) -> bool:
    kinds = {request["kind"] for request in agents_db.open_requests(connection, selected["id"])}
    if not fresh:
        return selected["state"] == "done" and not kinds
    # 動作中の担当を扱えない版のrunnerは、turnを止めずに交代を始めて失敗する。  # pyfltr: allow-comment
    running = selected["state"] == "active" and str(selected["run_id"]).startswith(agents_db.FRESH_RUN)
    if selected["conv_id"] is None or not (selected["state"] == "done" or running):
        return False
    return kinds.isdisjoint({*agents_db.OPENINGS, *agents_db.STOPS})


def replaceable(connection: sqlite3.Connection, agent_id: str) -> bool:
    """`fresh`の交代を今受け付けられる担当かを返す。  pyfltr: allow-comment"""
    selected = agents_db.agent(connection, agent_id)
    return selected is not None and _accepts_replacement(connection, selected, fresh=True)


def request_replacement(
    connection: sqlite3.Connection,
    agent_id: str,
    body: Mapping[str, Any],
    *,
    owner_root: str,
    owner_writer: str,
    launcher: str | None,
    parent_id: str | None,
    caller: Mapping[str, Any] | None,
    plugin_root: str,
    steward_after: float | None = None,
    request_id: str | None = None,
    fresh: bool = False,
) -> int | None:
    """担当へ、会話を新しいものへ替える依頼を足す。受け付けられない担当ならNoneを返す。  pyfltr: allow-comment

    新しい会話は頼んだ側の版と環境で始め、結果も頼んだ側へ届ける。`caller`がNoneなら、起動した時の環境を使う。
    依頼には、交代が失敗した時に戻す前の会話の状態も残す。
    `body`は、前の会話から依頼を作り直す交代では`start_handoff`の引数、`fresh`では新しい起動と同じ依頼である。
    `fresh`は動作中の担当と、追送の残る担当でも受け付ける。動作中のturnは止まり、残る追送は新しい会話へ渡る。
    `request_id`の依頼が失敗で確定していれば、足さずにNoneを返す。
    """
    with agents_db.transaction(connection):
        if request_id is not None and agents_db.submission(connection, request_id) is not None:
            return None
        selected = agents_db.agent(connection, agent_id)
        if selected is None or not _accepts_replacement(connection, selected, fresh=fresh):
            return None
        connection.execute(
            "UPDATE agents SET owner_root=?, owner_writer=?, launcher=?, parent_id=?, caller=?, plugin_root=?, retry_at=?"
            " WHERE id=?",
            (
                owner_root,
                owner_writer,
                launcher,
                parent_id,
                selected["caller"] if caller is None else json.dumps(caller, ensure_ascii=False),
                plugin_root,
                steward_after,
                agent_id,
            ),
        )
        return agents_db.insert_message(
            connection,
            agent_id,
            "replace",
            {"options": body, "previous": _conversation(selected, json.loads(selected["caller"])), "fresh": fresh},
            turn_seq=json.loads(selected["row"])["turn_seq"],
            dedup_key=None if request_id is None else agents_db.submission_key(request_id),
        )


def _conversation(selected: sqlite3.Row, caller: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "conv_id": selected["conv_id"],
        "resume": json.loads(selected["resume"] or "null"),
        "row": json.loads(selected["row"]),
        "caller": caller,
    }


def take_replacement(connection: sqlite3.Connection, message_id: int, run_id: str) -> dict[str, Any] | None:
    """交代を引き受け、失敗した時に戻す会話を今の状態へ直した依頼を返す。取り下げられていればNoneを返す。

    受け付けてから始めるまでに、動作中だったturnが終わるか、残っていた追送で会話が進む。  pyfltr: allow-comment
    """
    with agents_db.transaction(connection):
        request = agents_db.message(connection, message_id)
        if request["consumed_at"] is not None:
            return None
        body = json.loads(request["body"])
        selected = agents_db.agent(connection, request["agent_id"])
        assert selected is not None
        body["previous"] = _conversation(selected, body["previous"]["caller"])
        if body.get("fresh"):
            body["carried"] = carried(connection, request["agent_id"])
        connection.execute(
            "UPDATE messages SET taken_by=?, body=? WHERE id=?", (run_id, json.dumps(body, ensure_ascii=False), message_id)
        )
        return body


class Carried(TypedDict):
    """新しい会話の依頼に載せる、前の会話の追送の番号。  pyfltr: allow-comment"""

    received: list[int]
    """前の会話の最後のturnが受け取った追送。  pyfltr: allow-comment"""
    inherited: list[int]
    """前の会話が始まる時に引き継ぎ、最初のturnを終える前に止まったため、処置したか分からない追送。  pyfltr: allow-comment"""


def carried(connection: sqlite3.Connection, agent_id: str) -> Carried:
    """今の会話が処置する前に止まったことがある追送を、受け取った順に返す。

    担当のIDは交代の後も変わらないため、今の会話を始めた依頼より後に渡った分だけを見る。
    前の会話から引き継いだ分は、1つでもturnを終えた会話なら処置を終えている。  pyfltr: allow-comment
    """
    opening = agents_db.opening_request(connection, agent_id)
    opened = None if opening is None else agents_db.message(connection, opening)
    since = "" if opened is None else opened["consumed_at"] or ""
    received: list[int] = []
    for request in connection.execute(
        "SELECT * FROM messages WHERE agent_id=? AND kind='send' AND consumed_at>? ORDER BY consumed_at, id",
        (agent_id, since),
    ):
        if agents_replies.sent_mark(request) != "accepted":
            continue
        if json.loads(request["response"]).get("delivery") == "reply_started":
            received.clear()
        received.append(request["id"])
    completed = connection.execute(
        "SELECT 1 FROM messages WHERE agent_id=? AND kind='result' AND created_at>?"
        " AND json_extract(body, '$.status')='completed' LIMIT 1",
        (agent_id, since),
    ).fetchone()
    previous = None if opened is None or completed is not None else json.loads(opened["body"]).get("carried")
    return {"received": received, "inherited": [] if previous is None else [*previous["inherited"], *previous["received"]]}


def carried_section(connection: sqlite3.Connection, value: Carried) -> str:
    """`carried`の追送の本文を、新しい会話の依頼の末尾へ載せる節にする。  pyfltr: allow-comment"""

    def bodies(message_ids: list[int]) -> list[str]:
        return [json.loads(agents_db.message(connection, message_id)["body"])["prompt"] for message_id in message_ids]

    return agents_replies.unhandled_section(bodies(value["received"]), bodies(value["inherited"]))
