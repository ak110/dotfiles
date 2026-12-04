"""旧版の`atk agents wait`が残した待機runを新版の待ち行列と案内の記録へ移す、一度きりの移行。  pyfltr: allow-comment

旧版は`wait-results/<書込主体>/<run_id>.json`に待機runを、同名のディレクトリに待ち行列から取り出した原本
（`results/`、`notices/`、移譲時の`handoff-results/`）を置いた。
案内の前（`running`・`published`）のrunの原本は全て待ち行列へ戻し、新版の待機に案内させる。
案内済み（`foreground-delivered`・`consumed`）のrunでも、出力の行に無いsessionの原本は戻す。
旧版は移譲済みの子の行を出力から除いて退避物を後任用に残したため、それらは案内されていない。
`handoff-results/`の未受領（`received: false`）の結果も戻す。
案内済みの行は、本文の受領と進捗の受領の証拠を引き継ぐため、runの所在（`legacy_run`）を添えて案内の記録へ写す。
旧版の証拠はrunのパスを参照し、`journal_reference`がそれを記録の行へ読み替える。
移譲された子の原本は移譲前の経路（後任の待機が読む待ち行列）へ戻すため、旧版の`wait_stashes`列は読まない。
全ての利用環境で移行を終えて旧版の証拠が不要になったら、本モジュールと呼び出し元
（`agents_wait`、`shared_sweep`、`delegation_ownership`、`progress_evidence_lifecycle`、`wait_body_observation`）、
`retained_results.requeue_result`を消す。
"""

from __future__ import annotations

import json
import logging
import pathlib
import shutil
import sqlite3
from typing import Any

from agent_toolkit._agents_server import delegation_ownership, retained_results, shared_layout, wait_journal
from agent_toolkit._common import json_lines, state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock

_DELIVERED = frozenset({"foreground-delivered", "consumed"})
_LEGACY_RUN_KEY = "legacy_run"


def migrate(state_root: pathlib.Path | None = None, *, deadline: float | None = None) -> None:
    """全ルートの旧形式の待機runを移す。排他を持つ待機がいる書込主体は、その待機が移す。  pyfltr: allow-comment

    `deadline`（`time.monotonic`の時刻）までにロックを取れない書込主体は、移さずに次回へ回す。
    """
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
                    _migrate_directory(directory, root, writer, state_root, deadline)
                finally:
                    release_lock(lock)
        except OSError as error:
            _LOG.warning("旧形式の待機runを移せない: path=%s error=%s。権限を確認して次の待機で再試行する", directory, error)


def undelivered(path: pathlib.Path) -> bool:
    """移行前の旧形式の待機runか。未案内の原本を持ちうるため、移行が済むまで期限掃引から保護する。  pyfltr: allow-comment"""
    return (
        path.suffix == ".json"
        and path.name != "current.json"
        and path.parent.parent.name == "wait-results"
        and (_status(path) not in _DELIVERED or path.with_suffix("").is_dir())
    )


def drop_stash_column(connection: sqlite3.Connection) -> None:
    """旧版が移譲先へ退避物の所在を渡した列を消す。退避物は`migrate`が移譲前の経路へ戻す。  pyfltr: allow-comment"""
    if "wait_stashes" in {row[1] for row in connection.execute("PRAGMA table_info(ownership)")}:
        connection.execute("ALTER TABLE ownership DROP COLUMN wait_stashes")


def journal_reference(value: object, session_id: str) -> tuple[pathlib.Path, int] | None:
    """旧版の証拠が指す待機runのパスを、移した案内の記録の行（記録のパスと`seq`）へ読み替える。  pyfltr: allow-comment"""
    if not isinstance(value, str):
        return None
    run_path = pathlib.Path(value)
    if not run_path.is_absolute() or run_path.suffix != ".json" or run_path.parent.parent.name != "wait-results":
        return None
    journal = run_path.parent.parent.parent / wait_journal.DIRECTORY_NAME / wait_journal.FILE_NAME
    marker = _marker(run_path)
    for entry in wait_journal.entries(journal):
        if entry["row"].get(_LEGACY_RUN_KEY) == marker and entry["row"].get("session_id") == session_id:
            return journal, entry["seq"]
    return None


def _marker(run_path: pathlib.Path) -> str:
    return f"{run_path.parent.name}/{run_path.name}"


def _migrate_directory(
    directory: pathlib.Path, root: str, writer: str, state_root: pathlib.Path | None, deadline: float | None
) -> None:
    for run_path in sorted(directory.glob("*.json")):
        stash = run_path.with_suffix("")
        run = _read(run_path)
        if run_path.name != "current.json" and isinstance(run, dict):
            announced: set[str] = set()
            if run.get("status") in _DELIVERED:
                rows = _output_rows(run)
                _record_delivered(root, run_path, run, rows, state_root, deadline)
                announced = {row["session_id"] for row in rows}
            _requeue(stash, root, writer, state_root, deadline, announced)
        shutil.rmtree(stash, ignore_errors=True)
        run_path.unlink(missing_ok=True)
    shutil.rmtree(directory / "api-retry-notices", ignore_errors=True)


def _output_rows(run: dict[str, Any]) -> list[dict[str, Any]]:
    """旧版が前景へ出力した行（本文を除いたJSON Lines）のうち、sessionの行を返す。  pyfltr: allow-comment"""
    output = run.get("output")
    if run.get("stream", "stdout") != "stdout" or not isinstance(output, str):
        return []
    rows = []
    for line in json_lines.split_lines(output):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and shared_layout.valid_session_id(row.get("session_id") or ""):
            rows.append(row)
    return rows


def _record_delivered(
    root: str,
    run_path: pathlib.Path,
    run: dict[str, Any],
    rows: list[dict[str, Any]],
    state_root: pathlib.Path | None,
    deadline: float | None,
) -> None:
    recorded_turns = run.get("result_turns")
    turns: dict[str, Any] = recorded_turns if isinstance(recorded_turns, dict) else {}
    items = []
    for row in rows:
        session_id = row["session_id"]
        recorded: dict[str, Any] = {"session_id": session_id, _LEGACY_RUN_KEY: _marker(run_path)}
        for key in ("status", "agent_message_path", wait_journal.SAVED_BODY_RECEIPT_KEY):
            if key in row:
                recorded[key] = row[key]
        turn = turns.get(session_id, row.get("turn_seq"))
        if isinstance(turn, int):
            recorded["turn_seq"] = turn
        names = sorted(
            {
                name
                for notice in row.get("notices") or ()
                if isinstance(notice, dict) and isinstance(notice.get("body"), str)
                for name in wait_journal.assignment_wis(wait_journal.assignment_notice_body(session_id, notice["body"]))
            }
        )
        if names:
            recorded[wait_journal.NOTICE_WIS_KEY] = names
        items.append(([], recorded))
    if items:
        # 旧版の宛先は書込主体の名前が示す会話（`root.json`はroot自身）である。  # pyfltr: allow-comment
        writer = run_path.parent.name
        recipient = root if writer == "root.json" else writer.removesuffix(".json")
        wait_journal.record(root, items, recipient=recipient, state_root=state_root, deadline=deadline)


def _requeue(
    stash: pathlib.Path,
    root: str,
    writer: str,
    state_root: pathlib.Path | None,
    deadline: float | None,
    announced: set[str],
) -> None:
    """退避物のうち未案内のものを待ち行列へ戻す。案内の記録に終了の鍵があるものは戻さない。  pyfltr: allow-comment"""
    snapshots: dict[str, wait_journal.Snapshot] = {}

    def route(session_id: str) -> tuple[str, str]:
        transfer = delegation_ownership.lookup(session_id, state_root)
        return (transfer.source_root, transfer.source_writer) if transfer is not None else (root, writer)

    def requeue_result(session_id: str, payload: dict[str, Any]) -> None:
        if not shared_layout.valid_session_id(session_id):
            return
        target_root, target_writer = route(session_id)
        if target_root not in snapshots:
            snapshots[target_root] = wait_journal.read(wait_journal.journal_path(target_root, state_root))
        if wait_journal.end_key(session_id, retained_results.result_end(payload)) in snapshots[target_root]:
            return
        retained_results.requeue_result(
            target_root, session_id, {**payload, "owner_status_file": target_writer}, state_root, deadline=deadline
        )

    for path in sorted((stash / "results").glob("*.json")):
        if path.stem not in announced and isinstance(payload := _read(path), dict):
            requeue_result(path.stem, payload)
    for path in sorted((stash / "handoff-results").glob("*.json")):
        snapshot = _read(path)
        for entry in snapshot.values() if isinstance(snapshot, dict) else ():
            if isinstance(entry, dict) and entry.get("received") is False and isinstance(entry.get("payload"), dict):
                requeue_result(path.stem, entry["payload"])
    for path in sorted((stash / "notices").rglob("*.json")):
        session_id = path.name.partition(".")[0]
        if session_id in announced or not shared_layout.valid_session_id(session_id):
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
