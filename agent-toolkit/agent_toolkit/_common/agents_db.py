"""1担当1プロセス（runner）で動く担当の状態を持つ、ホストに1つのDB。  pyfltr: allow-comment

担当の状態・依頼・結果の置き場所はこのDBだけで、登録簿や状態ファイルへは写さない。
担当が動いているかは、runnerが保持するOSのロックで判定する。プロセスが終わればOSが必ず放すため、
PIDの再利用、心拍の遅れ、別の名前空間からの照会で判定を誤らない。

`agents`の状態を変えるのは、その担当のロックを持つrunnerだけとする（作成の挿入を除く）。
例外は、引き受けのない起動と交代の取り下げ（`withdraw`・`settle_unstarted`）と、終わった担当への追送（`post`）・交代（`agents_replacement.request_replacement`）で、
次のrunnerの始め方（`retry_at`と版。交代では呼出元と結果の届け先も）を決める列である。
動作中の担当の交代（`agents_replacement.request_replacement`の`fresh`）も同じ列だけを替え、動作中のrunnerはturnを止めてから次のrunnerに交代を任せる。
終わった会話の担当の引き取り（`take_over`）は、runnerが書かない所有者と起動元の列だけを替える。
ほかの主体は`messages`へ1行を足し、依頼を失うような状態での分岐をしないため、終わりと追送が重なっても依頼を失わない。
トランザクションの中ではファイル・Git・ネットワーク・子プロセスを使わない。
"""

from __future__ import annotations

import contextlib
import datetime
import json
import pathlib
import sqlite3
import time
import uuid
from collections.abc import Generator, Iterable, Mapping
from typing import Any, BinaryIO, Literal, NamedTuple

from agent_toolkit._common import agents_replies, file_lock, private_directory, state_paths

ID_PREFIX = "a2-"
AGENT_ENV = "AGENT_TOOLKIT_RUNNER_AGENT"
"""runnerが担当のCLIへ、担当自身のIDを渡す環境変数。子の起動と通知の宛先に使う。  pyfltr: allow-comment"""
RUN_ENV = "AGENT_TOOLKIT_RUNNER_RUN"
"""runnerの1回の実行の識別子。落ちたrunnerが残したプロセスを見分ける印に使う。  pyfltr: allow-comment"""
REPLACES_ENV = "AGENT_TOOLKIT_RUNNER_REPLACES"
"""process-loopが起動の受付の子へ、新しい担当を作らずに会話を替える担当のIDを渡す環境変数。  pyfltr: allow-comment"""
WITHHELD_ENV = "AGENT_TOOLKIT_RUNNER_WITHHELD"
"""DBに残さない資格情報を、起動した側がrunnerへ直接渡す環境変数。JSONの名前と値。  pyfltr: allow-comment"""

GIVE_WAY_SECONDS = 30.0
"""交代のために終わるrunnerの後を、頼んだ側が直接始めたrunnerが継ぐまで、常駐が待つ時間。  pyfltr: allow-comment"""
FRESH_RUN = "fresh-"
"""動作中の交代（`agents_replacement`の`fresh`）を扱える版のrunnerが、`run_id`の先頭に付ける印。  pyfltr: allow-comment"""

type State = Literal["starting", "active", "done", "closed"]
type Kind = Literal["start", "replace", "send", "interrupt", "close", "effort", "result", "notice"]

REQUESTS: tuple[Kind, ...] = ("start", "replace", "send", "interrupt", "close", "effort")
OPENINGS: tuple[Kind, ...] = ("start", "replace")
"""新しい会話を始める依頼。  pyfltr: allow-comment"""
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
CREATE TABLE IF NOT EXISTS conversations(
  conv_id TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL REFERENCES agents(id),
  opening_id INTEGER
);
CREATE INDEX IF NOT EXISTS conversations_agent ON conversations(agent_id);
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


WRITE_WAIT_SECONDS = 20.0


def _create_database(path: pathlib.Path) -> None:
    """最初のDBを、1つのプロセスが作り終えてから置く。  pyfltr: allow-comment

    WALへの切り替えは、ほかの接続があると待たずに失敗する。
    """
    with path.with_suffix(".lock").open("a+b") as handle:
        file_lock.acquire_lock(handle)
        try:
            if path.exists():
                return
            draft = path.with_suffix(".new")
            draft.unlink(missing_ok=True)
            with contextlib.closing(sqlite3.connect(draft)) as connection:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.executescript(_SCHEMA)
            draft.replace(path)
        finally:
            file_lock.release_lock(handle)


@contextlib.contextmanager
def connect(state_root: pathlib.Path | None = None, *, wait: float | None = None) -> Generator[sqlite3.Connection]:
    """`wait`は、ほかのプロセスの書き込みが終わるのを待つ秒数。  pyfltr: allow-comment"""
    path = database_path(state_root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=private_directory.MODE)
    if not path.exists():
        _create_database(path)
    connection = sqlite3.connect(path, timeout=WRITE_WAIT_SECONDS if wait is None else wait, isolation_level=None)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA synchronous=FULL")
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='conversations'").fetchone() is None:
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
                if agents_replies.sent_mark(previous) not in undelivered:
                    return previous["id"]
                # 渡らなかった追送だけは、同じ配送IDで送り直せるようにする。  # pyfltr: allow-comment
                connection.execute("UPDATE messages SET dedup_key=NULL WHERE id=?", (previous["id"],))
        if steward_after is not None and selected["state"] == "done":
            connection.execute("UPDATE agents SET retry_at=? WHERE id=?", (steward_after, agent_id))
        if plugin_root is not None and selected["state"] == "done":
            connection.execute("UPDATE agents SET plugin_root=? WHERE id=?", (plugin_root, agent_id))
        return insert_message(
            connection, agent_id, kind, body, turn_seq=json.loads(selected["row"])["turn_seq"], dedup_key=dedup_key
        )


def submission_key(request_id: str) -> str:
    """受け付けた交代を、要求IDから引く鍵を作る。起動は、要求IDから決まる担当のIDで引く。  pyfltr: allow-comment"""
    return f"submission:{request_id}"


def submitted_agent_id(request_id: str) -> str:
    """受け付けた起動の担当のIDを、要求IDから決める。  pyfltr: allow-comment"""
    return f"{ID_PREFIX}{request_id}"


def submission(connection: sqlite3.Connection, request_id: str) -> sqlite3.Row | None:
    """要求IDで受け付けた起動か交代の依頼を返す。保存されていなければNoneを返す。  pyfltr: allow-comment"""
    return connection.execute(
        "SELECT * FROM messages WHERE agent_id=? AND kind='start'", (submitted_agent_id(request_id),)
    ).fetchone() or sent(connection, submission_key(request_id))


def settle_unstarted(connection: sqlite3.Connection, request_id: str, error: Mapping[str, Any]) -> bool:
    """要求IDの起動か交代を、runnerが引き受けていなければ失敗で確定し、真を返す。引き受けた後なら偽を返す。

    まだ保存されていない依頼も失敗として残すため、受付の途中のプロセスが後から同じ依頼を足せない。  pyfltr: allow-comment
    """
    agent_id = submitted_agent_id(request_id)
    with transaction(connection):
        if (replacement := sent(connection, submission_key(request_id))) is not None:
            if replacement["taken_by"] is not None or replacement["consumed_at"] is not None:
                return False
            previous = json.loads(replacement["body"])["previous"]
            connection.execute(
                "UPDATE agents SET caller=? WHERE id=?",
                (json.dumps(previous["caller"], ensure_ascii=False), replacement["agent_id"]),
            )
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


def launched_by(connection: sqlite3.Connection, launchers: Iterable[str], agent_id: str | None = None) -> list[str]:
    """会話が起動し、別の担当の子ではない、破棄していない担当のIDを返す。  pyfltr: allow-comment"""
    names = sorted(set(launchers))
    rows = connection.execute(
        f"SELECT id FROM agents WHERE launcher IN ({','.join('?' * len(names))}) AND parent_id IS NULL AND state<>'closed'"  # noqa: S608
        " ORDER BY created_at",
        names,
    )
    return [row["id"] for row in rows if agent_id in {None, row["id"]}]


def take_over(
    connection: sqlite3.Connection,
    launchers: Iterable[str],
    agent_id: str | None = None,
    *,
    owner_root: str,
    owner_writer: str,
    launcher: str | None,
) -> list[str]:
    """終わった会話が起動した担当の、所有と結果の届け先を替える。担当の実行は止めない。  pyfltr: allow-comment

    runnerはこの3列を書かず、結果は届け先を持たないので、受け取っていない結果も新しい届け先へ届く。
    """
    with transaction(connection):
        taken = launched_by(connection, launchers, agent_id)
        connection.executemany(
            "UPDATE agents SET owner_root=?, owner_writer=?, launcher=? WHERE id=?",
            [(owner_root, owner_writer, launcher, identifier) for identifier in taken],
        )
    return taken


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


def begin_run(connection: sqlite3.Connection, agent_id: str, run_id: str, *, reruns: bool = False) -> sqlite3.Row | None:
    """ロックを持つrunnerが、する仕事の残る担当だけを引き受ける。仕事がなければNoneを返す。

    返す行の`newest_message`は、この時点の最後の依頼の番号である。
    `reruns`は同じプロセスの2回目以降の実行で、交代は頼んだ側の版と環境の次のrunnerに任せる。  pyfltr: allow-comment
    """
    with transaction(connection):
        selected = connection.execute(
            "SELECT agents.*, (SELECT MAX(id) FROM messages WHERE agent_id=agents.id) AS newest_message FROM agents WHERE id=?",
            (agent_id,),
        ).fetchone()
        if selected is None or selected["state"] == "closed" or not has_work(connection, selected):
            return None
        if reruns and any(request["kind"] == "replace" for request in open_requests(connection, agent_id)):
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


def has_work(connection: sqlite3.Connection, selected: sqlite3.Row) -> bool:
    return selected["state"] in OPEN_STATES or bool(open_requests(connection, selected["id"]))


def open_requests(connection: sqlite3.Connection, agent_id: str) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM messages WHERE agent_id=? AND consumed_at IS NULL"
        " AND kind IN ('start','replace','send','interrupt','close','effort')"
        " ORDER BY id",
        (agent_id,),
    ).fetchall()


def take(connection: sqlite3.Connection, message_id: int, run_id: str) -> None:
    """エンジンへ送る前に記録し、送った後に落ちた依頼を次のrunnerが見分けられるようにする。  pyfltr: allow-comment"""
    with transaction(connection):
        connection.execute("UPDATE messages SET taken_by=? WHERE id=?", (run_id, message_id))


def untake(connection: sqlite3.Connection, message_id: int) -> None:
    """会話が受け取らずに終わった依頼を、次の会話が受け取れるように戻す。  pyfltr: allow-comment"""
    with transaction(connection):
        connection.execute("UPDATE messages SET taken_by=NULL WHERE id=?", (message_id,))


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


def sent(connection: sqlite3.Connection, dedup_key: str) -> sqlite3.Row | None:
    return connection.execute("SELECT * FROM messages WHERE dedup_key=?", (dedup_key,)).fetchone()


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
    insert_message(connection, agent_id, "notice", {"sent_at": now(), "body": text, **marks})


def _report_undelivered(connection: sqlite3.Connection, message_id: int, response: Mapping[str, Any]) -> bool:
    """受け付けたと答えた追送の失敗は、送った側がもう返答を待っていないため、待機で届く通知にする。  pyfltr: allow-comment

    送った側が行を読んで結果を確かめる追送（`watched`）は、動作中の担当へ届けたと答えた後に失った時だけ知らせる。
    送った側は、届いたと読んだ行を確かめ直さない。
    """
    request = message(connection, message_id)
    if request["kind"] != "send" or request["response"] is None:
        return False
    if json.loads(request["body"]).get("watched") and json.loads(request["response"]).get("delivery") != "steered":
        return False
    if (text := agents_replies.undelivered_notice(request, response)) is None:
        return False
    _notify(connection, request["agent_id"], text, undelivered=True)
    return True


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
    answers = dict(answers)
    for message_id, response in answers.items():
        _report_failed_opening(connection, message(connection, message_id), response.get("error"))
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
    **columns: Any,
) -> None:
    """状態と、その状態を前提にする返答を1回で確定する。  pyfltr: allow-comment

    別々に書くと、間で止まった時に返答と違う状態が残る。
    `opening`は、`conv_id`の会話を始めた依頼の番号である。
    """
    allowed = {"state", "conv_id", "resume", "row", "engine_pid", "engine_start", "retry_at", "fail_count", "caller"}
    if unknown := columns.keys() - allowed:
        raise ValueError(f"agentsにない列: {sorted(unknown)}")
    values = {
        key: json.dumps(value, ensure_ascii=False) if key in {"resume", "row", "caller"} and value is not None else value
        for key, value in columns.items()
    }
    assignments = ", ".join(f"{key}=?" for key in values)
    with transaction(connection):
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
    動作中に交代を頼まれ、値を持つrunnerがロックを待つ間は、常駐が値なしの次のrunnerを先に始めないようにする。
    """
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


def owned(connection: sqlite3.Connection, owner_root: str, owner_writer: str | None = None) -> list[sqlite3.Row]:
    if owner_writer is None:
        return connection.execute("SELECT * FROM agents WHERE owner_root=? ORDER BY created_at", (owner_root,)).fetchall()
    return connection.execute(
        "SELECT * FROM agents WHERE owner_root=? AND owner_writer=? ORDER BY created_at", (owner_root, owner_writer)
    ).fetchall()


def children(connection: sqlite3.Connection, parent_id: str) -> list[sqlite3.Row]:
    return connection.execute("SELECT * FROM agents WHERE parent_id=? ORDER BY created_at", (parent_id,)).fetchall()


def public_status(connection: sqlite3.Connection, selected: sqlite3.Row, recorded: str | None) -> str | None:
    """runnerが行に残した状態`recorded`を、担当のDBの`state`と残りの依頼に合わせた公開用の状態にする。  pyfltr: allow-comment"""
    if selected["state"] == "done" and any(
        request["kind"] == "replace" for request in open_requests(connection, selected["id"])
    ):
        # 新しい会話が空きを待つ間に、前の会話の終わりを担当の終わりと見せない。  # pyfltr: allow-comment
        return "starting"
    live = recorded in {"starting", "running"}
    if selected["state"] == "active" and not live:
        return "running"
    if selected["state"] == "closed" and live:
        # 起動に失敗して閉じた担当には終わったturnがなく、行に動作中の状態が残る。  # pyfltr: allow-comment
        return "interrupted" if stop_requested(connection, selected["id"]) else "failed"
    return recorded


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
    recorded = row.get("status")
    if (status := public_status(connection, selected, recorded)) != recorded:
        row["status"] = status
    if selected["state"] == "closed" and status != recorded:
        # 終わったturnがないため、終わり方は起動の返答から示す。  # pyfltr: allow-comment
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


def current_conversation(session_id: str) -> str:
    """担当のIDなら、会話の記録を探せる今の会話のIDを返す。ほかのIDはそのまま返す。  pyfltr: allow-comment"""
    if not is_agent_id(session_id):
        return session_id
    return (read(session_id) or {}).get("conversation_id") or session_id


def working(connection: sqlite3.Connection, selected: sqlite3.Row) -> bool:
    """終わっていないか、終わった後の追送か交代がまだ始まっていない担当かを返す。  pyfltr: allow-comment"""
    return selected["state"] in OPEN_STATES or any(
        request["kind"] in {"send", "replace"} for request in open_requests(connection, selected["id"])
    )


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


def conversation_history(agent_id: str, state_root: pathlib.Path | None = None) -> list[str]:
    """担当の会話のIDを、始めた順に返す。  pyfltr: allow-comment"""
    if not exists(state_root):
        return []
    with connect(state_root) as connection:
        known = [
            row["conv_id"]
            for row in connection.execute("SELECT conv_id FROM conversations WHERE agent_id=? ORDER BY rowid", (agent_id,))
        ]
        return known or list(conversations(connection, agent_id))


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
    uncollected: bool


def launched(state_root: pathlib.Path | None = None) -> list[Launched]:
    """登録簿の代わりに、担当と起動した会話の対応を返す。  pyfltr: allow-comment"""
    if not exists(state_root):
        return []
    with connect(state_root) as connection:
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
                bool(pending_reports(connection, [row["id"]])),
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
        "        OR (kind IN ('start','replace','send') AND (agents.retry_at IS NULL OR agents.retry_at<=?))))"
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


def setting(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return None if row is None else row["value"]


def set_setting(connection: sqlite3.Connection, key: str, value: str) -> None:
    with transaction(connection):
        connection.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
