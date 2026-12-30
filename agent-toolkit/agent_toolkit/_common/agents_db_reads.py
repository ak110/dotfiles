from __future__ import annotations

import dataclasses
import json
import pathlib
import sqlite3
from collections.abc import Collection, Iterable, Mapping
from typing import Any, Literal, NamedTuple

from agent_toolkit._common import delegated_session
from agent_toolkit._common.agents_db_storage import (
    connect,
    exists,
    snapshot,
)
from agent_toolkit._common.session_ids import is_agent_id
from agent_toolkit._common.session_registry_state import ACTIVE_PHASES, Phase

type State = Literal["starting", "active", "done", "closed"]
type Kind = Literal["start", "replace", "send", "interrupt", "close", "effort", "result", "notice"]
OPENINGS: tuple[Kind, ...] = ("start", "replace")
STOPS: tuple[Kind, ...] = ("interrupt", "close")
_REPORTS: frozenset[Kind] = frozenset({"result", "notice"})
OPEN_STATES: tuple[State, ...] = ("starting", "active")
_PLACE = "id, state, launcher, parent_id, conv_id, owner_root, owner_writer, cwd, created_at"
_LISTED = "agents INDEXED BY agents_listing"
_UNSETTLED = (
    "(SELECT id AS unsettled FROM agents WHERE state IN ('starting','active')"
    " UNION SELECT agent_id FROM messages WHERE consumed_at IS NULL) CROSS JOIN agents ON agents.id=unsettled"
)
"""動作中か、未処理の依頼か未受領の結果がある担当。`CROSS JOIN`は、この少数の担当から読む順番を固定する。

順番を任せると、所有者の索引から始めて、終わった担当の行の本体まで読む。 pyfltr: allow-comment(判断の理由)
"""

_FAILED_OPENING = (
    "(agents.state='closed'"
    " AND EXISTS(SELECT 1 FROM messages WHERE agent_id=agents.id AND consumed_at IS NULL AND kind='notice')"
    " AND NOT EXISTS(SELECT 1 FROM messages WHERE agent_id=agents.id AND kind='result')"
    " AND EXISTS(SELECT 1 FROM messages WHERE agent_id=agents.id AND kind='start'"
    "   AND json_extract(response, '$.error') IS NOT NULL AND json_extract(response, '$.session_id') IS NULL))"
)
"""起動に失敗して閉じ、失敗の通知が未読の担当。

`closed`には破棄した担当も入る。破棄した側は終わりを知っているため、未読の結果が残っていても知らせない。
起動の失敗だけで閉じた担当は、終わったターンがないため`result`を持たない。続けて失敗して終わった担当は、破棄されて初めて閉じる。
pyfltr: allow-comment(判断の理由)
"""
_SILENT = (
    "SELECT * FROM (SELECT id, updated_at, json_extract(row, '$.turn_seq') AS turn, json_extract(row, '$.finalized_at') AS ended,"
    " 'announced:silent:' || id || ':' || json_extract(row, '$.turn_seq') || ':' || ifnull(json_extract(row, '$.finalized_at'), '') AS mark"
    " FROM agents WHERE parent_id=? AND state IN ('done','closed')"
    " AND EXISTS(SELECT 1 FROM messages WHERE agent_id=agents.id AND kind IN ('interrupt','close'))"
    " AND EXISTS(SELECT 1 FROM messages WHERE agent_id=agents.id AND kind IN ('start','replace','send'))) AS stopped"
    " WHERE NOT EXISTS(SELECT 1 FROM settings WHERE key=mark)"
    " AND NOT EXISTS(SELECT 1 FROM messages WHERE agent_id=stopped.id AND kind='result' AND turn_seq=turn"
    " AND json_extract(body, '$.finalized_at') IS ended)"
)
"""止められて結果を残さずに終わり、まだ伝えていない担当。

止めるのと同時に完了したターンや、会話が始まる前に止められた起動も、結果は止めた側だけに返るため、状態は見ない。
会話を引き取っただけの担当は、終わったターンの結果の行を持たないので除く。
止めた側だけが終わりを知るため、親が待っていれば伝える。印は終わりごとに分け、動き直して再び止められた時は改めて伝える。
`settings`に置くと、表の形を変えずに済み、印を知らないバージョンのプロセスも同じDBを使える。
pyfltr: allow-comment(判断の理由)
"""
_LEFT = f"(agents.state<>'closed' OR {_FAILED_OPENING})"


def launched_by(
    connection: sqlite3.Connection, launchers: Iterable[str], agent_id: str | None = None, *, successor: str | None = None
) -> list[sqlite3.Row]:
    """`successor`は引き取る側の担当で、自身とその親は、親子の対応が輪にならないよう除く。
    pyfltr: allow-comment(判断の理由)
    """
    names, parents = _former_launchers(connection, launchers)
    marks = ",".join("?" * len(names))
    found = connection.execute(
        f"SELECT {_PLACE} FROM agents WHERE (launcher IN ({marks}) AND parent_id IS NULL"  # noqa: S608
        f" OR parent_id IN ({','.join('?' * len(parents))})) AND {_LEFT} ORDER BY created_at",
        (*names, *parents),
    ).fetchall()
    lineage = _lineage(connection, successor)
    return [row for row in found if row["id"] not in lineage and agent_id in {None, row["id"]}]


def requested_away(
    connection: sqlite3.Connection, launchers: Iterable[str], agent_id: str | None = None, *, successor: str | None = None
) -> list[str]:
    """交代の受付で持ち主が替わり、始まらなければ`launchers`へ戻る担当。 pyfltr: allow-comment(判断の理由)"""
    names, parents = _former_launchers(connection, launchers)
    lineage = _lineage(connection, successor)
    found = []
    for request in connection.execute("SELECT agent_id, body FROM messages WHERE kind='replace' AND consumed_at IS NULL"):
        place = json.loads(request["body"]).get("place")
        if place is None or request["agent_id"] in lineage or agent_id not in {None, request["agent_id"]}:
            continue
        if place["parent_id"] in parents or place["parent_id"] is None and place["launcher"] in names:
            found.append(request["agent_id"])
    return found


def _former_launchers(connection: sqlite3.Connection, launchers: Iterable[str]) -> tuple[list[str], list[str]]:
    names = sorted(set(launchers))
    parents = [name for name in names if is_agent_id(name)]
    parents += [row["id"] for name in names if (row := agent_of_conversation(connection, name)) is not None]
    return names, parents


def _lineage(connection: sqlite3.Connection, successor: str | None) -> set[str]:
    lineage: set[str] = set()
    while successor is not None and successor not in lineage:
        lineage.add(successor)
        selected = agent(connection, successor)
        successor = None if selected is None else selected["parent_id"]
    return lineage


def stop_requested(connection: sqlite3.Connection, agent_id: str) -> bool:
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
    opened = connection.execute(
        "SELECT opening_id FROM conversations JOIN agents USING(conv_id) WHERE agents.id=? AND opening_id IS NOT NULL",
        (agent_id,),
    ).fetchone()
    if opened is not None:
        return opened["opening_id"]
    started = connection.execute("SELECT id FROM messages WHERE agent_id=? AND kind='start'", (agent_id,)).fetchone()
    return None if started is None else started["id"]


def owned(
    connection: sqlite3.Connection, owner_root: str, owner_writer: str | None = None, *, only: Collection[str] | None = None
) -> list[sqlite3.Row]:
    condition, values = "owner_root=?", [owner_root]
    if owner_writer is not None:
        condition, values = f"{condition} AND owner_writer=?", [*values, owner_writer]
    if only is None:
        return _places(connection, condition, values)
    # `+`で所有者の索引を使わせず、指定した担当の行だけを読む。 pyfltr: allow-comment(外部制約)
    marks = ",".join("?" * len(only))
    return _places(connection, f"+{condition} AND id IN ({marks})", [*values, *only], source="agents")


def children(connection: sqlite3.Connection, parent_id: str, *, unsettled: bool = False) -> list[sqlite3.Row]:
    return _places(connection, "parent_id=?", (parent_id,), source=_UNSETTLED if unsettled else _LISTED)


@dataclasses.dataclass(frozen=True)
class Children:
    working: frozenset[str] = frozenset()
    reported: frozenset[str] = frozenset()
    noticed: frozenset[str] = frozenset()
    since: Mapping[str, str] = dataclasses.field(default_factory=dict)
    silent: Mapping[str, str] = dataclasses.field(default_factory=dict)

    @property
    def ended(self) -> frozenset[str]:
        return self.reported.union(self.silent)


def child_view(connection: sqlite3.Connection, parent_id: str, *, sent: Collection[int] = ()) -> Children:
    """同じ時点の値がそろうよう、`snapshot`の中で呼ぶ。 pyfltr: allow-comment(連動先)"""
    working_ids, noticed = set(), set()
    since: dict[str, str] = {}
    for child in children(connection, parent_id, unsettled=True):
        reports = [
            report
            for report in connection.execute(
                "SELECT id, kind, created_at FROM messages"
                " WHERE agent_id=? AND consumed_at IS NULL AND kind IN ('result','notice') ORDER BY id",
                (child["id"],),
            )
            if report["id"] not in sent
        ]
        if any(report["kind"] == "notice" for report in reports):
            noticed.add(child["id"])
        if working(connection, child):
            working_ids.add(child["id"])
        elif reports:
            since[child["id"]] = reports[0]["created_at"]
    reported, silent = frozenset(since), {}
    for child in connection.execute(_SILENT, (parent_id,)):
        if child["id"] not in working_ids:
            silent[child["id"]] = child["mark"]
            since.setdefault(child["id"], child["updated_at"])
    return Children(frozenset(working_ids), reported, frozenset(noticed), since, silent)


def unsettled(connection: sqlite3.Connection, parent_id: str | None = None) -> list[sqlite3.Row]:
    if parent_id is None:
        return _places(connection, _LEFT, source=_UNSETTLED)
    return _places(connection, f"parent_id=? AND {_LEFT}", (parent_id,), source=_UNSETTLED)


def _places(
    connection: sqlite3.Connection, condition: str, values: Iterable[object] = (), *, source: str = _LISTED
) -> list[sqlite3.Row]:
    return connection.execute(
        f"SELECT {_PLACE} FROM {source} WHERE {condition} ORDER BY created_at",  # noqa: S608 -- 条件はコードが決める
        tuple(values),
    ).fetchall()


def unread_kinds(connection: sqlite3.Connection) -> dict[str, frozenset[Kind]]:
    found: dict[str, set[Kind]] = {}
    for row in connection.execute("SELECT agent_id, kind FROM messages WHERE consumed_at IS NULL"):
        found.setdefault(row["agent_id"], set()).add(row["kind"])
    return {agent_id: frozenset(kinds) for agent_id, kinds in found.items()}


def public_status(
    connection: sqlite3.Connection, selected: sqlite3.Row | Mapping[str, Any], recorded: str | None
) -> str | None:
    live = recorded in {"starting", "running"}
    if selected["state"] == "closed":
        # 起動に失敗して閉じた担当には終わったターンがなく、行に動作中の状態が残る。 pyfltr: allow-comment(判断の理由)
        return recorded if not live else "interrupted" if stop_requested(connection, selected["id"]) else "failed"
    if selected["state"] == "done" and any(
        request["kind"] == "replace" for request in open_requests(connection, selected["id"])
    ):
        # 新しい会話が始まる前に、前の会話の終わりを担当の終わりと見せない。 pyfltr: allow-comment(判断の理由)
        return "starting"
    return "running" if working(connection, selected) and not live else recorded


def public_row(
    connection: sqlite3.Connection, selected: sqlite3.Row | Mapping[str, Any], recorded_row: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    row = json.loads(selected["row"]) if recorded_row is None else dict(recorded_row)
    try:
        caller_raw = selected["caller"]
    except KeyError, IndexError:
        caller_raw = None
    if isinstance(caller_raw, str) and caller_raw:
        try:
            caller_data = json.loads(caller_raw)
        except ValueError:
            caller_data = None
        if isinstance(caller_data, dict):
            display_parent = caller_data.get("display_parent_id")
            if isinstance(display_parent, str) and display_parent:
                row["display_parent_id"] = display_parent
    row.update(
        session_id=selected["id"],
        owner_status_file=selected["owner_writer"],
        host_session_id=selected["parent_id"],
        conversation_id=selected["conv_id"],
        result_available=result_waiting(connection, selected["id"]),
    )
    recorded = row.get("status")
    row["status"] = public_status(connection, selected, recorded)
    if selected["state"] == "closed" and row["status"] != recorded:
        # 終わったターンがないため、終わり方は起動の返答から示す。 pyfltr: allow-comment(判断の理由)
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
    only: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    if not exists(state_root):
        return []
    wanted = set(states)
    with connect(state_root) as connection, snapshot(connection):
        selected = (
            children(connection, parent_id)
            if parent_id is not None
            else owned(connection, owner_root, owner_writer, only=only)
            if owner_root is not None
            else _places(connection, f"state IN ({','.join('?' * len(wanted - {'closed'}))})", sorted(wanted - {"closed"}))
        )
        return [public_row(connection, _full(connection, place["id"])) for place in selected if place["state"] in wanted]


def agents_all_in(states: Collection[State], written: Iterable[str], state_root: pathlib.Path | None = None) -> list[str]:
    """IDの先頭だけの表記も受け取り、指しうる担当が全部`states`にある表記を返す。 pyfltr: allow-comment(判断の理由)"""
    if not (idents := list(written)) or not exists(state_root):
        return []
    query = (
        "SELECT COUNT(*) AS found, COALESCE(SUM(state IN (SELECT value FROM json_each(?))), 0) AS matched"
        " FROM agents WHERE id GLOB ? || '*'"
    )
    with connect(state_root) as connection:
        counted = {ident: connection.execute(query, (json.dumps(list(states)), ident)).fetchone() for ident in idents}
    return [ident for ident, row in counted.items() if row["found"] and row["found"] == row["matched"]]


def rows_by_owner(
    state_root: pathlib.Path | None = None, *, unsettled: bool, owner_root: str | None = None
) -> dict[str, list[dict[str, Any]]]:
    """会話ごとの担当の行を、1回の接続で全部の会話の分だけ読む。

    `unsettled`では、動作中か、未処理の依頼か未受領の結果がある担当だけを読む。 pyfltr: allow-comment(判断の理由)
    """
    found: dict[str, list[dict[str, Any]]] = {}
    if not exists(state_root):
        return found
    with connect(state_root) as connection, snapshot(connection):
        condition = "state<>'closed'"
        if owner_root is not None:
            condition += " AND owner_root=?"
        for place in _places(
            connection, condition, () if owner_root is None else (owner_root,), source=_UNSETTLED if unsettled else _LISTED
        ):
            found.setdefault(place["owner_root"], []).append(public_row(connection, _full(connection, place["id"])))
    return found


def ancestor_rows(
    identifiers: Iterable[str], state_root: pathlib.Path | None = None
) -> dict[str, tuple[str, dict[str, Any], tuple[str, ...]]]:
    """一覧に載っていない親を、指定されたIDの系統だけ既存DBからたどる。 pyfltr: allow-comment(判断の理由)"""
    found: dict[str, tuple[str, dict[str, Any], tuple[str, ...]]] = {}
    if not exists(state_root):
        return found
    pending = [value for value in identifiers if value]
    seen: set[str] = set()
    with connect(state_root) as connection, snapshot(connection):
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            selected = agent(connection, current) if is_agent_id(current) else agent_of_conversation(connection, current)
            if selected is None:
                continue
            agent_id = selected["id"]
            if agent_id in found:
                continue
            row = public_row(connection, selected)
            convs = conversations(connection, agent_id)
            found[agent_id] = (selected["owner_root"], row, convs)
            for next_id in (
                selected["parent_id"],
                row.get("display_parent_id"),
                selected["owner_root"],
            ):
                if isinstance(next_id, str) and next_id and next_id not in seen:
                    pending.append(next_id)
    return found


def owners(state_root: pathlib.Path | None = None) -> set[tuple[str, str, str]]:
    if not exists(state_root):
        return set()
    with connect(state_root) as connection:
        found = connection.execute(
            f"SELECT DISTINCT owner_root, owner_writer, parent_id FROM {_LISTED}"  # noqa: S608
            " WHERE parent_id IS NOT NULL AND state<>'closed'"
        ).fetchall()
    return {(row["owner_root"], row["owner_writer"], row["parent_id"]) for row in found}


def _full(connection: sqlite3.Connection, agent_id: str) -> sqlite3.Row:
    selected = agent(connection, agent_id)
    assert selected is not None
    return selected


def read(agent_id: str, state_root: pathlib.Path | None = None) -> dict[str, Any] | None:
    if not exists(state_root):
        return None
    with connect(state_root) as connection, snapshot(connection):
        selected = agent(connection, agent_id)
        return None if selected is None else public_row(connection, selected)


def current_conversation(session_id: str) -> str:
    if not is_agent_id(session_id):
        return session_id
    return (read(session_id) or {}).get("conversation_id") or session_id


def phase(connection: sqlite3.Connection, selected: sqlite3.Row | Mapping[str, Any]) -> Phase:
    return _phase(selected["state"], (request["kind"] for request in open_requests(connection, selected["id"])))


def _phase(state: State, unread: Iterable[Kind]) -> Phase:
    if state == "closed":
        return Phase.STOPPED
    resumes = not {"send", "replace"}.isdisjoint(unread)
    return Phase.RUNNING if state in OPEN_STATES or resumes else Phase.ENDED


def working(connection: sqlite3.Connection, selected: sqlite3.Row | Mapping[str, Any]) -> bool:
    return phase(connection, selected) in ACTIVE_PHASES


def is_working(state: State, unread: Iterable[Kind]) -> bool:
    return _phase(state, unread) in ACTIVE_PHASES


def result_waiting(connection: sqlite3.Connection, agent_id: str) -> bool:
    return any(report["kind"] == "result" for report in pending_reports(connection, [agent_id]))


def awaited(state: State, unread: Iterable[Kind]) -> bool:
    kinds = frozenset(unread)
    return is_working(state, kinds) or not kinds.isdisjoint(_REPORTS)


def receivable(
    root: str | None, writer: str | None, recipient: str | None, state_root: pathlib.Path | None = None, *, parent: str | None
) -> dict[str, bool]:
    """受け取る側に届く担当の全部と、待つものが残るか。待つ担当だけでよければ`awaited_agents`を使う。
    pyfltr: allow-comment(判断の理由)
    """
    return _receivable(root, writer, recipient, state_root, parent, unsettled=False)


def awaited_agents(
    root: str | None, writer: str | None, recipient: str | None, state_root: pathlib.Path | None = None, *, parent: str | None
) -> list[str]:
    found = _receivable(root, writer, recipient, state_root, parent, unsettled=True)
    return [agent_id for agent_id, waited in found.items() if waited]


def unsettled_children(parent_id: str, state_root: pathlib.Path | None = None) -> list[dict[str, Any]]:
    if not exists(state_root):
        return []
    with connect(state_root) as connection, snapshot(connection):
        unread = unread_kinds(connection)
        return [
            public_row(connection, _full(connection, row["id"]))
            for row in unsettled(connection, parent_id)
            if awaited(row["state"], unread.get(row["id"], ()))
        ]


def parents_ended(state_root: pathlib.Path | None = None) -> dict[str, str]:
    if not exists(state_root):
        return {}
    with connect(state_root) as connection, snapshot(connection):
        return {row["id"]: row["parent_id"] for row in _orphans(connection)}


def orphaned_failures(owner_root: str, state_root: pathlib.Path | None = None) -> list[dict[str, Any]]:
    """親が終わり、起動の失敗が誰にも届いていない担当。閉じているため`atk agents list`には出ない。
    pyfltr: allow-comment(判断の理由)
    """
    if not exists(state_root):
        return []
    with connect(state_root) as connection, snapshot(connection):
        return [
            public_row(connection, _full(connection, row["id"]))
            for row in _orphans(connection)
            if row["state"] == "closed" and row["owner_root"] == owner_root
        ]


def _orphans(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return [
        row
        for row in unsettled(connection)
        if row["parent_id"] is not None
        and (parent := agent(connection, row["parent_id"])) is not None
        and not working(connection, parent)
    ]


def last_requests(agent_ids: Collection[str], state_root: pathlib.Path | None = None) -> list[tuple[str, int | None]]:
    if not agent_ids or not exists(state_root):
        return []
    kinds = (*OPENINGS, "send")
    query = f"SELECT MAX(id) AS id FROM messages WHERE agent_id=? AND kind IN ({','.join('?' * len(kinds))})"  # noqa: S608
    with connect(state_root) as connection:
        return [(agent_id, connection.execute(query, (agent_id, *kinds)).fetchone()["id"]) for agent_id in agent_ids]


def _receivable(
    root: str | None,
    writer: str | None,
    recipient: str | None,
    state_root: pathlib.Path | None,
    parent: str | None,
    *,
    unsettled: bool,
) -> dict[str, bool]:
    if not exists(state_root):
        return {}
    with connect(state_root) as connection, snapshot(connection):
        if parent is not None:
            selected = children(connection, parent, unsettled=unsettled)
        else:
            owner = "(owner_root=? AND owner_writer=? OR launcher=?)"
            selected = _places(connection, owner, (root, writer, recipient), source=_UNSETTLED if unsettled else _LISTED)
        unread = unread_kinds(connection)
        return {row["id"]: awaited(row["state"], unread.get(row["id"], ())) for row in selected}


def agent_of_conversation(connection: sqlite3.Connection, conversation: str) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM agents WHERE conv_id=? OR id IN (SELECT agent_id FROM conversations WHERE conv_id=?)",
        (conversation, conversation),
    ).fetchone()


def conversations(connection: sqlite3.Connection, agent_id: str) -> tuple[str, ...]:
    return tuple(
        row["conv_id"]
        for row in connection.execute(
            "SELECT conv_id FROM agents WHERE id=? AND conv_id IS NOT NULL"
            " UNION SELECT conv_id FROM conversations WHERE agent_id=?",
            (agent_id, agent_id),
        )
    )


def conversation_history(agent_id: str, state_root: pathlib.Path | None = None) -> list[str]:
    if not exists(state_root):
        return []
    with connect(state_root) as connection:
        known = [
            row["conv_id"]
            for row in connection.execute("SELECT conv_id FROM conversations WHERE agent_id=? ORDER BY rowid", (agent_id,))
        ]
        return known or list(conversations(connection, agent_id))


def records_conversations(connection: sqlite3.Connection, selected: sqlite3.Row) -> bool:
    return connection.execute("SELECT 1 FROM conversations WHERE conv_id=?", (selected["conv_id"],)).fetchone() is not None


def seat(session_id: str, state_root: pathlib.Path | None = None) -> str | None:
    if is_agent_id(session_id):
        return session_id
    if not exists(state_root):
        return None
    with connect(state_root) as connection:
        selected = agent_of_conversation(connection, session_id)
        return None if selected is None else selected["id"]


def seated_conversations(state_root: pathlib.Path | None = None) -> frozenset[str]:
    if not exists(state_root):
        return frozenset()
    with connect(state_root) as connection:
        rows = connection.execute(
            "SELECT conv_id FROM agents WHERE conv_id IS NOT NULL UNION SELECT conv_id FROM conversations"
        )
        return frozenset(row["conv_id"] for row in rows)


def same_worker(session_id: str, state_root: pathlib.Path | None = None) -> frozenset[str]:
    if (agent_id := seat(session_id, state_root)) is None:
        return frozenset({session_id})
    with connect(state_root) as connection:
        return frozenset({session_id, *conversations(connection, agent_id)})


def with_conversations(session_ids: Iterable[str], state_root: pathlib.Path | None = None) -> frozenset[str]:
    found = set(session_ids)
    agents = [value for value in found if is_agent_id(value)]
    if agents and exists(state_root):
        with connect(state_root) as connection:
            for agent_id in agents:
                found.update(conversations(connection, agent_id))
    return frozenset(found)


class LaunchPlace(NamedTuple):
    agent_id: str
    launcher: str | None
    parent_id: str | None
    rerun_caller: str | None
    created_at: str
    conversations: tuple[tuple[str, str], ...]
    """始まった順の、会話のIDと始まった時刻。担当に会話が1つだけの時と、時刻が残らない時は空にする。
    pyfltr: allow-comment(判断の理由)
    """


def launch_places(state_root: pathlib.Path | None = None) -> list[LaunchPlace] | None:
    """破棄済みも含む全部の担当の、起動元と会話。DBがなければ`None`を返す。

    依頼の本文は大きいため、会話の始まりの時刻は、交代した担当の分だけを読む。 pyfltr: allow-comment(判断の理由)
    """
    if not exists(state_root):
        return None
    with connect(state_root) as connection, snapshot(connection):
        held: dict[str, dict[str, str]] = {}
        for row in connection.execute("SELECT agent_id, conv_id FROM conversations ORDER BY rowid"):
            held.setdefault(row["agent_id"], {})[row["conv_id"]] = ""
        for row in connection.execute(
            "SELECT conversations.agent_id, conv_id, coalesce(consumed_at, created_at) AS opened_at"
            " FROM conversations JOIN messages ON messages.id=opening_id WHERE conversations.agent_id IN"
            " (SELECT agent_id FROM conversations GROUP BY agent_id HAVING count(*)>1)"
        ):
            held[row["agent_id"]][row["conv_id"]] = row["opened_at"]
        found = connection.execute(
            "SELECT id, launcher, parent_id, conv_id, created_at, json_extract(caller, ?) AS rerun_caller"
            " FROM agents ORDER BY created_at, id",
            (f"$.environment.{delegated_session.RERUN_CALLER}",),
        ).fetchall()
    return [
        LaunchPlace(
            row["id"],
            row["launcher"],
            row["parent_id"],
            row["rerun_caller"],
            row["created_at"],
            tuple((held.get(row["id"]) or ({} if row["conv_id"] is None else {row["conv_id"]: ""})).items()),
        )
        for row in found
    ]


def launch_marks(state_root: pathlib.Path | None = None) -> tuple[object, ...] | None:
    """`launch_places`の答えが変わると変わる値を、索引だけから読む。

    起動元の一部（`caller`）は索引にない。書き換わるのは交代の受付と取り消しだけで、未処理の交代も同時に変わる。
    取り消しと再依頼が続いても見分けるため、依頼の番号も読む。
    pyfltr: allow-comment(判断の理由)
    """
    if not exists(state_root):
        return None
    with connect(state_root) as connection, snapshot(connection):
        connection.row_factory = None
        return tuple(
            connection.execute(query).fetchall()
            for query in (
                f"SELECT id, launcher, parent_id, conv_id FROM {_LISTED} ORDER BY created_at, id",  # noqa: S608
                "SELECT max(rowid), count(*) FROM conversations",
                "SELECT id, agent_id, kind FROM messages WHERE consumed_at IS NULL AND kind IN ('start','replace')",
            )
        )


class Launched(NamedTuple):
    agent_id: str
    conversation_id: str | None
    conversations: tuple[str, ...]
    launcher: str | None
    parent_id: str | None
    cwd: str
    state: State
    working: bool
    awaited: bool


def launched(state_root: pathlib.Path | None = None) -> list[Launched]:
    if not exists(state_root):
        return []
    with connect(state_root) as connection, snapshot(connection):
        listed = _places(connection, "1")
        unread = unread_kinds(connection)
        held: dict[str, set[str]] = {}
        for row in connection.execute("SELECT agent_id, conv_id FROM conversations"):
            held.setdefault(row["agent_id"], set()).add(row["conv_id"])
        return [
            Launched(
                row["id"],
                row["conv_id"],
                tuple(sorted(held.get(row["id"], set()) | ({row["conv_id"]} - {None}))),
                row["launcher"],
                row["parent_id"],
                row["cwd"],
                row["state"],
                is_working(row["state"], unread.get(row["id"], ())),
                awaited(row["state"], unread.get(row["id"], ())),
            )
            for row in listed
        ]


def working_environment(launcher: str, name: str, state_root: pathlib.Path | None = None) -> list[str]:
    if not exists(state_root):
        return []
    with connect(state_root) as connection, snapshot(connection):
        return [
            row["value"]
            for row in connection.execute(
                f"SELECT id, state, json_extract(caller, ?) AS value FROM {_UNSETTLED} WHERE launcher=? AND state<>'closed'",  # noqa: S608
                (f"$.environment.{name}", launcher),
            )
            if row["value"] and working(connection, row)
        ]


def launch_text(
    name: Literal["label", "prompt"], agent_ids: Iterable[str], state_root: pathlib.Path | None = None
) -> dict[str, str]:
    if not (wanted := sorted(set(agent_ids))) or not exists(state_root):
        return {}
    with connect(state_root) as connection:
        found = {agent_id: agent(connection, agent_id) for agent_id in wanted}
    return {agent_id: json.loads(row["row"]).get(name) or "" for agent_id, row in found.items() if row is not None}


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
    return connection.execute(
        f"SELECT id, plugin_root, state FROM {_UNSETTLED} WHERE state<>'closed' AND ("  # noqa: S608
        " (state IN ('starting','active') AND (retry_at IS NULL OR retry_at<=?))"
        " OR EXISTS(SELECT 1 FROM messages WHERE agent_id=agents.id AND consumed_at IS NULL"
        "   AND (kind IN ('interrupt','close')"
        "        OR (kind IN ('start','replace','send','effort') AND (agents.retry_at IS NULL OR agents.retry_at<=?))))"
        ") ORDER BY created_at",
        (moment, moment),
    ).fetchall()


def sent(connection: sqlite3.Connection, dedup_key: str) -> sqlite3.Row | None:
    return connection.execute("SELECT * FROM messages WHERE dedup_key=?", (dedup_key,)).fetchone()
