"""表の形の番号は`PRAGMA user_version`に置く。
更新の後もしばらくは古いバージョンのプロセスが同じDBを読み書きするため、変更は、既定値かNULLを許す列・表・索引の追加に限る。
使わなくなった列も、`RETENTION`を過ぎるまでは消さず、意味も変えない。
番号が自分のバージョンより新しいDBも、この決まりがあるため、そのまま使う。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import datetime
import pathlib
import sqlite3
from collections.abc import Generator
from typing import BinaryIO

from agent_toolkit._common import file_lock, private_directory, sqlite_sync, state_paths

RETENTION = datetime.timedelta(days=30)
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
_LISTING_INDEXES = """
CREATE INDEX IF NOT EXISTS agents_listing
  ON agents(created_at, id, state, launcher, parent_id, conv_id, owner_root, owner_writer, cwd, updated_at);
CREATE INDEX IF NOT EXISTS agents_parent ON agents(parent_id, created_at);
CREATE INDEX IF NOT EXISTS agents_launcher ON agents(launcher, created_at);
CREATE INDEX IF NOT EXISTS messages_unread ON messages(agent_id, kind) WHERE consumed_at IS NULL
"""
"""終わった担当も30日残り、1行は約27KBある。一覧と絞り込みを索引だけで答え、行の本体を読まないために置く。
pyfltr: allow-comment(判断の理由)
"""


def _lane_records(table: str, key: str, source: str, path: str) -> tuple[str, str]:
    """交代の前後で同じ式を索引と照会に使う。古いバージョンが書いてもSQLiteが更新する。
    レーンの照合に使うのは実行担当の入力まで。手順の境界はtask_prompt_inputsに渡すため残す。
    pyfltr: allow-comment(判断の理由)
    """
    role = f"json_extract({source},'{path}.task_role.value')"
    prompt = f"json_extract({source},'{path}.prompt.value')"
    boundary = "'\n## 手順・参照資料\n'"
    columns = f"""
        {key}, {role}, json_extract({source},'{path}.created_at.value'), json_extract({source},'{path}.cwd.value'),
        CASE WHEN {role}='exec.subagent.md' THEN
          substr({prompt},1,instr({prompt}||{boundary},{boundary})+length({boundary})-1)
        END"""
    condition = "kind='replace' AND " if table == "messages" else ""
    condition += f"json_valid({source}) AND {role} IN ('exec.subagent.md','exec-review.subagent.md')"
    index = f"{table}_lane_records"
    return (
        f"CREATE INDEX IF NOT EXISTS {index} ON {table}({columns}) WHERE {condition}",
        f"SELECT {columns} FROM {table} INDEXED BY {index} WHERE {condition}",  # noqa: S608 -- 表と列は定数
    )


_AGENT_INDEX, _AGENTS = _lane_records("agents", "id", "resume", "$.fields")
_MESSAGE_INDEX, _MESSAGES = _lane_records("messages", "agent_id", "body", "$.previous.resume.fields")
LANE_RECORDS = f"{_AGENTS} UNION ALL {_MESSAGES}"
_MIGRATIONS = (_SCHEMA, _LISTING_INDEXES, f"{_AGENT_INDEX};{_MESSAGE_INDEX}")
SCHEMA_VERSION = len(_MIGRATIONS)


def now() -> str:
    return datetime.datetime.now().astimezone().isoformat()


def directory(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return (state_paths.state_dir() if state_root is None else state_root) / "agents-runner"


def database_path(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return directory(state_root) / "state.db"


def event_log_directory(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return directory(state_root) / "logs"


def event_log_path(conversation_id: str, engine: str, state_root: pathlib.Path | None = None) -> pathlib.Path:
    parent = event_log_directory(state_root)
    return (parent / "opencode" if engine == "opencode" else parent) / f"{conversation_id}.jsonl"


WRITE_WAIT_SECONDS = 300.0


def write_turn_missed(error: sqlite3.Error) -> bool:
    return (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF == sqlite3.SQLITE_BUSY


def _create_database(path: pathlib.Path) -> None:
    with path.with_suffix(".lock").open("a+b") as handle:
        file_lock.acquire_lock(handle)
        try:
            if path.exists():
                return
            draft = path.with_suffix(".new")
            draft.unlink(missing_ok=True)
            with contextlib.closing(sqlite3.connect(draft)) as connection:
                connection.isolation_level = None
                sqlite_sync.configure(connection)
                connection.execute("PRAGMA journal_mode=WAL")
                _migrate(connection)
            draft.replace(path)
        finally:
            file_lock.release_lock(handle)


def _migrate(connection: sqlite3.Connection) -> None:
    """順番を待つ間に進んでいれば何も書かない。
    同じ番号でも書くと、待つプロセスの数だけディスクへの同期が並ぶ。 pyfltr: allow-comment(判断の理由)
    """
    if _schema_version(connection) >= SCHEMA_VERSION:
        return
    with transaction(connection):
        if (version := _schema_version(connection)) >= SCHEMA_VERSION:
            return
        for script in _MIGRATIONS[version:]:
            for statement in script.split(";"):
                connection.execute(statement)
        connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def _schema_version(connection: sqlite3.Connection) -> int:
    return connection.execute("PRAGMA user_version").fetchone()[0]


@contextlib.contextmanager
def connect(
    state_root: pathlib.Path | None = None, *, create: bool = True, wait_seconds: float | None = None
) -> Generator[sqlite3.Connection]:
    path = database_path(state_root)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True, mode=private_directory.MODE)
        if not path.exists():
            _create_database(path)
    connection = sqlite3.connect(
        path if create else f"{path.as_uri()}?mode=rw",
        uri=not create,
        timeout=WRITE_WAIT_SECONDS if wait_seconds is None else wait_seconds,
        isolation_level=None,
    )
    try:
        connection.row_factory = sqlite3.Row
        sqlite_sync.configure(connection)
        _migrate(connection)
        yield connection
    finally:
        connection.close()


def exists(state_root: pathlib.Path | None = None) -> bool:
    return database_path(state_root).exists()


@contextlib.contextmanager
def transaction(connection: sqlite3.Connection) -> Generator[sqlite3.Connection]:
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield connection
    except BaseException:
        _roll_back(connection)
        raise
    connection.execute("COMMIT")


@contextlib.contextmanager
def snapshot(connection: sqlite3.Connection) -> Generator[None]:
    """この中の読み取りを全て同じ時点のDBに対して行う。書き込みは待たせず、この中では書かない。

    担当の行と依頼を別々に読むと、間に追送が渡った担当を、古い行と渡った後の依頼から「終わって何も残らない」と答える。
    pyfltr: allow-comment(判断の理由)
    """
    connection.execute("BEGIN")
    try:
        yield
    finally:
        _roll_back(connection)


def _roll_back(connection: sqlite3.Connection) -> None:
    """容量不足などではSQLiteが先に取り消しており、重ねて取り消すと、その失敗が元の理由を隠す。
    pyfltr: allow-comment(外部制約)
    """
    if connection.in_transaction:
        connection.execute("ROLLBACK")


def lock_name(agent_id: str) -> str:
    return f"agent-{agent_id}"


def _lock_path(name: str, state_root: pathlib.Path | None) -> pathlib.Path:
    return directory(state_root) / "locks" / f"{name}.lock"


@contextlib.contextmanager
def _one_try_at_a_time(state_root: pathlib.Path | None) -> Generator[None]:
    """`held`は一瞬だけロックを取って確かめるため、同時に取ろうとした側が、持ち主がいるとみなして止まる。

    取る操作と確かめる操作を1つずつ通し、断られるのは本当の持ち主がいる時だけにする。 pyfltr: allow-comment(判断の理由)
    """
    with _lock_path("one-try-at-a-time", state_root).open("a+b") as door:
        file_lock.acquire_lock(door)
        try:
            yield
        finally:
            file_lock.release_lock(door)


@contextlib.contextmanager
def hold(name: str, state_root: pathlib.Path | None = None) -> Generator[BinaryIO | None]:
    path = _lock_path(name, state_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        with _one_try_at_a_time(state_root):
            taken = _try(handle)
        if not taken:
            yield None
            return
        try:
            yield handle
        finally:
            file_lock.release_lock(handle)


def held(name: str, state_root: pathlib.Path | None = None) -> bool:
    path = _lock_path(name, state_root)
    if not path.exists():
        return False
    with path.open("a+b") as handle, _one_try_at_a_time(state_root):
        if not _try(handle):
            return True
        file_lock.release_lock(handle)
        return False


def _try(handle: BinaryIO) -> bool:
    try:
        file_lock.acquire_lock(handle, blocking=False)
    except OSError:
        return False
    return True


def setting(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return None if row is None else row["value"]
