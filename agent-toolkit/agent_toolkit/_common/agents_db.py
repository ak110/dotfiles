"""1担当1プロセス（runner）で動く担当の状態を持つ、ホストに1つのDB。  pyfltr: allow-comment

担当の状態・依頼・結果の置き場所はこのDBだけで、登録簿や状態ファイルへは写さない。
担当のプロセスが生きているかは、runnerが保持するOSのロックで判定する。プロセスが終わればOSが必ず放すため、
PIDの再利用、心拍の遅れ、別の名前空間からの照会で判定を誤らない。

`agents`の状態を変えるのは、その担当のロックを持つrunnerだけとする（作成の挿入を除く）。
例外は、引き受けのない起動の取り下げ（`withdraw`）と、終わった担当への追送（`post`）・交代（`request_replacement`）で、
次のrunnerの始め方（`retry_at`と版。交代では呼出元と結果の届け先も）を決める列である。
終わった会話の担当の引き取り（`take_over`）は、runnerが書かない所有者・起動元・親の列だけを替える。
ほかの主体は`messages`へ1行を足し、依頼を失うような状態での分岐をしないため、終わりと追送が重なっても依頼を失わない。
トランザクションの中ではファイル・Git・ネットワーク・子プロセスを使わない。

担当が動いているかは`phase`、受け取りを待つものが残るかは`awaited`だけが答える。
レーン、hook、画面、WIの着手は、登録簿の形で受け取る`session_registry`か、一覧の`launched`を通して同じ答えを使う。

読み取りと判定は`agents_db_reads`、接続と表の形は`agents_db_storage`に置く。使う側は、どれもこのモジュールの名前で呼ぶ。
"""

from __future__ import annotations

import contextlib
import datetime
import json
import pathlib
import sqlite3
import uuid
from collections.abc import Generator, Iterable, Mapping
from typing import Any

from agent_toolkit._common import agents_replies
from agent_toolkit._common.agents_db_reads import (
    ID_PREFIX,
    OPEN_STATES,
    OPENINGS,
    STOPS,
    Kind,
    Launched,
    State,
    agent,
    agent_of_conversation,
    awaited,
    children,
    conversations,
    current_conversation,
    has_work,
    is_agent_id,
    launched,
    launched_by,
    message,
    open_requests,
    opening_request,
    owned,
    pending_reports,
    phase,
    public_row,
    public_status,
    read,
    receivable,
    records_conversations,
    result_waiting,
    rows,
    runnable,
    same_worker,
    seat,
    sent,
    stop_requested,
    with_conversations,
    working,
)
from agent_toolkit._common.agents_db_storage import (
    RETENTION,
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
)

__all__ = [
    "AGENT_ENV",
    "Answers",
    "ID_PREFIX",
    "Kind",
    "Launched",
    "OPENINGS",
    "OPEN_STATES",
    "REPORTS",
    "REQUESTS",
    "RETENTION",
    "REVOKED_BODY",
    "RUN_ENV",
    "STOPS",
    "State",
    "WITHHELD_ENV",
    "acknowledge",
    "add_result",
    "adopt",
    "agent",
    "agent_of_conversation",
    "answer",
    "awaited",
    "receivable",
    "begin_run",
    "children",
    "connect",
    "consume",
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
    "has_work",
    "held",
    "hold",
    "is_agent_id",
    "launched",
    "launched_by",
    "lock_name",
    "message",
    "new_agent_id",
    "now",
    "open_requests",
    "opening_request",
    "owned",
    "pending_reports",
    "phase",
    "post",
    "posted_or_revoked",
    "prune",
    "public_row",
    "public_status",
    "read",
    "records_conversations",
    "request_replacement",
    "result_waiting",
    "rows",
    "runnable",
    "same_worker",
    "seat",
    "sent",
    "set_setting",
    "setting",
    "snapshot",
    "stop_requested",
    "stopped_after",
    "submission_key",
    "take",
    "take_over",
    "transaction",
    "update",
    "with_conversations",
    "withdraw",
    "working",
]

AGENT_ENV = "AGENT_TOOLKIT_RUNNER_AGENT"
"""runnerが担当のCLIへ、担当自身のIDを渡す環境変数。子の起動と通知の宛先に使う。  pyfltr: allow-comment"""
RUN_ENV = "AGENT_TOOLKIT_RUNNER_RUN"
"""runnerの1回の実行の識別子。落ちたrunnerが残したプロセスを見分ける印に使う。  pyfltr: allow-comment"""
WITHHELD_ENV = "AGENT_TOOLKIT_RUNNER_WITHHELD"
"""DBに残さない資格情報を、起動した側がrunnerへ直接渡す環境変数。JSONの名前と値。  pyfltr: allow-comment"""
REQUESTS: tuple[Kind, ...] = ("start", "replace", "send", "interrupt", "close", "effort")
REPORTS: tuple[Kind, ...] = ("result", "notice")


def new_agent_id() -> str:
    return f"{ID_PREFIX}{uuid.uuid4()}"


@contextlib.contextmanager
def _unsynced(connection: sqlite3.Connection) -> Generator[None]:
    """ディスクへの同期を待たない`transaction`。  pyfltr: allow-comment

    同期は書き込みの順番を握ったまま待つ。動作中の担当が数秒ごとに書く分まで同期すると、ディスクの混んだホストで順番が
    回らなくなり、ほかのプロセスが待ち切れずに`database is locked`で失敗する。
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
    steward_after: float | None = None,
) -> int:
    """担当と最初の依頼を足す。`steward_after`は、起動した側がrunnerを始める時に、常駐が待つ時刻。  pyfltr: allow-comment"""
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
                steward_after,
                moment,
                moment,
            ),
        )
        return _insert(connection, agent_id, "start", launch)


def adopt(
    connection: sqlite3.Connection,
    conversation: str,
    *,
    caller: Mapping[str, Any],
    resume: Mapping[str, Any],
    row: Mapping[str, Any],
    **columns: str | None,
) -> str:
    """別の仕組みで終わった会話を、終わった担当として足す。先に足してあれば、その担当のIDを返す。  pyfltr: allow-comment"""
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


def _insert(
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


REVOKED_BODY = "{}"
"""送った側が取り消し、後から届いても渡さない追送の本文。  pyfltr: allow-comment"""


def post(
    connection: sqlite3.Connection,
    agent_id: str,
    kind: Kind,
    body: Mapping[str, Any],
    *,
    dedup_key: str | None = None,
    steward_after: float | None = None,
    plugin_root: str | None = None,
    resend: bool = False,
) -> int | None:
    """依頼を1行足す。同じ`dedup_key`の、未配送と確定していない依頼があれば足さず、その番号を返す。  pyfltr: allow-comment

    `resend`は、結果不明の依頼が会話の記録にないと確かめた時に、未配送と同じに扱う。
    破棄した担当か、ない担当なら、足さずにNoneを返す。
    `plugin_root`は、終わった担当を起動した時の版が扱えない依頼を足す時に、代わりに動かす版とする。
    """
    with transaction(connection):
        selected = agent(connection, agent_id)
        if selected is None or selected["state"] == "closed":
            return None
        if dedup_key is not None:
            previous = sent(connection, dedup_key)
            if previous is not None:
                undelivered = {"not_delivered", *(["unconfirmed"] if resend else [])}
                if agents_replies.sent_mark(previous) not in undelivered or previous["body"] == REVOKED_BODY:
                    return previous["id"]
                # 渡らなかった追送だけは、同じ配送IDで送り直せるようにする。  # pyfltr: allow-comment
                connection.execute("UPDATE messages SET dedup_key=NULL WHERE id=?", (previous["id"],))
        if steward_after is not None and selected["state"] == "done":
            connection.execute("UPDATE agents SET retry_at=? WHERE id=?", (steward_after, agent_id))
        if plugin_root is not None and selected["state"] == "done":
            connection.execute("UPDATE agents SET plugin_root=? WHERE id=?", (plugin_root, agent_id))
        return _insert(connection, agent_id, kind, body, turn_seq=json.loads(selected["row"])["turn_seq"], dedup_key=dedup_key)


def posted_or_revoked(connection: sqlite3.Connection, agent_id: str, dedup_key: str, refusal: Mapping[str, Any]) -> sqlite3.Row:
    """同じ`dedup_key`の追送を返す。なければ`refusal`で返答済みの行を残し、後から足せないようにする。  pyfltr: allow-comment"""
    with transaction(connection):
        connection.execute(
            "INSERT OR IGNORE INTO messages(agent_id, kind, body, dedup_key, created_at, response, consumed_at)"
            " VALUES(?,'send',?,?,?,?,?)",
            (agent_id, REVOKED_BODY, dedup_key, now(), json.dumps(refusal, ensure_ascii=False), now()),
        )
        settled = sent(connection, dedup_key)
        assert settled is not None
        return settled


def submission_key(request_id: str) -> str:
    """受け付けた交代を、要求IDから引く鍵を作る。起動は、要求IDから決まる担当のIDで引く。  pyfltr: allow-comment"""
    return f"submission:{request_id}"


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
    dedup_key: str | None = None,
) -> int | None:
    """終わった担当へ、会話を新しいものへ替える依頼を足す。動作中か、残りの依頼がある担当ならNoneを返す。  pyfltr: allow-comment

    新しい会話は頼んだ側の版と環境で始め、結果も頼んだ側へ届ける。`caller`がNoneなら、起動した時の環境を使う。
    依頼には、交代が失敗した時に戻す前の会話の状態も残す。
    """
    with transaction(connection):
        selected = agent(connection, agent_id)
        if selected is None or selected["state"] != "done" or open_requests(connection, agent_id):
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
        row = json.loads(selected["row"])
        previous = {
            "conv_id": selected["conv_id"],
            "resume": json.loads(selected["resume"]),
            "row": row,
            "caller": json.loads(selected["caller"]),
        }
        return _insert(
            connection,
            agent_id,
            "replace",
            {"options": body, "previous": previous},
            turn_seq=row["turn_seq"],
            dedup_key=dedup_key,
        )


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
    """終わった会話が起動した担当の、所有と結果の届け先を替える。担当の実行は止めない。  pyfltr: allow-comment

    runnerはこの4列を書かず、結果は届け先を持たないので、受け取っていない結果も新しい届け先へ届く。
    呼び出し側が終わりを確かめた後に前任が追送で動き出していれば、替えずにNoneを返す。
    """
    with transaction(connection):
        taken = launched_by(connection, launchers, agent_id, successor=parent_id)
        parents = [agent(connection, parent) for parent in {row["parent_id"] for row in taken} - {None}]
        if any(parent is not None and working(connection, parent) for parent in parents):
            return None
        connection.executemany(
            "UPDATE agents SET owner_root=?, owner_writer=?, launcher=?, parent_id=? WHERE id=?",
            [(owner_root, owner_writer, launcher, parent_id, row["id"]) for row in taken],
        )
    return [row["id"] for row in taken]


def _refuse_open_requests(connection: sqlite3.Connection, agent_id: str) -> None:
    """破棄と同じトランザクションで残りの依頼に返答し、受け取る相手のない依頼を残さない。  pyfltr: allow-comment

    中断と破棄は、担当が止まって目的を果たしたので、成功として返す。
    """
    refusal = {"error": {"type": "Closed", "message": f"担当は破棄された: {agent_id}"}}
    stopped = {"status": "interrupted", "kill_requested": True}
    _answer(
        connection,
        {request["id"]: stopped if request["kind"] in STOPS else refusal for request in open_requests(connection, agent_id)},
    )


def begin_run(connection: sqlite3.Connection, agent_id: str, run_id: str) -> sqlite3.Row | None:
    """ロックを持つrunnerが、する仕事の残る担当だけを引き受ける。仕事がなければNoneを返す。  pyfltr: allow-comment"""
    with transaction(connection):
        selected = agent(connection, agent_id)
        if selected is None or selected["state"] == "closed" or not has_work(connection, selected):
            return None
        connection.execute("UPDATE agents SET run_id=?, retry_at=NULL, updated_at=? WHERE id=?", (run_id, now(), agent_id))
        return selected


def end_run(connection: sqlite3.Connection, agent_id: str) -> None:
    """最後まで進んだ実行の印を消し、次のrunnerに残りのプロセスを止めさせない。  pyfltr: allow-comment"""
    with transaction(connection):
        connection.execute("UPDATE agents SET run_id=NULL WHERE id=?", (agent_id,))


def withdraw(connection: sqlite3.Connection, agent_id: str, error: Mapping[str, Any]) -> bool:
    """引き受けたrunnerのない起動を、`error`を理由に取り下げる。引き受けた後なら何もせず偽を返す。  pyfltr: allow-comment"""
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


def take(connection: sqlite3.Connection, message_id: int, run_id: str) -> None:
    """エンジンへ送る前に記録し、送った後に落ちた依頼を次のrunnerが見分けられるようにする。  pyfltr: allow-comment"""
    with transaction(connection):
        connection.execute("UPDATE messages SET taken_by=? WHERE id=?", (run_id, message_id))


type Answers = Mapping[int, Mapping[str, Any]]
"""依頼の番号ごとの返答。  pyfltr: allow-comment"""


def answer(connection: sqlite3.Connection, message_id: int, response: Mapping[str, Any]) -> None:
    with transaction(connection):
        _answer(connection, {message_id: response})


def acknowledge(connection: sqlite3.Connection, message_id: int, response: Mapping[str, Any]) -> bool:
    """未処理の依頼に、受け付けた旨だけを返す。既に返答があれば、書かずに偽を返す。  pyfltr: allow-comment"""
    with transaction(connection):
        return bool(
            connection.execute(
                "UPDATE messages SET response=? WHERE id=? AND consumed_at IS NULL",
                (json.dumps(response, ensure_ascii=False), message_id),
            ).rowcount
        )


def stopped_after(connection: sqlite3.Connection, request: sqlite3.Row) -> bool:
    """依頼の後、返答までの間に中断か破棄を頼まれたかを返す。  pyfltr: allow-comment"""
    return (
        connection.execute(
            "SELECT 1 FROM messages WHERE agent_id=? AND id>? AND created_at<=? AND kind IN ('interrupt','close') LIMIT 1",
            (request["agent_id"], request["id"], request["consumed_at"] or now()),
        ).fetchone()
        is not None
    )


def _notify(connection: sqlite3.Connection, agent_id: str, text: str, **marks: bool) -> None:
    _insert(connection, agent_id, "notice", {"sent_at": now(), "body": text, **marks})


def _report_undelivered(connection: sqlite3.Connection, message_id: int, response: Mapping[str, Any]) -> None:
    """受け付けたと答えた追送の失敗は、送った側がもう返答を待っていないため、待機で届く通知にする。  pyfltr: allow-comment"""
    request = message(connection, message_id)
    if request["kind"] != "send" or request["response"] is None:
        return
    if (text := agents_replies.undelivered_notice(request, response)) is not None:
        _notify(connection, request["agent_id"], text, undelivered=True)


def _report_failed_opening(connection: sqlite3.Connection, request: sqlite3.Row, error: Mapping[str, Any] | None) -> None:
    """応答を待たずに受け付けた起動と交代の失敗を、頼んだ側の待機で届く通知にする。  pyfltr: allow-comment

    止める依頼が残る時と、破棄に伴って断った時は、止めた側へ終わりを返すので知らせない。
    """
    if request["kind"] not in OPENINGS or error is None or error.get("type") == "Closed":
        return
    body = json.loads(request["body"])
    awaited = (body["options"] if request["kind"] == "replace" else body).get("reply_awaited", True)
    if awaited or any(other["kind"] in STOPS for other in open_requests(connection, request["agent_id"])):
        return
    text = agents_replies.failed_opening_notice(request, error, stopped=stopped_after(connection, request))
    _notify(connection, request["agent_id"], text)


def _answer(connection: sqlite3.Connection, answers: Answers) -> None:
    for message_id, response in answers.items():
        _report_failed_opening(connection, message(connection, message_id), response.get("error"))
        _report_undelivered(connection, message_id, response)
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
    """状態と、その状態を前提にする返答を1回で確定する。  pyfltr: allow-comment

    別々に書くと、間で止まった時に返答と違う状態が残る。
    `opening`は、`conv_id`の会話を始めた依頼の番号である。
    `synced`を偽にすると、ディスクへの同期を待たない。ほかのプロセスからはすぐ見え、このプロセスが落ちても残るが、
    電源断では失われうるため、次の保存で置き換わる進み具合だけに使う。
    """
    allowed = {"state", "conv_id", "resume", "row", "engine_pid", "engine_start", "retry_at", "fail_count", "caller"}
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
    """会話のIDから担当を引けるよう、替わった前の会話も残す。  pyfltr: allow-comment"""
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
    """turnの終わりと結果と返答を1回で確定する。同じturnの結果は1行しか作らない。  pyfltr: allow-comment

    `result`がNoneの時は、中断した側へ既に返した結果として、起動した側へ改めて届けない。
    """
    with transaction(connection):
        connection.execute(
            "UPDATE agents SET state=?, row=?, engine_pid=NULL, engine_start=NULL, retry_at=NULL, fail_count=0,"
            " updated_at=? WHERE id=?",
            (state, json.dumps(row, ensure_ascii=False), now(), agent_id),
        )
        if result is not None:
            _add_result(connection, agent_id, turn_seq, result)
        _answer(connection, answers or {})
        if state == "closed":
            _refuse_open_requests(connection, agent_id)


def add_result(connection: sqlite3.Connection, agent_id: str, turn_seq: int, result: Mapping[str, Any]) -> None:
    """次のturnが始まった後に分かった、前のturnの結果を足す。  pyfltr: allow-comment"""
    with transaction(connection):
        _add_result(connection, agent_id, turn_seq, result)


def _add_result(connection: sqlite3.Connection, agent_id: str, turn_seq: int, result: Mapping[str, Any]) -> None:
    key = f"result:{agent_id}:{turn_seq}"
    # turnの番号は会話ごとに1から始まるため、替えた後の会話では会話のIDを足して区別する。  # pyfltr: allow-comment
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


def consume(connection: sqlite3.Connection, message_ids: Iterable[int]) -> None:
    with transaction(connection):
        connection.executemany(
            "UPDATE messages SET consumed_at=? WHERE id=? AND consumed_at IS NULL",
            [(now(), message_id) for message_id in message_ids],
        )


def prune(connection: sqlite3.Connection, state_root: pathlib.Path | None = None) -> None:
    """終わってから保持期間を過ぎた担当を、依頼と結果ごと消す。  pyfltr: allow-comment"""
    limit = (datetime.datetime.now().astimezone() - RETENTION).isoformat()
    with transaction(connection):
        removed = [
            row
            for row in connection.execute(
                "SELECT * FROM agents WHERE state IN ('done','closed') AND updated_at<?", (limit,)
            ).fetchall()
            if not open_requests(connection, row["id"])
        ]
        for table, column in (("messages", "agent_id"), ("conversations", "agent_id"), ("agents", "id")):
            connection.executemany(f"DELETE FROM {table} WHERE {column}=?", [(row["id"],) for row in removed])  # noqa: S608 -- 表と列は固定
        connection.execute("DELETE FROM settings WHERE key LIKE 'announced:%' AND value<?", (limit,))
    for row in removed:
        # IDは使い回さないため、行を消した後のロックファイルを使うプロセスはいない。  # pyfltr: allow-comment
        files = [_lock_path(lock_name(row["id"]), state_root)]
        if row["conv_id"] is not None:
            files += [event_log_path(row["conv_id"], engine, state_root) for engine in ("agy", "opencode")]
        for path in files:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)


def set_setting(connection: sqlite3.Connection, key: str, value: str) -> None:
    with transaction(connection):
        connection.execute(
            "INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value)
        )
