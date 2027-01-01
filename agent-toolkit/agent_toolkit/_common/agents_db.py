"""担当のプロセスが生きているかは、ランナーが保持するOSのロックで判定する。
プロセスが終わればOSが必ず放すため、PIDの再利用、心拍の遅れ、別の名前空間からの照会で判定を誤らない。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import datetime
import itertools
import json
import pathlib
import sqlite3
import time
import uuid
from collections.abc import Generator, Iterable, Mapping
from typing import Any

from agent_toolkit._common import agents_replies
from agent_toolkit._common.agents_db_reads import (
    OPEN_STATES,
    OPENINGS,
    STOPS,
    Children,
    Kind,
    Launched,
    State,
    agent,
    agent_of_conversation,
    ancestor_rows,
    awaited_agents,
    child_view,
    children,
    conversation_history,
    conversations,
    current_conversation,
    has_work,
    is_working,
    last_requests,
    launch_places,
    launch_text,
    launched,
    launched_by,
    message,
    open_requests,
    opening_request,
    orphaned_failures,
    owned,
    owners,
    parents_ended,
    pending_reports,
    phase,
    public_row,
    public_status,
    read,
    receivable,
    records_conversations,
    requested_away,
    result_waiting,
    rows,
    rows_by_owner,
    runnable,
    same_worker,
    seat,
    seated_conversations,
    sent,
    stop_requested,
    unread_kinds,
    unsettled,
    unsettled_children,
    with_conversations,
    working,
    working_environment,
)
from agent_toolkit._common.agents_db_storage import (
    RETENTION,
    WRITE_WAIT_SECONDS,
    _lock_path,
    connect,
    database_path,
    directory,
    event_log_directory,
    event_log_path,
    exists,
    held,
    hold,
    lock_name,
    now,
    setting,
    snapshot,
    transaction,
    write_turn_missed,
)
from agent_toolkit._common.session_ids import ID_PREFIX, is_agent_id, submitted_agent_id

__all__ = [
    "AGENT_ENV",
    "Answers",
    "Children",
    "FRESH_RUN",
    "GIVE_WAY_SECONDS",
    "ID_PREFIX",
    "Kind",
    "Launched",
    "OPENINGS",
    "OPEN_STATES",
    "REPLACES_ENV",
    "REQUESTS",
    "RETENTION",
    "RUN_ENV",
    "RUNNER_ENV_NAMES",
    "STEERED_RUN",
    "STOPS",
    "State",
    "WITHHELD_ENV",
    "WRITE_WAIT_SECONDS",
    "acknowledge",
    "add_result",
    "adopt",
    "agent",
    "agent_of_conversation",
    "ancestor_rows",
    "answer",
    "awaited_agents",
    "last_requests",
    "begin_run",
    "child_view",
    "children",
    "connect",
    "consume",
    "conversation_history",
    "conversations",
    "create",
    "current_conversation",
    "database_path",
    "directory",
    "end_run",
    "event_log_directory",
    "event_log_path",
    "exists",
    "finish_turn",
    "hand_over",
    "has_work",
    "held",
    "hold",
    "hold_again",
    "insert_message",
    "is_agent_id",
    "is_working",
    "launched",
    "launch_places",
    "launch_text",
    "launched_by",
    "lock_name",
    "message",
    "new_agent_id",
    "now",
    "open_requests",
    "opening_request",
    "owned",
    "owners",
    "orphaned_failures",
    "parents_ended",
    "pending_reports",
    "phase",
    "post",
    "prune",
    "public_row",
    "public_status",
    "read",
    "receivable",
    "record_contract",
    "records_conversations",
    "result_waiting",
    "rows",
    "rows_by_owner",
    "runnable",
    "same_worker",
    "seat",
    "seated_conversations",
    "sent",
    "set_setting",
    "setting",
    "settle_unstarted",
    "snapshot",
    "steer",
    "steered",
    "stop_requested",
    "stopped_after",
    "submission",
    "submission_key",
    "submitted_agent_id",
    "take",
    "take_over",
    "transaction",
    "unread_kinds",
    "unsettled",
    "unsettled_children",
    "working_environment",
    "untake",
    "update",
    "with_conversations",
    "withdraw",
    "working",
    "write_turn_missed",
]

AGENT_ENV = "AGENT_TOOLKIT_RUNNER_AGENT"
RUN_ENV = "AGENT_TOOLKIT_RUNNER_RUN"
REPLACES_ENV = "AGENT_TOOLKIT_RUNNER_REPLACES"
WITHHELD_ENV = "AGENT_TOOLKIT_RUNNER_WITHHELD"
RUNNER_ENV_NAMES = frozenset({AGENT_ENV, RUN_ENV, REPLACES_ENV, WITHHELD_ENV})

GIVE_WAY_SECONDS = 30.0
FRESH_RUN = "fresh-"
STEERED_RUN = f"{FRESH_RUN}steered-"
"""フックが実行中のターンへ渡した追送を、送り直さずに確かめるランナーの印。
印のないランナーは、渡した追送をターンの終わりにもう一度渡す。 pyfltr: allow-comment(判断の理由)
"""

REQUESTS: tuple[Kind, ...] = ("start", "replace", "send", "interrupt", "close", "effort")
REFUSAL_PREFIX = "refused:"
REFUSED_START_PREFIX = "refused-start:"


def new_agent_id() -> str:
    return f"{ID_PREFIX}{uuid.uuid4()}"


@contextlib.contextmanager
def _unsynced(connection: sqlite3.Connection) -> Generator[None]:
    """ディスクへの同期を待たない`transaction`。

    同期は書き込みの順番を握ったまま待つ。動作中の担当が数秒ごとに書く分まで同期すると、ディスクの混んだホストで順番が
    回らなくなり、ほかのプロセスが待ち切れずに`database is locked`で失敗する。 pyfltr: allow-comment(判断の理由)
    """
    previous = connection.execute("PRAGMA synchronous").fetchone()[0]
    connection.execute("PRAGMA synchronous=NORMAL")
    try:
        with transaction(connection):
            yield
    finally:
        connection.execute(f"PRAGMA synchronous={previous}")


def create(
    connection: sqlite3.Connection,
    *,
    agent_id: str,
    owner_root: str,
    owner_writer: str,
    launcher: str | None,
    parent_id: str | None,
    cwd: str,
    caller: Mapping[str, Any],
    plugin_root: str,
    launch: Mapping[str, Any],
    row: Mapping[str, Any],
    steward_delay: float | None = None,
) -> int:
    with transaction(connection):
        moment = now()
        connection.execute(
            "INSERT INTO agents(id, owner_root, owner_writer, launcher, parent_id, cwd, caller, plugin_root, state,"
            " row, retry_at, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,'starting',?,?,?,?)",
            (
                agent_id,
                owner_root,
                owner_writer,
                launcher,
                parent_id,
                cwd,
                json.dumps(caller, ensure_ascii=False),
                plugin_root,
                json.dumps(row, ensure_ascii=False),
                None if steward_delay is None else time.time() + steward_delay,
                moment,
                moment,
            ),
        )
        return insert_message(connection, agent_id, "start", launch)


def adopt(
    connection: sqlite3.Connection,
    conversation: str,
    *,
    caller: Mapping[str, Any],
    resume: Mapping[str, Any],
    row: Mapping[str, Any],
    **columns: str | None,
) -> str:
    with transaction(connection):
        if (existing := agent_of_conversation(connection, conversation)) is not None:
            return existing["id"]
        agent_id, moment = new_agent_id(), now()
        values = {
            **columns,
            "id": agent_id,
            "caller": json.dumps(caller, ensure_ascii=False),
            "state": "done",
            "conv_id": conversation,
            "resume": json.dumps(resume, ensure_ascii=False),
            "row": json.dumps({**row, "session_id": agent_id}, ensure_ascii=False),
            "created_at": moment,
            "updated_at": moment,
        }
        connection.execute(
            f"INSERT INTO agents({', '.join(values)}) VALUES({', '.join('?' * len(values))})",  # noqa: S608 -- 列名はコードが決める
            tuple(values.values()),
        )
        connection.execute("INSERT INTO conversations(conv_id, agent_id) VALUES(?,?)", (conversation, agent_id))
        return agent_id


def insert_message(
    connection: sqlite3.Connection,
    agent_id: str,
    kind: Kind,
    body: Mapping[str, Any],
    *,
    turn_seq: int | None = None,
    dedup_key: str | None = None,
) -> int:
    cursor = connection.execute(
        "INSERT INTO messages(agent_id, kind, body, turn_seq, dedup_key, created_at) VALUES(?,?,?,?,?,?)",
        (agent_id, kind, json.dumps(body, ensure_ascii=False), turn_seq, dedup_key, now()),
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def post(
    connection: sqlite3.Connection,
    agent_id: str,
    kind: Kind,
    body: Mapping[str, Any],
    *,
    dedup_key: str | None = None,
    steward_delay: float | None = None,
    plugin_root: str | None = None,
    resend: bool = False,
) -> int | None:
    with transaction(connection):
        selected = agent(connection, agent_id)
        if selected is None or selected["state"] == "closed":
            return None
        if dedup_key is not None:
            previous = sent(connection, dedup_key)
            if previous is not None:
                undelivered = {"not_delivered", *(["unconfirmed"] if resend else [])}
                if agents_replies.sent_mark(previous) not in undelivered:
                    return previous["id"]
                connection.execute("UPDATE messages SET dedup_key=NULL WHERE id=?", (previous["id"],))
        if steward_delay is not None and selected["state"] == "done":
            after = max(time.time() + steward_delay, selected["retry_at"] or 0.0)
            connection.execute("UPDATE agents SET retry_at=? WHERE id=?", (after, agent_id))
        if plugin_root is not None and selected["state"] == "done":
            _place(connection, agent_id, {"plugin_root": plugin_root})
            _return_to(connection, agent_id, {"plugin_root": plugin_root})
        return insert_message(
            connection, agent_id, kind, body, turn_seq=json.loads(selected["row"])["turn_seq"], dedup_key=dedup_key
        )


def submission_key(request_id: str) -> str:
    return f"submission:{request_id}"


def submission(connection: sqlite3.Connection, request_id: str) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM messages WHERE agent_id=? AND kind='start'", (submitted_agent_id(request_id),)
    ).fetchone() or sent(connection, submission_key(request_id))


def settle_unstarted(connection: sqlite3.Connection, request_id: str, error: Mapping[str, Any]) -> bool:
    """まだ保存されていない依頼も失敗として残す。残さないと、受付の途中のプロセスが後から同じ依頼を足す。
    pyfltr: allow-comment(判断の理由)
    """
    agent_id = submitted_agent_id(request_id)
    with transaction(connection):
        if (replacement := sent(connection, submission_key(request_id))) is not None:
            body = json.loads(replacement["body"])
            if replacement["taken_by"] is not None or replacement["consumed_at"] is not None or body.get("stopping"):
                return False
            _answer(connection, {replacement["id"]: {"error": error}})
            return True
        if agent(connection, agent_id) is None:
            moment = now()
            connection.execute(
                "INSERT INTO agents(id, owner_root, owner_writer, cwd, caller, plugin_root, state, row, created_at, updated_at)"
                " VALUES(?,'','','','{}','','closed','{}',?,?)",
                (agent_id, moment, moment),
            )
            _answer(connection, {insert_message(connection, agent_id, "start", {"reply_awaited": True}): {"error": error}})
            return True
    return withdraw(connection, agent_id, error)


def take_over(
    connection: sqlite3.Connection,
    launchers: Iterable[str],
    agent_id: str | None = None,
    *,
    owner_root: str,
    owner_writer: str,
    launcher: str | None,
    parent_id: str | None,
) -> list[str] | None:
    with transaction(connection):
        taken = launched_by(connection, launchers, agent_id, successor=parent_id)
        parents = [agent(connection, parent) for parent in {row["parent_id"] for row in taken} - {None}]
        if any(parent is not None and working(connection, parent) for parent in parents):
            return None
        owner = {"owner_root": owner_root, "owner_writer": owner_writer, "launcher": launcher, "parent_id": parent_id}
        away = requested_away(connection, launchers, agent_id, successor=parent_id)
        for row in taken:
            _place(connection, row["id"], owner)
        for returning in {*away, *(row["id"] for row in taken)}:
            _return_to(connection, returning, owner)
    return [row["id"] for row in taken]


def _refuse_open_requests(connection: sqlite3.Connection, agent_id: str) -> None:
    refusal = {"error": {"type": "Closed", "message": f"担当は破棄された: {agent_id}"}}
    stopped = {"status": "interrupted", "kill_requested": True}
    _answer(
        connection,
        {request["id"]: stopped if request["kind"] in STOPS else refusal for request in open_requests(connection, agent_id)},
    )


def begin_run(
    connection: sqlite3.Connection, agent_id: str, run_id: str, *, reruns: bool = False, crash_retry_at: float | None = None
) -> sqlite3.Row | None:
    with transaction(connection):
        selected = connection.execute(
            "SELECT agents.*, (SELECT MAX(id) FROM messages WHERE agent_id=agents.id) AS newest_message FROM agents WHERE id=?",
            (agent_id,),
        ).fetchone()
        if selected is None or selected["state"] == "closed" or not has_work(connection, selected):
            return None
        if reruns and any(request["kind"] == "replace" for request in open_requests(connection, agent_id)):
            return None
        if crash_retry_at is not None and not any(
            request["kind"] in STOPS or request["kind"] == "replace" and request["taken_by"] is None
            for request in open_requests(connection, agent_id)
        ):
            connection.execute(
                "UPDATE agents SET fail_count=fail_count+1, retry_at=?, updated_at=? WHERE id=?",
                (crash_retry_at, now(), agent_id),
            )
            return None
        connection.execute(
            "UPDATE agents SET run_id=?, retry_at=NULL, engine_pid=NULL, engine_start=NULL, updated_at=? WHERE id=?",
            (run_id, now(), agent_id),
        )
        return selected


def end_run(connection: sqlite3.Connection, agent_id: str) -> None:
    with transaction(connection):
        connection.execute("UPDATE agents SET run_id=NULL WHERE id=?", (agent_id,))


def withdraw(connection: sqlite3.Connection, agent_id: str, error: Mapping[str, Any]) -> bool:
    with transaction(connection):
        withdrawn = connection.execute(
            "UPDATE agents SET state='closed', updated_at=? WHERE id=? AND run_id IS NULL AND state='starting'",
            (now(), agent_id),
        ).rowcount
        if withdrawn:
            openings = [request["id"] for request in open_requests(connection, agent_id) if request["kind"] in OPENINGS]
            _answer(connection, {message_id: {"error": error} for message_id in openings})
            _refuse_open_requests(connection, agent_id)
        return bool(withdrawn)


def take(connection: sqlite3.Connection, message_id: int, run_id: str) -> bool:
    with transaction(connection):
        return bool(
            connection.execute(
                "UPDATE messages SET taken_by=? WHERE id=? AND consumed_at IS NULL AND taken_by IS NOT ?",
                (run_id, message_id, run_id),
            ).rowcount
        )


def steered(connection: sqlite3.Connection, agent_id: str, run_id: str) -> list[sqlite3.Row]:
    return [
        row
        for row in open_requests(connection, agent_id)
        if row["kind"] == "send"
        and row["taken_by"] == run_id
        and json.loads(row["response"] or "{}").get("delivery") == "steered"
    ]


def steer(connection: sqlite3.Connection, agent_id: str, run_id: str, conversation: str) -> list[sqlite3.Row]:
    """実行中のターンへ渡す追送を、受け付けた順に引き取る。

    止める依頼か交代が残る時は引き取らない。次のターンか後任へ渡るはずの追送が、止まるターンで失われる。
    届ける途中の追送がある時も、先の指示を追い越さないよう引き取らない。 pyfltr: allow-comment(判断の理由)
    """
    with transaction(connection):
        selected = agent(connection, agent_id)
        if selected is None or (selected["state"], selected["run_id"], selected["conv_id"]) != ("active", run_id, conversation):
            return []
        requests = open_requests(connection, agent_id)
        given = {row["id"] for row in steered(connection, agent_id, run_id)}
        waiting = [row for row in requests if row["id"] not in given]
        if any(row["kind"] in {*OPENINGS, *STOPS} or row["kind"] == "send" and row["taken_by"] is not None for row in waiting):
            return []
        found = list(
            itertools.takewhile(
                lambda row: row["kind"] == "send" and not json.loads(row["body"]).get("new_assignment"), waiting
            )
        )
        connection.executemany(
            "UPDATE messages SET taken_by=?, response=? WHERE id=?",
            [
                (
                    run_id,
                    json.dumps({"delivery": "steered", "label": json.loads(selected["row"]).get("label")}, ensure_ascii=False),
                    row["id"],
                )
                for row in found
            ],
        )
        return found


def take_back(connection: sqlite3.Connection, message_id: int, error: Mapping[str, Any]) -> bool:
    with transaction(connection):
        request = message(connection, message_id)
        if request["taken_by"] is not None or request["consumed_at"] is not None:
            return False
        _answer(connection, {message_id: {"error": error}})
        return True


def untake(connection: sqlite3.Connection, message_id: int) -> None:
    with transaction(connection):
        connection.execute("UPDATE messages SET taken_by=NULL WHERE id=?", (message_id,))


def hold_again(connection: sqlite3.Connection, message_id: int) -> None:
    """`steer`で渡したが読まれなかった追送を、預かりへ戻す。

    渡したという応答を残すと、次のランナーが、止めたターンの続きへ添えて渡す。
    一度は届いたと答えた印は、後で失った時に送った側へ知らせるために残す。 pyfltr: allow-comment(判断の理由)
    """
    with transaction(connection):
        connection.execute(
            "UPDATE messages SET taken_by=NULL, response=? WHERE id=?",
            (json.dumps({"delivery": "queued", "told": "steered"}), message_id),
        )


def record_contract(connection: sqlite3.Connection, message_id: int) -> None:
    """起動依頼へ反映した追送を、送り直す時にもう一度反映しないための印。 pyfltr: allow-comment(判断の理由)"""
    with transaction(connection):
        connection.execute("UPDATE messages SET body=json_set(body, '$.contract_recorded', 1) WHERE id=?", (message_id,))


type Answers = Mapping[int, Mapping[str, Any]]


def answer(connection: sqlite3.Connection, message_id: int, response: Mapping[str, Any]) -> None:
    with transaction(connection):
        _answer(connection, {message_id: response})


def acknowledge(connection: sqlite3.Connection, message_id: int, response: Mapping[str, Any]) -> bool:
    """`steer`が書いた応答は上書きしない。上書きすると、ランナーが渡した追送を見失い、担当が終わらない。
    pyfltr: allow-comment(判断の理由)
    """
    with transaction(connection):
        return bool(
            connection.execute(
                "UPDATE messages SET response=? WHERE id=? AND consumed_at IS NULL"
                " AND json_extract(response, '$.delivery') IS NOT 'steered'",
                (json.dumps(response, ensure_ascii=False), message_id),
            ).rowcount
        )


def stopped_after(connection: sqlite3.Connection, request: sqlite3.Row) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM messages WHERE agent_id=? AND id>? AND created_at<=? AND kind IN ('interrupt','close') LIMIT 1",
            (request["agent_id"], request["id"], request["consumed_at"] or now()),
        ).fetchone()
        is not None
    )


def _notify(connection: sqlite3.Connection, agent_id: str, text: str, **marks: bool) -> None:
    insert_message(connection, agent_id, "notice", {"sent_at": now(), "body": text, **marks})


def _report_undelivered(connection: sqlite3.Connection, message_id: int, response: Mapping[str, Any]) -> bool:
    """受け付けたと答えた追送の失敗は、送った側がもう返答を待っていないため、待機で届く通知にする。

    送った側が行を読んで結果を確かめる追送（`watched`）は、動作中の担当へ届けたと答えた後に失った時だけ知らせる。
    送った側は、届いたと読んだ行を確かめ直さない。 pyfltr: allow-comment(判断の理由)
    """
    request = message(connection, message_id)
    if request["kind"] != "send" or request["response"] is None:
        return False
    earlier = json.loads(request["response"])
    if json.loads(request["body"]).get("watched") and "steered" not in (earlier.get("delivery"), earlier.get("told")):
        return False
    if (text := agents_replies.undelivered_notice(request, response)) is None:
        return False
    _notify(connection, request["agent_id"], text, undelivered=True)
    return True


_OWNER = ("owner_root", "owner_writer", "launcher", "parent_id")


def hand_over(connection: sqlite3.Connection, selected: sqlite3.Row, after: dict[str, str | None]) -> dict[str, str | None]:
    """交代の受付で替えた列と元の値を依頼に残し、始まらなかった時に`_take_back_place`が同じ列を戻す。
    pyfltr: allow-comment(連動先)
    """
    _place(connection, selected["id"], after)
    return {name: selected[name] for name in (*after, "cwd")}


def _return_to(connection: sqlite3.Connection, agent_id: str, columns: Mapping[str, str | None]) -> None:
    """交代の受付の後に別の操作が替えた列は、交代が始まらなくても、その値に保つ。 pyfltr: allow-comment(判断の理由)"""
    for request in open_requests(connection, agent_id):
        body = json.loads(request["body"])
        if request["kind"] == "replace" and (place := body.get("place")) is not None:
            text = json.dumps({**body, "place": {**place, **columns}}, ensure_ascii=False)
            connection.execute("UPDATE messages SET body=? WHERE id=?", (text, request["id"]))


def _place(connection: sqlite3.Connection, agent_id: str, columns: Mapping[str, str | None]) -> None:
    assignments = ", ".join(f"{name}=?" for name in columns)
    connection.execute(f"UPDATE agents SET {assignments} WHERE id=?", (*columns.values(), agent_id))  # noqa: S608 -- 列名はコードが決める


def _take_back_place(connection: sqlite3.Connection, request: sqlite3.Row) -> dict[str, str | None] | None:
    body = json.loads(request["body"])
    columns: dict[str, str | None] = {"caller": json.dumps(body["previous"]["caller"], ensure_ascii=False)}
    if (place := body.get("place")) is None:
        # 前のバージョンが受け付けた依頼は、元の値を持たない。 pyfltr: allow-comment(判断の理由)
        _place(connection, request["agent_id"], columns)
        return None
    current = agent(connection, request["agent_id"])
    assert current is not None
    _place(connection, request["agent_id"], columns | place)
    owner = {name: current[name] for name in _OWNER}
    return owner if any(place[name] != owner[name] for name in _OWNER) else None


def _report_failed_opening(
    connection: sqlite3.Connection,
    request: sqlite3.Row,
    error: Mapping[str, Any] | None,
    requester: Mapping[str, str | None] | None,
) -> None:
    """応答を待たずに受け付けた起動と交代の失敗を、頼んだ側の待機で届く通知にする。

    止める依頼が残る時と、破棄に伴って断った時は、止めた側へ終わりを返すので知らせない。
    pyfltr: allow-comment(判断の理由)
    """
    if request["kind"] not in OPENINGS or error is None or error.get("type") == "Closed":
        return
    body = json.loads(request["body"])
    awaited = (body["options"] if request["kind"] == "replace" else body).get("reply_awaited", True)
    known = awaited or sent(connection, _failed_opening_key(request)) is not None
    if known or any(other["kind"] in STOPS for other in open_requests(connection, request["agent_id"])):
        return
    text = agents_replies.failed_opening_notice(request, error, stopped=stopped_after(connection, request))
    recipient = request["agent_id"] if requester is None else _refused_agent(connection, request, error, requester)
    insert_message(
        connection,
        recipient,
        "notice",
        {"sent_at": now(), "body": text},
        dedup_key=_failed_opening_key(request),
    )


def _refused_agent(
    connection: sqlite3.Connection, request: sqlite3.Row, error: Mapping[str, Any], requester: Mapping[str, str | None]
) -> str:
    """担当は元の会話へ戻り、交代を頼んだ側の待機に入らない。
    頼んだ側へは、失敗した起動と同じ、閉じた担当の知らせで届ける。 pyfltr: allow-comment(判断の理由)
    """
    selected = agent(connection, request["agent_id"])
    assert selected is not None
    refused, moment = new_agent_id(), now()
    values = {
        **requester,
        "id": refused,
        "cwd": selected["cwd"],
        "caller": "{}",
        "plugin_root": selected["plugin_root"],
        "state": "closed",
        "row": json.dumps({**json.loads(selected["row"]), "session_id": refused, "status": "starting"}, ensure_ascii=False),
        "created_at": moment,
        "updated_at": moment,
    }
    connection.execute(
        f"INSERT INTO agents({', '.join(values)}) VALUES({', '.join('?' * len(values))})",  # noqa: S608 -- 列名はコードが決める
        tuple(values.values()),
    )
    opening = insert_message(connection, refused, "start", {"reply_awaited": True})
    _answer(connection, {opening: {"error": error}})
    return refused


def _failed_opening_key(request: sqlite3.Row) -> str:
    return f"failed-opening:{request['id']}"


def receive_failed_opening(connection: sqlite3.Connection, request_id: str, launcher: str) -> None:
    """起動の失敗を`start_status`で読んだ会話が、今も届け先である時だけ、同じ失敗の通知を既読にする。
    pyfltr: allow-comment(判断の理由)
    """
    with transaction(connection):
        request = submission(connection, request_id)
        if request is None or request["kind"] != "start":
            return
        if launched_by(connection, [launcher], request["agent_id"]):
            connection.execute(
                "UPDATE messages SET consumed_at=? WHERE dedup_key=? AND consumed_at IS NULL",
                (now(), _failed_opening_key(request)),
            )


def _answer(connection: sqlite3.Connection, answers: Answers) -> None:
    answers = dict(answers)
    for message_id, response in answers.items():
        request, error = message(connection, message_id), response.get("error")
        failed = request["kind"] == "replace" and error is not None and "session_id" not in response
        # 破棄で断った交代は、続ける会話がないので戻さない。 pyfltr: allow-comment(判断の理由)
        requester = _take_back_place(connection, request) if failed and error.get("type") != "Closed" else None
        _report_failed_opening(connection, request, error, requester)
        if _report_undelivered(connection, message_id, response):
            answers[message_id] = {**response, "reported": True}
    connection.executemany(
        "UPDATE messages SET response=?, consumed_at=? WHERE id=?",
        [(json.dumps(response, ensure_ascii=False), now(), message_id) for message_id, response in answers.items()],
    )


def update(
    connection: sqlite3.Connection,
    agent_id: str,
    *,
    answers: Answers | None = None,
    opening: int | None = None,
    synced: bool = True,
    **columns: Any,
) -> None:
    allowed = {"state", "conv_id", "resume", "row", "cwd", "engine_pid", "engine_start", "retry_at", "fail_count", "caller"}
    if unknown := columns.keys() - allowed:
        raise ValueError(f"agentsにない列: {sorted(unknown)}")
    values = {
        key: json.dumps(value, ensure_ascii=False) if key in {"resume", "row", "caller"} and value is not None else value
        for key, value in columns.items()
    }
    assignments = ", ".join(f"{key}=?" for key in values)
    with transaction(connection) if synced else _unsynced(connection):
        if (conversation := columns.get("conv_id")) is not None:
            _remember_conversation(connection, agent_id, conversation, opening)
        connection.execute(
            f"UPDATE agents SET {assignments}, updated_at=? WHERE id=?",  # noqa: S608 -- 列名は上の一覧に限る
            (*values.values(), now(), agent_id),
        )
        _answer(connection, answers or {})
        if columns.get("state") == "closed":
            _refuse_open_requests(connection, agent_id)


def _remember_conversation(connection: sqlite3.Connection, agent_id: str, conversation: str, opening: int | None) -> None:
    previous = agent(connection, agent_id)
    assert previous is not None
    connection.executemany(
        "INSERT OR IGNORE INTO conversations(conv_id, agent_id, opening_id) VALUES(?,?,?)",
        [(value, agent_id, number) for value, number in ((previous["conv_id"], None), (conversation, opening)) if value],
    )


def finish_turn(
    connection: sqlite3.Connection,
    agent_id: str,
    *,
    turn_seq: int,
    row: Mapping[str, Any],
    result: Mapping[str, Any] | None,
    state: State = "done",
    answers: Answers | None = None,
) -> None:
    with transaction(connection):
        yields = any(
            request["kind"] == "replace" and request["taken_by"] is None for request in open_requests(connection, agent_id)
        )
        connection.execute(
            "UPDATE agents SET state=?, row=?, engine_pid=NULL, engine_start=NULL, fail_count=0,"
            " retry_at=CASE WHEN ? AND retry_at IS NOT NULL THEN MAX(retry_at, ?) END, updated_at=? WHERE id=?",
            (state, json.dumps(row, ensure_ascii=False), yields, time.time() + GIVE_WAY_SECONDS, now(), agent_id),
        )
        if result is not None:
            _add_result(connection, agent_id, turn_seq, result)
        _answer(connection, answers or {})
        if state == "closed":
            _refuse_open_requests(connection, agent_id)


def add_result(connection: sqlite3.Connection, agent_id: str, turn_seq: int, result: Mapping[str, Any]) -> None:
    with transaction(connection):
        _add_result(connection, agent_id, turn_seq, result)


def _add_result(connection: sqlite3.Connection, agent_id: str, turn_seq: int, result: Mapping[str, Any]) -> None:
    key = f"result:{agent_id}:{turn_seq}"
    current = connection.execute(
        "SELECT conv_id FROM agents WHERE id=? AND EXISTS("
        "SELECT 1 FROM conversations WHERE agent_id=agents.id AND conv_id<>agents.conv_id)",
        (agent_id,),
    ).fetchone()
    if current is not None:
        key += f":{current['conv_id']}"
    connection.execute(
        "INSERT OR IGNORE INTO messages(agent_id, kind, body, turn_seq, dedup_key, created_at) VALUES(?,?,?,?,?,?)",
        (agent_id, "result", json.dumps(result, ensure_ascii=False), turn_seq, key, now()),
    )


def consume(connection: sqlite3.Connection, message_ids: Iterable[int], *, told: Iterable[str] = ()) -> None:
    """`told`は、結果のない終わりを伝えた印（`Children.silent`）。 pyfltr: allow-comment(連動先)"""
    with transaction(connection):
        connection.executemany("INSERT OR IGNORE INTO settings(key, value) VALUES(?,?)", [(mark, now()) for mark in told])
        connection.executemany(
            "UPDATE messages SET consumed_at=? WHERE id=? AND consumed_at IS NULL",
            [(now(), message_id) for message_id in message_ids],
        )


def prune(connection: sqlite3.Connection, state_root: pathlib.Path | None = None) -> None:
    limit = (datetime.datetime.now().astimezone() - RETENTION).isoformat()
    with transaction(connection):
        removed = [
            row
            for row in connection.execute(
                "SELECT * FROM agents WHERE state IN ('done','closed') AND updated_at<?", (limit,)
            ).fetchall()
            if not open_requests(connection, row["id"])
        ]
        logs = [conversation for row in removed for conversation in conversations(connection, row["id"])]
        for table, column in (("messages", "agent_id"), ("conversations", "agent_id"), ("agents", "id")):
            connection.executemany(f"DELETE FROM {table} WHERE {column}=?", [(row["id"],) for row in removed])  # noqa: S608 -- 表と列は固定
        connection.execute("DELETE FROM settings WHERE key LIKE 'announced:%' AND value<?", (limit,))
        for prefix in (REFUSAL_PREFIX, REFUSED_START_PREFIX):
            connection.execute("DELETE FROM settings WHERE key GLOB ? AND json_extract(value, '$.at')<?", (f"{prefix}*", limit))
    files = [_lock_path(lock_name(row["id"]), state_root) for row in removed]
    files += [_lock_path(f"report-{row['id']}", state_root) for row in removed]
    files += [event_log_path(conversation, engine, state_root) for conversation in logs for engine in ("agy", "opencode")]
    for path in files:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def set_setting(connection: sqlite3.Connection, key: str, value: str) -> None:
    with transaction(connection):
        connection.execute(
            "INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value)
        )
