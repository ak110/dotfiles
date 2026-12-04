"""旧版の`atk agents wait`が残した待機runの退避物を待ち行列へ戻す、一度きりの移行。  pyfltr: allow-comment

旧版は`wait-results/<書込主体>/<run_id>.json`に待機runを、同名のディレクトリに待ち行列から取り出した原本
（`results/`、`notices/`、移譲時の`handoff-results/`）を置いた。
案内の前（`running`・`published`）のrunの原本は待ち行列へ戻して新版の待機に1回だけ案内させ、
案内済み（`foreground-delivered`・`consumed`）のrunは再案内せずに消す。
移譲された子の原本は移譲前の経路（後任の待機が読む待ち行列）へ戻すため、旧版の`wait_stashes`列は読まない。
全ての利用環境で移行を終えたら、本モジュールと呼び出し元（`agents_wait`、`shared_sweep`、`delegation_ownership`）、
`retained_results.requeue_result`を消す。
"""

from __future__ import annotations

import json
import logging
import pathlib
import shutil
import sqlite3
from typing import Any

from agent_toolkit._agents_server import delegation_ownership, retained_results, shared_layout
from agent_toolkit._common import state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock

_DELIVERED = frozenset({"foreground-delivered", "consumed"})


def migrate(state_root: pathlib.Path | None = None) -> None:
    """全ルートの旧形式の待機runを移す。排他を持つ待機がいる書込主体は、その待機が移す。  pyfltr: allow-comment"""
    base = (state_paths.state_dir() if state_root is None else state_root) / "agents-server"
    try:
        directories = sorted({path.parent for path in base.glob("*/wait-results/*/*.json")})
    except OSError:
        return
    for directory in directories:
        root, writer = directory.parent.parent.name, directory.name
        if not shared_layout.valid_session_id(root):
            continue
        lock_path = shared_layout.status_directory(root, state_root) / "wait-locks" / f"{writer}.lock"
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with lock_path.open("a+b") as lock:
                try:
                    acquire_lock(lock, blocking=False)
                except OSError:
                    continue
                try:
                    _migrate_directory(directory, root, writer, state_root)
                finally:
                    release_lock(lock)
        except OSError as error:
            _LOG.warning("旧形式の待機runを移せない: path=%s error=%s。権限を確認して次の待機で再試行する", directory, error)


def undelivered(path: pathlib.Path) -> bool:
    """案内前の旧形式の待機runか。移行が済むまで期限掃引から保護する。  pyfltr: allow-comment"""
    return (
        path.suffix == ".json"
        and path.name != "current.json"
        and path.parent.parent.name == "wait-results"
        and _status(path) not in _DELIVERED
    )


def drop_stash_column(connection: sqlite3.Connection) -> None:
    """旧版が移譲先へ退避物の所在を渡した列を消す。退避物は`migrate`が移譲前の経路へ戻す。  pyfltr: allow-comment"""
    if "wait_stashes" in {row[1] for row in connection.execute("PRAGMA table_info(ownership)")}:
        connection.execute("ALTER TABLE ownership DROP COLUMN wait_stashes")


def _migrate_directory(directory: pathlib.Path, root: str, writer: str, state_root: pathlib.Path | None) -> None:
    for run_path in sorted(directory.glob("*.json")):
        stash = run_path.with_suffix("")
        if run_path.name != "current.json" and _status(run_path) not in _DELIVERED:
            _requeue(stash, root, writer, state_root)
        shutil.rmtree(stash, ignore_errors=True)
        run_path.unlink(missing_ok=True)
    shutil.rmtree(directory / "api-retry-notices", ignore_errors=True)


def _requeue(stash: pathlib.Path, root: str, writer: str, state_root: pathlib.Path | None) -> None:
    def route(session_id: str) -> tuple[str, str]:
        transfer = delegation_ownership.lookup(session_id, state_root)
        return (transfer.source_root, transfer.source_writer) if transfer is not None else (root, writer)

    def requeue_result(session_id: str, payload: dict[str, Any]) -> None:
        if not shared_layout.valid_session_id(session_id):
            return
        target_root, target_writer = route(session_id)
        retained_results.requeue_result(target_root, session_id, {**payload, "owner_status_file": target_writer}, state_root)

    for path in sorted((stash / "results").glob("*.json")):
        if isinstance(payload := _read(path), dict):
            requeue_result(path.stem, payload)
    for path in sorted((stash / "handoff-results").glob("*.json")):
        snapshot = _read(path)
        for entry in snapshot.values() if isinstance(snapshot, dict) else ():
            if isinstance(entry, dict) and entry.get("received") is False and isinstance(entry.get("payload"), dict):
                requeue_result(path.stem, entry["payload"])
    for path in sorted((stash / "notices").rglob("*.json")):
        session_id = path.name.partition(".")[0]
        if not shared_layout.valid_session_id(session_id):
            continue
        destination = shared_layout.notices_directory(route(session_id)[0], state_root) / path.name
        if not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(destination, path.read_text(encoding="utf-8"), fsync=True)


def _status(path: pathlib.Path) -> object:
    value = _read(path)
    return value.get("status") if isinstance(value, dict) else None


def _read(path: pathlib.Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, json.JSONDecodeError:
        return None


_LOG = logging.getLogger("agent-toolkit.agents-server.wait")
