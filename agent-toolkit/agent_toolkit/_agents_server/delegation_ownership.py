from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import pathlib
import sqlite3
from collections.abc import AsyncGenerator, Generator, Iterable

from agent_toolkit._common import file_lock, session_layout, state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
lazy from agent_toolkit._agents_server import wait_journal, wait_legacy
lazy from agent_toolkit._agents_server.file_operations import run_file_operation

_LOG = logging.getLogger(__name__)
_LOOKUP_CHUNK = 500
"""`lookup_many`が1文で照会するsessionの上限。SQLiteの変数の上限（古い版で999）より小さく取る。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Transfer:
    session_id: str
    owner: str
    physical_parent: str
    source_root: str
    source_writer: str


def transferred_error(identifier: str, recipient: str) -> ActionableError:
    return ActionableError(
        f"session {identifier}は会話 {recipient} へ移譲済みです",
        next_action="移譲先の会話からshow・追送・停止などを行う",
    )


def _database(root: pathlib.Path | None) -> pathlib.Path:
    return (state_paths.state_dir() if root is None else root) / "agents-server" / "sessions" / "delegation-owners.sqlite3"


def change_paths(root: pathlib.Path | None) -> set[pathlib.Path]:
    path = _database(root)
    return {path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-journal")}


@contextlib.contextmanager
def _connect(root: pathlib.Path | None, *, write: bool = False) -> Generator[sqlite3.Connection | None]:
    path = _database(root)
    if not write and not path.is_file():
        yield None
        return
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path.as_uri() + ("?mode=rwc" if write else "?mode=ro"), uri=True)) as connection:
        if write:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS ownership (session_id TEXT PRIMARY KEY, owner TEXT NOT NULL, "
                "physical_parent TEXT NOT NULL, source_root TEXT NOT NULL, source_writer TEXT NOT NULL, "
                f"{wait_legacy.STASH_COLUMN})"
            )
            wait_legacy.keep_stash_column(connection)
            connection.execute("CREATE INDEX IF NOT EXISTS ownership_owner ON ownership(owner)")
            connection.execute("CREATE INDEX IF NOT EXISTS ownership_physical_parent ON ownership(physical_parent)")
        with connection:
            yield connection


def _transfer(row: tuple) -> Transfer:
    """列名を明示して選んだ行を読む。旧版の列（`wait_stashes`）は読まない。  pyfltr: allow-comment"""
    return Transfer(*row)


def _select(connection: sqlite3.Connection, query: str, value: str) -> list[tuple]:
    try:
        return list(connection.execute(query, (value,)))
    except sqlite3.OperationalError as error:
        if str(error) == "no such table: ownership":
            return []
        raise


def lookup(session_id: str, root: pathlib.Path | None = None) -> Transfer | None:
    with _connect(root) as connection:
        if connection is None:
            return None
        rows = _select(
            connection,
            "SELECT session_id, owner, physical_parent, source_root, source_writer FROM ownership WHERE session_id = ?",
            session_id,
        )
        return _transfer(rows[0]) if rows else None


def lookup_many(session_ids: Iterable[str], root: pathlib.Path | None = None) -> dict[str, Transfer]:
    """複数のsessionの移譲を1回の接続で引く。移譲のないsessionは結果に含めない。  pyfltr: allow-comment

    待機の1周で対象ごとに`lookup`を繰り返すと、対象数に比例してデータベースを開くため、1周の照会をこれへまとめる。
    """
    identifiers = sorted(set(session_ids))
    if not identifiers:
        return {}
    with _connect(root) as connection:
        if connection is None:
            return {}
        found: dict[str, Transfer] = {}
        for start in range(0, len(identifiers), _LOOKUP_CHUNK):
            chunk = identifiers[start : start + _LOOKUP_CHUNK]
            try:
                placeholders = ",".join("?" * len(chunk))
                rows = connection.execute(
                    "SELECT session_id, owner, physical_parent, source_root, source_writer FROM ownership "  # noqa: S608
                    f"WHERE session_id IN ({placeholders})",
                    chunk,
                )
                found.update((transfer.session_id, transfer) for transfer in map(_transfer, rows))
            except sqlite3.OperationalError as error:
                if str(error) == "no such table: ownership":
                    return {}
                raise
        return found


def children(owner: str, root: pathlib.Path | None = None) -> list[Transfer]:
    with _connect(root) as connection:
        if connection is None:
            return []
        return [
            _transfer(row)
            for row in _select(
                connection,
                "SELECT session_id, owner, physical_parent, source_root, source_writer FROM ownership WHERE owner = ?",
                owner,
            )
        ]


def physical_children(physical_parent: str, root: pathlib.Path | None = None) -> list[Transfer]:
    with _connect(root) as connection:
        if connection is None:
            return []
        return [
            _transfer(row)
            for row in _select(
                connection,
                "SELECT session_id, owner, physical_parent, source_root, source_writer FROM ownership "
                "WHERE physical_parent = ?",
                physical_parent,
            )
        ]


def refresh_statusline(root: pathlib.Path) -> bool:
    try:
        with _connect(root, write=True) as connection:
            assert connection is not None
            # 所有の更新と直列化し、古い一覧で上書きしない。pyfltr: allow-comment
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute("SELECT session_id, owner, source_root, source_writer FROM ownership ORDER BY session_id")
            keys = ("session_id", "owner", "source_root", "source_writer")
            payload = {"version": 1, "sessions": [dict(zip(keys, row, strict=True)) for row in rows]}
            atomic_write(_database(root).parent.parent / "delegation-statusline.json", json.dumps(payload))
    except OSError, sqlite3.Error:
        _LOG.warning("statusLineの参照を更新できない。移譲済みの担当を指定してtransfer_ownershipを再実行する", exc_info=True)
        return False
    return True


def move(
    session_id: str,
    *,
    previous: str,
    successor: str,
    source: tuple[str, str],
    wait_stashes: tuple[tuple[str, str, str], ...] = (),
    root: pathlib.Path | None = None,
) -> Transfer | None:
    """所有を移す。未案内の項目を読む待ち行列（`source`）は最初の移譲で決まり、以後の移譲でも変えない。  pyfltr: allow-comment

    待ち行列のrootの案内の記録と同じロックの下で書き換え、待機が所有を確かめて案内を確定する区間と直列化する。
    `wait_stashes`は旧版の後任が退避物を探す待機run（`wait_legacy.pending_stashes`）で、旧版の列へ足す。
    """
    source_root, source_writer = source
    if not all(session_layout.valid_session_id(value) for value in (session_id, previous, successor, source_root)):
        raise ValueError("所有を移す会話・sessionまたは配信ルートの識別子が不正")
    if not source_writer.endswith(".json") or not session_layout.valid_session_id(source_writer[:-5]):
        raise ValueError("配信元の書込主体の識別子が不正")
    existing = lookup(session_id, root)
    with wait_journal.locked(existing.source_root if existing is not None else source_root, root):
        return _move(
            session_id,
            previous=previous,
            successor=successor,
            source=(source_root, source_writer),
            wait_stashes=wait_stashes,
            root=root,
        )


def _move(
    session_id: str,
    *,
    previous: str,
    successor: str,
    source: tuple[str, str],
    wait_stashes: tuple[tuple[str, str, str], ...],
    root: pathlib.Path | None,
) -> Transfer | None:
    source_root, source_writer = source
    with _connect(root, write=True) as connection:
        assert connection is not None
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT session_id, owner, physical_parent, source_root, source_writer, wait_stashes FROM ownership "
            "WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            transfer = Transfer(session_id, successor, previous, source_root, source_writer)
            connection.execute(
                "INSERT INTO ownership(session_id, owner, physical_parent, source_root, source_writer, wait_stashes) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (session_id, successor, previous, source_root, source_writer, json.dumps(list(dict.fromkeys(wait_stashes)))),
            )
        else:
            transfer = _transfer(row[:5])
            if transfer.owner == successor:
                return transfer
            if transfer.owner != previous:
                return None
            stashes = list(dict.fromkeys((*_stashes(row[5]), *wait_stashes)))
            transfer = dataclasses.replace(transfer, owner=successor)
            connection.execute(
                "UPDATE ownership SET owner = ?, wait_stashes = ? WHERE session_id = ?",
                (successor, json.dumps(stashes), session_id),
            )
        return transfer


def legacy_stashes(
    owner: str, root: pathlib.Path | None = None
) -> dict[str, tuple[tuple[str, str], tuple[tuple[str, str, str], ...]]]:
    """`owner`が受け取る子ごとの、待ち行列の経路と旧版の列（`wait_stashes`）が示す待機run。  pyfltr: allow-comment"""
    with _connect(root) as connection:
        if connection is None:
            return {}
        try:
            rows = _select(
                connection, "SELECT session_id, source_root, source_writer, wait_stashes FROM ownership WHERE owner = ?", owner
            )
        except sqlite3.OperationalError:
            # 旧版の列を消した版が作った表は列がない。  # pyfltr: allow-comment
            rows = [
                (*row, "[]")
                for row in _select(
                    connection, "SELECT session_id, source_root, source_writer FROM ownership WHERE owner = ?", owner
                )
            ]
        return {
            session_id: ((source_root, source_writer), _stashes(stashes))
            for session_id, source_root, source_writer, stashes in rows
        }


def _stashes(value: object) -> tuple[tuple[str, str, str], ...]:
    """旧版の列の値（`[[root, 書込主体, run], ...]`のJSON）を読む。形の合わない項目は除く。  pyfltr: allow-comment"""
    try:
        items = json.loads(value) if isinstance(value, str) else []
    except json.JSONDecodeError:
        return ()
    if not isinstance(items, list):
        return ()
    return tuple(
        (item[0], item[1], item[2])
        for item in items
        if isinstance(item, list) and len(item) == 3 and all(isinstance(part, str) for part in item)
    )


@contextlib.asynccontextmanager
async def operation_lock(
    root: pathlib.Path, session_id: str, *, force: bool = False, blocking: bool = True
) -> AsyncGenerator[None]:
    if not session_layout.valid_session_id(session_id):
        raise ValueError("対象のsession_idが不正")
    suffix = ".force.lock" if force else ".lock"
    path = _database(root).parent / ".logical-owner-locks" / f"{session_id}{suffix}"
    async with _locked_file(path, blocking=blocking):
        yield


@contextlib.asynccontextmanager
async def transfer_lock(root: pathlib.Path, session_id: str) -> AsyncGenerator[None]:
    async with operation_lock(root, session_id), operation_lock(root, session_id, force=True):
        yield


@contextlib.asynccontextmanager
async def _locked_file(path: pathlib.Path, *, blocking: bool = True) -> AsyncGenerator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        acquired = False

        def remember(_result: None) -> None:
            nonlocal acquired
            acquired = True

        try:
            await run_file_operation(file_lock.acquire_lock, handle, blocking=blocking, on_success=remember)
            yield
        finally:
            if acquired:
                file_lock.release_lock(handle)
