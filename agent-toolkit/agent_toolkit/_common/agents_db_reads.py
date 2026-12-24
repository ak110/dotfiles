"""担当のDB（`agents_db`）の読み取りと、稼働・受け取りの判定。DBへは書かない。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any, Literal, NamedTuple

from agent_toolkit._common import delivery_class
from agent_toolkit._common.agents_db_storage import (
    connect,
    exists,
    snapshot,
)
from agent_toolkit._common.session_registry_state import ACTIVE_PHASES, Phase

ID_PREFIX = "a2-"
type State = Literal["starting", "active", "done", "closed"]
type Kind = Literal["start", "replace", "send", "interrupt", "close", "effort", "result", "notice"]
OPENINGS: tuple[Kind, ...] = ("start", "replace")
"""新しい会話を始める依頼。  pyfltr: allow-comment"""
STOPS: tuple[Kind, ...] = ("interrupt", "close")
OPEN_STATES: tuple[State, ...] = ("starting", "active")


def is_agent_id(value: object) -> bool:
    return isinstance(value, str) and value.startswith(ID_PREFIX)


def launched_by(connection: sqlite3.Connection, launchers: Iterable[str], agent_id: str | None = None) -> list[str]:
    """会話が起動し、別の担当の子ではない、破棄していない担当のIDを返す。  pyfltr: allow-comment"""
    names = sorted(set(launchers))
    rows = connection.execute(
        f"SELECT id FROM agents WHERE launcher IN ({','.join('?' * len(names))}) AND parent_id IS NULL AND state<>'closed'"  # noqa: S608
        " ORDER BY created_at",
        names,
    )
    return [row["id"] for row in rows if agent_id in {None, row["id"]}]


def stop_requested(connection: sqlite3.Connection, agent_id: str) -> bool:
    """中断か破棄を頼まれたことがあるかを返す。破棄の後は依頼を足せないため、答えは変わらない。  pyfltr: allow-comment"""
    return (
        connection.execute(
            "SELECT 1 FROM messages WHERE agent_id=? AND kind IN ('interrupt','close') LIMIT 1", (agent_id,)
        ).fetchone()
        is not None
    )


def message(connection: sqlite3.Connection, message_id: int) -> sqlite3.Row:
    return connection.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()


def agent(connection: sqlite3.Connection, agent_id: str) -> sqlite3.Row | None:
    return connection.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()


def has_work(connection: sqlite3.Connection, selected: sqlite3.Row) -> bool:
    return selected["state"] in OPEN_STATES or bool(open_requests(connection, selected["id"]))


def open_requests(connection: sqlite3.Connection, agent_id: str) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM messages WHERE agent_id=? AND consumed_at IS NULL"
        " AND kind IN ('start','replace','send','interrupt','close','effort')"
        " ORDER BY id",
        (agent_id,),
    ).fetchall()


def opening_request(connection: sqlite3.Connection, agent_id: str) -> int | None:
    """今の会話を始めた依頼の番号を返す。会話の一覧を書かない版の会話では、起動の依頼とする。  pyfltr: allow-comment

    取り込んだ会話（`adopt`）は依頼で始まっていないため、Noneを返す。
    """
    opened = connection.execute(
        "SELECT opening_id FROM conversations JOIN agents USING(conv_id) WHERE agents.id=? AND opening_id IS NOT NULL",
        (agent_id,),
    ).fetchone()
    if opened is not None:
        return opened["opening_id"]
    started = connection.execute("SELECT id FROM messages WHERE agent_id=? AND kind='start'", (agent_id,)).fetchone()
    return None if started is None else started["id"]


def owned(connection: sqlite3.Connection, owner_root: str, owner_writer: str | None = None) -> list[sqlite3.Row]:
    if owner_writer is None:
        return connection.execute("SELECT * FROM agents WHERE owner_root=? ORDER BY created_at", (owner_root,)).fetchall()
    return connection.execute(
        "SELECT * FROM agents WHERE owner_root=? AND owner_writer=? ORDER BY created_at", (owner_root, owner_writer)
    ).fetchall()


def children(connection: sqlite3.Connection, parent_id: str) -> list[sqlite3.Row]:
    return connection.execute("SELECT * FROM agents WHERE parent_id=? ORDER BY created_at", (parent_id,)).fetchall()


def public_row(connection: sqlite3.Connection, selected: sqlite3.Row) -> dict[str, Any]:
    """一覧・画面・上限の計数が読む形の1行を返す。項目は今の側の状態ファイルの行と同じにする。  pyfltr: allow-comment"""
    row = json.loads(selected["row"])
    row.update(
        session_id=selected["id"],
        owner_status_file=selected["owner_writer"],
        host_session_id=selected["parent_id"],
        conversation_id=selected["conv_id"],
        result_available=result_waiting(connection, selected["id"]),
    )
    if working(connection, selected):
        if row.get("status") not in {"starting", "running"}:
            row["status"] = "running"
    elif selected["state"] == "closed" and row.get("status") == "starting":
        # 会話が始まる前に閉じた担当には終わったturnがないため、起動の返答から終わり方を示す。  # pyfltr: allow-comment
        row["status"] = "interrupted" if stop_requested(connection, selected["id"]) else "failed"
        opening = opening_request(connection, selected["id"])
        response = None if opening is None else message(connection, opening)["response"]
        if response is not None and (error := json.loads(response).get("error")) is not None:
            row["error"] = {"message": error["message"]}
    return row


def rows(
    owner_root: str | None = None,
    state_root: pathlib.Path | None = None,
    *,
    owner_writer: str | None = None,
    parent_id: str | None = None,
    states: Iterable[State] = ("starting", "active", "done"),
) -> list[dict[str, Any]]:
    """公開用の行を返す。担当が一度も作られていなければ、DBを作らずに空を返す。  pyfltr: allow-comment"""
    if not exists(state_root):
        return []
    wanted = set(states)
    with connect(state_root) as connection, snapshot(connection):
        selected = (
            children(connection, parent_id)
            if parent_id is not None
            else connection.execute("SELECT * FROM agents WHERE state<>'closed' ORDER BY created_at").fetchall()
            if owner_root is None
            else owned(connection, owner_root, owner_writer)
        )
        return [public_row(connection, agent_row) for agent_row in selected if agent_row["state"] in wanted]


def read(agent_id: str, state_root: pathlib.Path | None = None) -> dict[str, Any] | None:
    if not exists(state_root):
        return None
    with connect(state_root) as connection, snapshot(connection):
        selected = agent(connection, agent_id)
        return None if selected is None else public_row(connection, selected)


def current_conversation(session_id: str) -> str:
    """担当のIDなら、会話の記録を探せる今の会話のIDを返す。ほかのIDはそのまま返す。  pyfltr: allow-comment"""
    if not is_agent_id(session_id):
        return session_id
    return (read(session_id) or {}).get("conversation_id") or session_id


def phase(connection: sqlite3.Connection, selected: sqlite3.Row) -> Phase:
    """担当の今の区分を返す。破棄は`STOPPED`、終わりは`ENDED`、ほかは`RUNNING`とする。  pyfltr: allow-comment

    終わりは、担当のロックを持つrunnerが書いた時だけ成り立つ。runnerが落ちた担当は、次のrunnerが同じ会話を続けるため、
    ロックを持つプロセスがいない間も`RUNNING`であり、推定の終了（`INFERRED_END`）はない。
    終わった担当も、会話を動かす依頼（追送と交代）を受け取る前なら`RUNNING`とする。
    中断・破棄・effortの変更は、終わった担当の会話を動かさない。
    """
    if selected["state"] == "closed":
        return Phase.STOPPED
    resumes = any(request["kind"] in {"send", "replace"} for request in open_requests(connection, selected["id"]))
    return Phase.RUNNING if selected["state"] in OPEN_STATES or resumes else Phase.ENDED


def working(connection: sqlite3.Connection, selected: sqlite3.Row) -> bool:
    return phase(connection, selected) in ACTIVE_PHASES


def result_waiting(connection: sqlite3.Connection, agent_id: str) -> bool:
    """`atk agents wait`がまだ渡していない結果があるかを返す。  pyfltr: allow-comment"""
    return any(report["kind"] == "result" for report in pending_reports(connection, [agent_id]))


def awaited(connection: sqlite3.Connection, selected: sqlite3.Row) -> bool:
    """動いているか、渡していない結果か通知が残り、`atk agents wait`で受け取るものがあるかを返す。  pyfltr: allow-comment"""
    return working(connection, selected) or bool(pending_reports(connection, [selected["id"]]))


def receivable(
    root: str | None, writer: str | None, recipient: str | None, state_root: pathlib.Path | None = None, *, parent: str | None
) -> dict[str, bool]:
    """結果が会話の`atk agents wait`へ届く担当のIDと、受け取るものが残るか（`awaited`）を返す。  pyfltr: allow-comment

    届け先は交代と引き取りで替わるため、起動した時の記録でなく、今の行から選ぶ。
    `parent`は、頼む会話がrunnerの担当の時の、担当のIDである。
    """
    if not exists(state_root):
        return {}
    with connect(state_root) as connection, snapshot(connection):
        if parent is not None:
            # runnerの担当は、エンジンごとの会話の印によらず、自分が起動した子だけを待つ。  # pyfltr: allow-comment
            selected = children(connection, parent)
        else:
            # 起動の後に会話のルートが替わっても、起動した会話そのものが受け取れる。  # pyfltr: allow-comment
            selected = connection.execute(
                "SELECT * FROM agents WHERE owner_root=? AND owner_writer=? OR launcher=? ORDER BY created_at",
                (root, writer, recipient),
            ).fetchall()
        return {row["id"]: awaited(connection, row) for row in selected}


def agent_of_conversation(connection: sqlite3.Connection, conversation: str) -> sqlite3.Row | None:
    """今か前の会話のIDから担当を引く。  pyfltr: allow-comment"""
    return connection.execute(
        "SELECT * FROM agents WHERE conv_id=? OR id IN (SELECT agent_id FROM conversations WHERE conv_id=?)",
        (conversation, conversation),
    ).fetchone()


def conversations(connection: sqlite3.Connection, agent_id: str) -> tuple[str, ...]:
    """担当の今の会話と、交代の前の会話のIDを返す。  pyfltr: allow-comment"""
    return tuple(
        row["conv_id"]
        for row in connection.execute(
            "SELECT conv_id FROM agents WHERE id=? AND conv_id IS NOT NULL"
            " UNION SELECT conv_id FROM conversations WHERE agent_id=?",
            (agent_id, agent_id),
        )
    )


def records_conversations(connection: sqlite3.Connection, selected: sqlite3.Row) -> bool:
    """今の会話を、会話の一覧を書く版のrunnerが動かしているかを返す。  pyfltr: allow-comment"""
    return connection.execute("SELECT 1 FROM conversations WHERE conv_id=?", (selected["conv_id"],)).fetchone() is not None


def seat(session_id: str, state_root: pathlib.Path | None = None) -> str | None:
    """担当のIDか、担当の会話のIDから、担当のIDを返す。runnerの担当でなければNoneを返す。  pyfltr: allow-comment"""
    if is_agent_id(session_id):
        return session_id
    if not exists(state_root):
        return None
    with connect(state_root) as connection:
        selected = agent_of_conversation(connection, session_id)
        return None if selected is None else selected["id"]


def same_worker(session_id: str, state_root: pathlib.Path | None = None) -> frozenset[str]:
    """同じ担当の今と前の会話を返す。起動元と所有は会話のIDで残るため、交代の後もこの集まりで照らす。  pyfltr: allow-comment"""
    if (agent_id := seat(session_id, state_root)) is None:
        return frozenset({session_id})
    with connect(state_root) as connection:
        return frozenset({session_id, *conversations(connection, agent_id)})


def with_conversations(session_ids: Iterable[str], state_root: pathlib.Path | None = None) -> frozenset[str]:
    """担当のIDに、その担当の今と前の会話のIDを加える。担当でないIDはそのまま返す。  pyfltr: allow-comment"""
    found = set(session_ids)
    agents = [value for value in found if is_agent_id(value)]
    if agents and exists(state_root):
        with connect(state_root) as connection:
            for agent_id in agents:
                found.update(conversations(connection, agent_id))
    return frozenset(found)


class Launched(NamedTuple):
    """起動した会話から見た担当。  pyfltr: allow-comment"""

    agent_id: str
    conversation_id: str | None
    conversations: tuple[str, ...]
    launcher: str | None
    cwd: str
    label: str
    prompt: str
    state: State
    working: bool
    awaited: bool


def launched(state_root: pathlib.Path | None = None) -> list[Launched]:
    """登録簿の代わりに、担当と起動した会話の対応を返す。  pyfltr: allow-comment"""
    if not exists(state_root):
        return []
    with connect(state_root) as connection, snapshot(connection):
        return [
            Launched(
                row["id"],
                row["conv_id"],
                conversations(connection, row["id"]),
                row["launcher"],
                row["cwd"],
                json.loads(row["row"]).get("label") or "",
                json.loads(row["row"]).get("prompt") or "",
                row["state"],
                working(connection, row),
                awaited(connection, row),
            )
            for row in connection.execute("SELECT * FROM agents ORDER BY created_at").fetchall()
        ]


def pending_reports(connection: sqlite3.Connection, agent_ids: Iterable[str]) -> list[sqlite3.Row]:
    return [
        row
        for agent_id in agent_ids
        for row in connection.execute(
            "SELECT * FROM messages WHERE agent_id=? AND consumed_at IS NULL AND kind IN ('result','notice') ORDER BY id",
            (agent_id,),
        )
    ]


def runnable(connection: sqlite3.Connection, moment: float) -> list[sqlite3.Row]:
    """runnerが要る担当を返す。動作中かは呼び出し側がロックで確かめる。  pyfltr: allow-comment

    中断と破棄は、再試行の時刻を待たずに対象にする。
    """
    return connection.execute(
        "SELECT * FROM agents WHERE state<>'closed' AND ("
        " (state IN ('starting','active') AND (retry_at IS NULL OR retry_at<=?))"
        " OR EXISTS(SELECT 1 FROM messages WHERE agent_id=agents.id AND consumed_at IS NULL"
        "   AND (kind IN ('interrupt','close')"
        "        OR (kind IN ('start','replace','send') AND (agents.retry_at IS NULL OR agents.retry_at<=?))))"
        ") ORDER BY created_at",
        (moment, moment),
    ).fetchall()


type DeliveryMark = Literal["reserved", "accepted", "unconfirmed", "not_delivered"]
"""追送の配送の状態。管理サービスの配送の記録と同じ値を使う。  pyfltr: allow-comment"""


def delivery_mark(request: sqlite3.Row, response: Mapping[str, Any]) -> DeliveryMark:
    """追送が担当へ渡ったかを、確定した返答から決める。  pyfltr: allow-comment"""
    delivery, error = response.get("delivery"), response.get("error") or {}
    if delivery in {"steered", "reply_started", "queued"}:
        return "accepted"
    refused = (
        request["taken_by"] is None
        or error.get("type") in {"Closed", "Revoked"}
        or error.get("delivery_class") in {delivery_class.RESENDABLE, delivery_class.REJECTED}
        or delivery not in {None, "reply_ambiguous"}
    )
    return "not_delivered" if refused else "unconfirmed"


def sent_mark(request: sqlite3.Row) -> DeliveryMark:
    """保存した追送の、今の配送の状態を返す。  pyfltr: allow-comment"""
    return "reserved" if request["consumed_at"] is None else delivery_mark(request, json.loads(request["response"]))


def sent(connection: sqlite3.Connection, dedup_key: str) -> sqlite3.Row | None:
    return connection.execute("SELECT * FROM messages WHERE dedup_key=?", (dedup_key,)).fetchone()
