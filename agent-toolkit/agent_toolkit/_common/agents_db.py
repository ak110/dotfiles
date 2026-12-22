"""1担当1プロセス（runner）で動く担当の状態を持つ、ホストに1つのDB。  pyfltr: allow-comment

担当の状態・依頼・結果の置き場所はこのDBだけで、登録簿や状態ファイルへは写さない。
担当が動いているかは、runnerが保持するOSのロックで判定する。プロセスが終わればOSが必ず放すため、
PIDの再利用、心拍の遅れ、別の名前空間からの照会で判定を誤らない。

`agents`の状態を変えるのは、その担当のロックを持つrunnerだけとする（作成の挿入を除く）。
例外は、引き受けのない起動の取り下げ（`withdraw`）と、追送の時に常駐を待たせる`retry_at`（`post`）である。
ほかの主体は`messages`へ1行を足し、依頼を失うような状態での分岐をしないため、終わりと追送が重なっても依頼を失わない。
トランザクションの中ではファイル・Git・ネットワーク・子プロセスを使わない。
"""

from __future__ import annotations

import contextlib
import datetime
import json
import pathlib
import sqlite3
import uuid
from collections.abc import Generator, Iterable, Mapping
from typing import Any, BinaryIO, Literal, NamedTuple

from agent_toolkit._common import delivery_class, file_lock, private_directory, state_paths

ID_PREFIX = "a2-"
AGENT_ENV = "AGENT_TOOLKIT_RUNNER_AGENT"
"""runnerが担当のCLIへ、担当自身のIDを渡す環境変数。子の起動と通知の宛先に使う。  pyfltr: allow-comment"""
RUN_ENV = "AGENT_TOOLKIT_RUNNER_RUN"
"""runnerの1回の実行の識別子。落ちたrunnerが残したプロセスを見分ける印に使う。  pyfltr: allow-comment"""
WITHHELD_ENV = "AGENT_TOOLKIT_RUNNER_WITHHELD"
"""DBに残さない資格情報を、起動した側がrunnerへ直接渡す環境変数。JSONの名前と値。  pyfltr: allow-comment"""

type State = Literal["starting", "active", "done", "closed"]
type Kind = Literal["start", "send", "interrupt", "close", "result", "notice"]

REQUESTS: tuple[Kind, ...] = ("start", "send", "interrupt", "close")
STOPS: tuple[Kind, ...] = ("interrupt", "close")
REPORTS: tuple[Kind, ...] = ("result", "notice")
RETENTION = datetime.timedelta(days=30)
OPEN_STATES: tuple[State, ...] = ("starting", "active")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agents(
  id TEXT PRIMARY KEY,
  owner_root TEXT NOT NULL,
  owner_writer TEXT NOT NULL,
  launcher TEXT,
  parent_id TEXT,
  cwd TEXT NOT NULL,
  caller TEXT NOT NULL,
  plugin_root TEXT NOT NULL,
  state TEXT NOT NULL,
  conv_id TEXT,
  resume TEXT,
  row TEXT,
  run_id TEXT,
  engine_pid INTEGER,
  engine_start REAL,
  retry_at REAL,
  fail_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS agents_owner ON agents(owner_root, owner_writer);
CREATE INDEX IF NOT EXISTS agents_state ON agents(state);
CREATE INDEX IF NOT EXISTS agents_conversation ON agents(conv_id);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent_id TEXT NOT NULL REFERENCES agents(id),
  kind TEXT NOT NULL,
  body TEXT NOT NULL,
  turn_seq INTEGER,
  dedup_key TEXT UNIQUE,
  created_at TEXT NOT NULL,
  taken_by TEXT,
  response TEXT,
  consumed_at TEXT
);
CREATE INDEX IF NOT EXISTS messages_open ON messages(agent_id, consumed_at);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def is_agent_id(value: object) -> bool:
    return isinstance(value, str) and value.startswith(ID_PREFIX)


def new_agent_id() -> str:
    return f"{ID_PREFIX}{uuid.uuid4()}"


def now() -> str:
    return datetime.datetime.now().astimezone().isoformat()


def directory(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return (state_paths.state_dir() if state_root is None else state_root) / "agents-runner"


def database_path(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return directory(state_root) / "state.db"


def event_log_directory(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return directory(state_root) / "logs"


def event_log_path(conversation_id: str, engine: str, state_root: pathlib.Path | None = None) -> pathlib.Path:
    """自分で記録を残さないCLIの、イベントの記録の場所を返す。  pyfltr: allow-comment"""
    parent = event_log_directory(state_root)
    return (parent / "opencode" if engine == "opencode" else parent) / f"{conversation_id}.jsonl"


@contextlib.contextmanager
def connect(state_root: pathlib.Path | None = None) -> Generator[sqlite3.Connection]:
    path = database_path(state_root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=private_directory.MODE)
    connection = sqlite3.connect(path, timeout=20.0, isolation_level=None)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='settings'").fetchone() is None:
            connection.executescript(_SCHEMA)
        yield connection
    finally:
        connection.close()


def exists(state_root: pathlib.Path | None = None) -> bool:
    """担当が一度も作られていないホストで、読み取りだけの処理がDBを作らないようにする。  pyfltr: allow-comment"""
    return database_path(state_root).exists()


@contextlib.contextmanager
def transaction(connection: sqlite3.Connection) -> Generator[sqlite3.Connection]:
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield connection
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    connection.execute("COMMIT")


def lock_name(agent_id: str) -> str:
    return f"agent-{agent_id}"


def _lock_path(name: str, state_root: pathlib.Path | None) -> pathlib.Path:
    return directory(state_root) / "locks" / f"{name}.lock"


@contextlib.contextmanager
def hold(name: str, state_root: pathlib.Path | None = None) -> Generator[BinaryIO | None]:
    """ロックを取れれば保持し、ほかのプロセスが保持中ならNoneを渡す。ロックファイルは消さない。  pyfltr: allow-comment"""
    path = _lock_path(name, state_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        try:
            file_lock.acquire_lock(handle, blocking=False)
        except OSError:
            yield None
            return
        try:
            yield handle
        finally:
            file_lock.release_lock(handle)


def held(name: str, state_root: pathlib.Path | None = None) -> bool:
    if not _lock_path(name, state_root).exists():
        return False
    with hold(name, state_root) as handle:
        return handle is None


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


def post(
    connection: sqlite3.Connection,
    agent_id: str,
    kind: Kind,
    body: Mapping[str, Any],
    *,
    dedup_key: str | None = None,
    steward_after: float | None = None,
) -> int | None:
    """依頼を1行足す。同じ`dedup_key`があれば足さず、先の依頼の番号を返す。  pyfltr: allow-comment

    破棄した担当か、ない担当なら、足さずにNoneを返す。
    """
    with transaction(connection):
        selected = agent(connection, agent_id)
        if selected is None or selected["state"] == "closed":
            return None
        if dedup_key is not None:
            previous = connection.execute("SELECT id FROM messages WHERE dedup_key=?", (dedup_key,)).fetchone()
            if previous is not None:
                return previous["id"]
        if steward_after is not None and selected["state"] == "done":
            connection.execute("UPDATE agents SET retry_at=? WHERE id=?", (steward_after, agent_id))
        return _insert(connection, agent_id, kind, body, turn_seq=json.loads(selected["row"])["turn_seq"], dedup_key=dedup_key)


def _refuse_open_requests(connection: sqlite3.Connection, agent_id: str) -> None:
    """破棄と同じトランザクションで残りの依頼に返答し、受け取る相手のない依頼を残さない。  pyfltr: allow-comment

    中断と破棄は、担当が止まって目的を果たしたので、成功として返す。
    """
    refusal = json.dumps({"error": {"type": "Closed", "message": f"担当は破棄された: {agent_id}"}}, ensure_ascii=False)
    stopped = json.dumps({"status": "interrupted", "kill_requested": True})
    connection.executemany(
        "UPDATE messages SET response=?, consumed_at=? WHERE id=?",
        [
            (stopped if request["kind"] in STOPS else refusal, now(), request["id"])
            for request in open_requests(connection, agent_id)
        ],
    )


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


def withdraw(connection: sqlite3.Connection, agent_id: str) -> bool:
    """どのrunnerも引き受けていない起動を取り下げる。引き受けた後なら何もせず偽を返す。  pyfltr: allow-comment"""
    with transaction(connection):
        withdrawn = connection.execute(
            "UPDATE agents SET state='closed', updated_at=? WHERE id=? AND run_id IS NULL AND state='starting'",
            (now(), agent_id),
        ).rowcount
        if withdrawn:
            _refuse_open_requests(connection, agent_id)
        return bool(withdrawn)


def has_work(connection: sqlite3.Connection, selected: sqlite3.Row) -> bool:
    return selected["state"] in OPEN_STATES or bool(open_requests(connection, selected["id"]))


def open_requests(connection: sqlite3.Connection, agent_id: str) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM messages WHERE agent_id=? AND consumed_at IS NULL AND kind IN ('start','send','interrupt','close')"
        " ORDER BY id",
        (agent_id,),
    ).fetchall()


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


def start_request(connection: sqlite3.Connection, agent_id: str) -> int:
    return connection.execute("SELECT id FROM messages WHERE agent_id=? AND kind='start'", (agent_id,)).fetchone()["id"]


DELIVERED = frozenset({"steered", "reply_started"})


def _report_undelivered(connection: sqlite3.Connection, message_id: int, response: Mapping[str, Any]) -> None:
    """受け付けたと答えた追送の失敗は、送った側がもう返答を待っていないため、待機で届く通知にする。  pyfltr: allow-comment

    届いたか分からない時に送り直しを勧めると、始まった依頼が2回実行されるため、未配送と確定した時だけ勧める。
    """
    request = message(connection, message_id)
    if request["kind"] != "send" or request["response"] is None or response.get("delivery") in DELIVERED:
        return
    error = response.get("error") or {}
    undelivered = (
        request["taken_by"] is None
        or error.get("delivery_class") in {delivery_class.RESENDABLE, delivery_class.REJECTED}
        or response.get("delivery") not in {None, "reply_ambiguous"}
    )
    outcome, default = (
        ("配送できなかった", "必要なら同じ本文を`send_message`で送り直す")
        if undelivered
        else ("配送できたか確かめられない", delivery_class.UNCONFIRMED_REPLY_NEXT_ACTION)
    )
    text = (
        f"受け付けたと答えた追送を{outcome}。理由: {error.get('message') or error or response.get('delivery')}\n"
        f"次の操作: {response.get('next_action') or error.get('next_action') or default}\n"
        f"本文: {json.loads(request['body'])['prompt']}"
    )
    _insert(connection, request["agent_id"], "notice", {"sent_at": now(), "body": text})


def _answer(connection: sqlite3.Connection, answers: Answers) -> None:
    for message_id, response in answers.items():
        _report_undelivered(connection, message_id, response)
    connection.executemany(
        "UPDATE messages SET response=?, consumed_at=? WHERE id=?",
        [(json.dumps(response, ensure_ascii=False), now(), message_id) for message_id, response in answers.items()],
    )


def update(connection: sqlite3.Connection, agent_id: str, *, answers: Answers | None = None, **columns: Any) -> None:
    """状態と、その状態を前提にする返答を1回で確定する。  pyfltr: allow-comment

    別々に書くと、間で止まった時に返答と違う状態が残る。
    """
    allowed = {"state", "conv_id", "resume", "row", "engine_pid", "engine_start", "retry_at", "fail_count"}
    if unknown := columns.keys() - allowed:
        raise ValueError(f"agentsにない列: {sorted(unknown)}")
    values = {
        key: json.dumps(value, ensure_ascii=False) if key in {"resume", "row"} and value is not None else value
        for key, value in columns.items()
    }
    assignments = ", ".join(f"{key}=?" for key in values)
    with transaction(connection):
        connection.execute(
            f"UPDATE agents SET {assignments}, updated_at=? WHERE id=?",  # noqa: S608 -- 列名は上の一覧に限る
            (*values.values(), now(), agent_id),
        )
        _answer(connection, answers or {})
        if columns.get("state") == "closed":
            _refuse_open_requests(connection, agent_id)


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
    connection.execute(
        "INSERT OR IGNORE INTO messages(agent_id, kind, body, turn_seq, dedup_key, created_at) VALUES(?,?,?,?,?,?)",
        (agent_id, "result", json.dumps(result, ensure_ascii=False), turn_seq, f"result:{agent_id}:{turn_seq}", now()),
    )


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
        result_available=any(report["kind"] == "result" for report in pending_reports(connection, [selected["id"]])),
    )
    if selected["state"] == "active" and row.get("status") not in {"starting", "running"}:
        row["status"] = "running"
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
    with connect(state_root) as connection:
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
    with connect(state_root) as connection:
        selected = agent(connection, agent_id)
        return None if selected is None else public_row(connection, selected)


def working(connection: sqlite3.Connection, selected: sqlite3.Row) -> bool:
    """終わっていないか、終わった後の追送を受け取る前の担当かを返す。  pyfltr: allow-comment"""
    return selected["state"] in OPEN_STATES or any(
        request["kind"] == "send" for request in open_requests(connection, selected["id"])
    )


class Launched(NamedTuple):
    """起動した会話から見た担当。  pyfltr: allow-comment"""

    agent_id: str
    conversation_id: str | None
    launcher: str | None
    cwd: str
    label: str
    working: bool


def launched(state_root: pathlib.Path | None = None) -> list[Launched]:
    """登録簿の代わりに、担当と起動した会話の対応を返す。  pyfltr: allow-comment"""
    if not exists(state_root):
        return []
    with connect(state_root) as connection:
        return [
            Launched(
                row["id"],
                row["conv_id"],
                row["launcher"],
                row["cwd"],
                json.loads(row["row"]).get("label") or "",
                working(connection, row),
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


def consume(connection: sqlite3.Connection, message_ids: Iterable[int]) -> None:
    with transaction(connection):
        connection.executemany(
            "UPDATE messages SET consumed_at=? WHERE id=? AND consumed_at IS NULL",
            [(now(), message_id) for message_id in message_ids],
        )


def runnable(connection: sqlite3.Connection, moment: float) -> list[sqlite3.Row]:
    """runnerが要る担当を返す。動作中かは呼び出し側がロックで確かめる。  pyfltr: allow-comment

    中断と破棄は、再試行の時刻を待たずに対象にする。
    """
    return connection.execute(
        "SELECT * FROM agents WHERE state<>'closed' AND ("
        " (state IN ('starting','active') AND (retry_at IS NULL OR retry_at<=?))"
        " OR EXISTS(SELECT 1 FROM messages WHERE agent_id=agents.id AND consumed_at IS NULL"
        "   AND (kind IN ('interrupt','close')"
        "        OR (kind IN ('start','send') AND (agents.retry_at IS NULL OR agents.retry_at<=?))))"
        ") ORDER BY created_at",
        (moment, moment),
    ).fetchall()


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
        for table, column in (("messages", "agent_id"), ("agents", "id")):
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


def setting(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return None if row is None else row["value"]


def set_setting(connection: sqlite3.Connection, key: str, value: str) -> None:
    with transaction(connection):
        connection.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
