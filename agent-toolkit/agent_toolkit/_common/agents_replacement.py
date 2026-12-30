from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping
from typing import Any, NotRequired, TypedDict

from agent_toolkit._common import agents_db, agents_replies, connection_limit, delegated_session


def _accepts_replacement(connection: sqlite3.Connection, selected: sqlite3.Row, *, fresh: bool) -> bool:
    kinds = {request["kind"] for request in agents_db.open_requests(connection, selected["id"])}
    if not fresh:
        return selected["state"] == "done" and not kinds
    # 動作中の担当を扱えないバージョンのランナーは、ターンを止めずに交代を始めて失敗する。
    # pyfltr: allow-comment(判断の理由)
    running = selected["state"] == "active" and str(selected["run_id"]).startswith(agents_db.FRESH_RUN)
    if selected["conv_id"] is None or not (selected["state"] == "done" or running):
        return False
    return kinds.isdisjoint({*agents_db.OPENINGS, *agents_db.STOPS})


def replaceable(connection: sqlite3.Connection, agent_id: str) -> bool:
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
    steward_delay: float | None = None,
    request_id: str | None = None,
    fresh: bool = False,
) -> int | None:
    with agents_db.transaction(connection):
        if request_id is not None and agents_db.submission(connection, request_id) is not None:
            return None
        selected = agents_db.agent(connection, agent_id)
        if selected is None or not _accepts_replacement(connection, selected, fresh=fresh):
            return None
        if caller is not None:
            saved = json.loads(selected["caller"])["environment"]
            environment = connection_limit.preserve(saved, caller["environment"])
            if not fresh and (work := saved.get(delegated_session.WI_SOURCE_ENV)):
                environment[delegated_session.WI_SOURCE_ENV] = work
            caller = {**caller, "environment": environment}
        place = agents_db.hand_over(
            connection,
            selected,
            {
                "owner_root": owner_root,
                "owner_writer": owner_writer,
                "launcher": launcher,
                "parent_id": parent_id,
                "plugin_root": plugin_root,
            },
        )
        connection.execute(
            "UPDATE agents SET caller=?, retry_at=? WHERE id=?",
            (
                selected["caller"] if caller is None else json.dumps(caller, ensure_ascii=False),
                None if steward_delay is None else time.time() + steward_delay,
                agent_id,
            ),
        )
        return agents_db.insert_message(
            connection,
            agent_id,
            "replace",
            {
                "options": body,
                "previous": _conversation(selected, json.loads(selected["caller"])),
                "place": place,
                "fresh": fresh,
            },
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


def begin_stopping(connection: sqlite3.Connection, message_id: int) -> bool:
    """止め始めた後に取り下げを許すと、前の会話は止まり、後任も始まらない。 pyfltr: allow-comment(判断の理由)"""
    with agents_db.transaction(connection):
        request = agents_db.message(connection, message_id)
        if request["consumed_at"] is not None:
            return False
        body = {**json.loads(request["body"]), "stopping": True}
        connection.execute("UPDATE messages SET body=? WHERE id=?", (json.dumps(body, ensure_ascii=False), message_id))
        return True


def take_replacement(connection: sqlite3.Connection, message_id: int, run_id: str) -> dict[str, Any] | None:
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
    received: list[int]
    inherited: list[int]
    last_result: NotRequired[int]


def carried(connection: sqlite3.Connection, agent_id: str) -> Carried:
    """担当のIDは交代の後も変わらないため、今の会話を始めた依頼より後に渡った分だけを見る。
    pyfltr: allow-comment(判断の理由)
    """
    opening = agents_db.opening_request(connection, agent_id)
    opened = None if opening is None else agents_db.message(connection, opening)
    since = "" if opened is None else opened["consumed_at"] or ""
    received: list[int] = []
    turn_since = since
    for request in connection.execute(
        "SELECT * FROM messages WHERE agent_id=? AND kind='send' AND consumed_at>? ORDER BY consumed_at, id",
        (agent_id, since),
    ):
        if agents_replies.sent_mark(request) != "accepted":
            continue
        if json.loads(request["response"]).get("delivery") == "reply_started":
            received.clear()
            turn_since = request["consumed_at"]
        received.append(request["id"])
    completed = connection.execute(
        "SELECT 1 FROM messages WHERE agent_id=? AND kind='result' AND created_at>?"
        " AND json_extract(body, '$.status')='completed' LIMIT 1",
        (agent_id, since),
    ).fetchone()
    previous = None if opened is None or completed is not None else json.loads(opened["body"]).get("carried")
    result: Carried = {
        "received": received,
        "inherited": [] if previous is None else [*previous["inherited"], *previous["received"]],
    }
    if received and (last_result := _last_completed_result(connection, agent_id, turn_since)) is not None:
        result["last_result"] = last_result
    return result


def _last_completed_result(connection: sqlite3.Connection, agent_id: str, turn_since: str) -> int | None:
    row = connection.execute(
        "SELECT id, body FROM messages WHERE agent_id=? AND kind='result' AND created_at>?"
        " ORDER BY created_at DESC, id DESC LIMIT 1",
        (agent_id, turn_since),
    ).fetchone()
    if row is None or json.loads(row["body"]).get("status") != "completed":
        return None
    return int(row["id"])


def carried_section(connection: sqlite3.Connection, value: Carried) -> str:
    """伝言に付いた先行適用の一覧は、起動の依頼に載せた一覧より古いため除く。 pyfltr: allow-comment(判断の理由)"""

    def bodies(message_ids: list[int]) -> list[str]:
        prompts = [json.loads(agents_db.message(connection, message_id)["body"])["prompt"] for message_id in message_ids]
        return [prompt.partition(f"\n\n{agents_replies.POLICIES_HEADING}\n")[0] for prompt in prompts]

    last_reply: str | None = None
    if (result_id := value.get("last_result")) is not None and (row := agents_db.message(connection, result_id)) is not None:
        last_reply = str(json.loads(row["body"]).get("agent_message") or "")
    return agents_replies.unhandled_section(bodies(value["received"]), bodies(value["inherited"]), last_reply=last_reply)
