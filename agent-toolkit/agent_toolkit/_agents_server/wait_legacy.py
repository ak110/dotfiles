"""旧版の`atk agents wait`が残した待機runを新版の待ち行列と案内の記録へ移す、一度きりの移行。  pyfltr: allow-comment

旧版は`wait-results/<書込主体>/<run_id>.json`に待機runを、同名のディレクトリに待ち行列から取り出した原本
（`results/`、`notices/`、移譲時の`handoff-results/`）を置いた。
案内の前（`running`・`published`）のrunの原本は全て待ち行列へ戻し、新版の待機に案内させる。
案内済み（`foreground-delivered`・`consumed`）のrunでも、出力の行に無いsessionの原本は戻す。
旧版は移譲済みの子の行を出力から除いて退避物を後任用に残したため、それらは案内されていない。
`handoff-results/`の未受領（`received: false`）の結果も戻す。
runか戻す候補の退避物が在るのに読めない（権限、I/O、解釈の失敗）場合は、そのrunを移さずに原本を全て残し、次回の移行で再試行する。
全ての原本について、移行先へ保存したか、待ち行列に読めるコピーがあるか、案内の記録で案内済みと確かめた後にだけrunと退避物を消す。
移行先が別の内容で占有されていれば原本を残し、移行先の結果が案内された後の移行で再試行する。
書込主体のロックの競合で移せない書込主体は保留として返し、待機が期限内に再試行する。旧版の移譲の受領記録（`results/handoff-receipts/`）は新版が読まないため消す。
案内済みの行は、本文の受領と進捗の受領の証拠を引き継ぐため、runの所在（`legacy_run`）を添えて案内の記録へ写す。
旧版の証拠はrunのパスを参照し、`journal_reference`がそれを記録の行へ読み替える。
移譲された子の原本は移譲前の経路（後任の待機が読む待ち行列）へ戻すため、旧版の`wait_stashes`列は読まない。
旧版が同じ表を読み書きする間は列を残す（`STASH_COLUMN`）。
全ての利用環境で移行を終えて旧版の証拠が不要になったら、列と、本モジュールと呼び出し元
（`agents_wait`、`shared_sweep`、`delegation_ownership`、`progress_evidence_lifecycle`、`wait_body_observation`）、
`retained_results.requeue_result`と`retained_results.Requeue`を消す。
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import os
import pathlib
import shutil
import sqlite3
from collections.abc import Generator
from typing import Any

from agent_toolkit._agents_server import delegation_ownership, retained_results, shared_layout, wait_journal
from agent_toolkit._common import json_lines, state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock

_DELIVERED = frozenset({"foreground-delivered", "consumed"})
_LEGACY_RUN_KEY = "legacy_run"
_HANDOFF_RECEIPTS = "handoff-receipts"
"""旧版の移譲の受領記録（`results/handoff-receipts/<session>.json`）。新版は読まないため移行で消す。  pyfltr: allow-comment"""


def migrate(
    state_root: pathlib.Path | None = None, *, deadline: float | None = None, held: tuple[str, str] | None = None
) -> frozenset[str]:
    """全ルートの旧形式の待機runを移す。ロックの競合で移せない書込主体を保留したrootを返す。  pyfltr: allow-comment

    書込主体の待機のロック（`wait-locks/<書込主体>.lock`）を取れない書込主体と、
    `deadline`（`time.monotonic`の時刻）までに結果か案内の記録のロックを取れない書込主体は、原本を残して保留する。
    保留は「対象なし」と異なり、呼び出し元の待機が期限内に再試行する。
    `held`は呼び出し元が既に待機のロックを持つ`(root, 書込主体)`で、ロックを取り直さずに移す。
    """
    base = (state_paths.state_dir() if state_root is None else state_root) / "agents-server"
    try:
        directories = sorted({path.parent for path in base.glob("*/wait-results/*/*.json")})
    except OSError:
        return frozenset()
    pending: set[str] = set()
    for directory in directories:
        root, writer = directory.parent.parent.name, directory.name
        if not shared_layout.valid_session_id(root):
            continue
        try:
            with _writer_lock(root, writer, state_root, held=(root, writer) == held) as acquired:
                if acquired:
                    _migrate_directory(directory, root, writer, state_root, deadline)
                else:
                    pending.add(root)
        except (retained_results.Busy, wait_journal.Busy) as error:
            _LOG.info("legacy_wait_migration_pending path=%s error=%s", directory, error)
            pending.add(root)
        except OSError as error:
            _LOG.warning("旧形式の待機runを移せない: path=%s error=%s。権限を確認して次の待機で再試行する", directory, error)
    for receipts in base.glob(f"*/results/{_HANDOFF_RECEIPTS}"):
        shutil.rmtree(receipts, ignore_errors=True)
    return frozenset(pending)


@contextlib.contextmanager
def _writer_lock(root: str, writer: str, state_root: pathlib.Path | None, *, held: bool) -> Generator[bool]:
    """書込主体の待機のロックを取れたら真を返す。`held`なら取らずに真を返す。  pyfltr: allow-comment"""
    if held:
        yield True
        return
    lock_path = shared_layout.status_directory(root, state_root) / "wait-locks" / f"{writer}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        try:
            acquire_lock(lock, blocking=False)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            release_lock(lock)


def undelivered(path: pathlib.Path) -> bool:
    """移行前の旧形式の待機runか。未案内の原本を持ちうるため、移行が済むまで期限掃引から保護する。  pyfltr: allow-comment"""
    return (
        path.suffix == ".json"
        and path.name != "current.json"
        and path.parent.parent.name == "wait-results"
        and (_status(path) not in _DELIVERED or path.with_suffix("").is_dir())
    )


STASH_COLUMN = "wait_stashes TEXT NOT NULL DEFAULT '[]'"
"""旧版が移譲先へ退避物の所在を渡した列。新版は読まず、挿入時に空の一覧を書く。  pyfltr: allow-comment

更新途中の旧版（更新前から動く待機CLIを含む）は同じ表を`SELECT *`の6列で読み、6つの値で挿入するため、列を残す。
"""


def keep_stash_column(connection: sqlite3.Connection) -> None:
    """旧版の列を消した版が作った表へ列を戻す。  pyfltr: allow-comment"""
    if "wait_stashes" not in {row[1] for row in connection.execute("PRAGMA table_info(ownership)")}:
        connection.execute(f"ALTER TABLE ownership ADD COLUMN {STASH_COLUMN}")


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


@dataclasses.dataclass(frozen=True)
class _Run:
    """移行前に全て読み終えた1つの待機runと退避物。読めた後にだけ書き込みと削除へ進む。  pyfltr: allow-comment"""

    run: dict[str, Any]
    rows: list[dict[str, Any]]
    results: list[tuple[str, dict[str, Any]]]
    notices: list[tuple[str, str]]


class _Unreadable(Exception):
    """原本が在るのに読めない、または解釈できない。runと退避物は消さずに次回へ残す。  pyfltr: allow-comment"""


def _migrate_directory(
    directory: pathlib.Path, root: str, writer: str, state_root: pathlib.Path | None, deadline: float | None
) -> None:
    for run_path in sorted(directory.glob("*.json")):
        stash = run_path.with_suffix("")
        if run_path.name != "current.json":
            try:
                loaded = _load_run(run_path, stash)
            except _Unreadable as error:
                _LOG.warning(
                    "旧形式の待機runを読めないため原本を保持した: %s。権限と内容を確認する。次の待機で移行を再試行する", error
                )
                continue
            if loaded is None:
                continue
            if loaded.run.get("status") in _DELIVERED:
                _record_delivered(root, run_path, loaded.run, loaded.rows, state_root, deadline)
            if blocked := _requeue(loaded, root, writer, state_root, deadline):
                _LOG.warning(
                    "旧形式の待機runの原本を移行先へ保存できないため保持した: run=%s 移行先=%s。"
                    "移行先の結果を案内した後の待機で移行を再試行する",
                    run_path,
                    ", ".join(blocked),
                )
                continue
        shutil.rmtree(stash, ignore_errors=True)
        run_path.unlink(missing_ok=True)
    shutil.rmtree(directory / "api-retry-notices", ignore_errors=True)


def _load_run(run_path: pathlib.Path, stash: pathlib.Path) -> _Run | None:
    """runと、退避物のうち戻す候補を全て読む。runが既に無ければ`None`を返す。読めない原本があれば`_Unreadable`を送出する。

    案内済みのrunの出力の行にあるsessionの結果は読まない（移行先へ戻さない）。  pyfltr: allow-comment
    """
    run = _load(run_path)
    if run is None:
        return None
    if not isinstance(run, dict):
        raise _Unreadable(f"{run_path}: 最上位が辞書ではない")
    rows = _output_rows(run) if run.get("status") in _DELIVERED else []
    announced = {row["session_id"] for row in rows}
    results: list[tuple[str, dict[str, Any]]] = []
    notices: list[tuple[str, str]] = []
    for path in _stash_files(stash):
        kind = path.relative_to(stash).parts[0]
        if kind == "results" and path.parent == stash / "results" and path.stem not in announced:
            if (payload := _load(path)) is not None:
                results.append((path.stem, _result(path, payload)))
        elif kind == "handoff-results" and path.parent == stash / "handoff-results":
            if (snapshot := _load(path)) is not None:
                results.extend((path.stem, payload) for payload in _unreceived(path, snapshot))
        elif kind == "notices" and path.name.partition(".")[0] not in announced:
            try:
                notices.append((path.name, path.read_text(encoding="utf-8")))
            except FileNotFoundError:
                continue
            except (OSError, UnicodeError) as error:
                raise _Unreadable(f"{path}: {error}") from error
    return _Run(run, rows, results, notices)


def _result(path: pathlib.Path, payload: object) -> dict[str, Any]:
    """待ち行列が読める結果（`status`が文字列の辞書）かを確かめる。  pyfltr: allow-comment"""
    if not isinstance(payload, dict) or not isinstance(payload.get("status"), str):
        raise _Unreadable(f"{path}: 結果の形式ではない（statusが文字列の辞書でない）")
    return payload


def _unreceived(path: pathlib.Path, snapshot: object) -> list[dict[str, Any]]:
    """旧版の移譲の退避（`{鍵: {payload, received, received_by?}}`）の未受領の結果を返す。  pyfltr: allow-comment

    旧版の書込側と同じ構造を求め、外れる項目が1つでもあれば`_Unreadable`を送出する。
    """
    if not isinstance(snapshot, dict) or not snapshot:
        raise _Unreadable(f"{path}: 移譲の退避の形式ではない（空でない辞書でない）")
    unreceived = []
    for key, entry in snapshot.items():
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("payload"), dict)
            or not isinstance(entry.get("received"), bool)
            or ("received_by" in entry and not isinstance(entry["received_by"], str))
        ):
            raise _Unreadable(f"{path}: 移譲の退避の項目{key}の形式を解釈できない")
        if not entry["received"]:
            unreceived.append(_result(path, entry.get("payload")))
    return unreceived


def _stash_files(stash: pathlib.Path) -> list[pathlib.Path]:
    """退避物の`*.json`を全て返す。一覧を読めないディレクトリがあれば`_Unreadable`を送出する。  pyfltr: allow-comment"""
    if not stash.is_dir():
        return []

    def fail(error: OSError) -> None:
        raise _Unreadable(f"{error.filename}: {error}") from error

    return sorted(
        pathlib.Path(directory, name)
        for directory, _subdirectories, names in os.walk(stash, onerror=fail)
        for name in names
        if name.endswith(".json")
    )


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
    marker = _marker(run_path)
    if any(
        entry["row"].get(_LEGACY_RUN_KEY) == marker
        for entry in wait_journal.entries(wait_journal.journal_path(root, state_root))
    ):
        # 前回の移行が写した後、原本を消す前に止まった。写し直さない。  # pyfltr: allow-comment
        return
    recorded_turns = run.get("result_turns")
    turns: dict[str, Any] = recorded_turns if isinstance(recorded_turns, dict) else {}
    items = []
    for row in rows:
        session_id = row["session_id"]
        recorded: dict[str, Any] = {"session_id": session_id, _LEGACY_RUN_KEY: marker}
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
    loaded: _Run,
    root: str,
    writer: str,
    state_root: pathlib.Path | None,
    deadline: float | None,
) -> list[str]:
    """読んだ退避物を待ち行列へ戻し、保存できなかった移行先を返す。  pyfltr: allow-comment

    案内の記録に終了の鍵があるもの（案内済み）と、待ち行列に読めるコピーがあるものは戻さない。
    返す一覧が空の場合だけ、呼び出し元は原本を消してよい。
    """
    blocked: list[str] = []
    snapshots: dict[str, wait_journal.Snapshot] = {}

    def route(session_id: str) -> tuple[str, str]:
        transfer = delegation_ownership.lookup(session_id, state_root)
        return (transfer.source_root, transfer.source_writer) if transfer is not None else (root, writer)

    for session_id, payload in loaded.results:
        if not shared_layout.valid_session_id(session_id):
            continue
        target_root, target_writer = route(session_id)
        if target_root not in snapshots:
            snapshots[target_root] = wait_journal.read(wait_journal.journal_path(target_root, state_root))
        if wait_journal.end_key(session_id, retained_results.result_end(payload)) in snapshots[target_root]:
            continue
        outcome = retained_results.requeue_result(
            target_root, session_id, {**payload, "owner_status_file": target_writer}, state_root, deadline=deadline
        )
        if outcome is retained_results.Requeue.BLOCKED:
            blocked.append(str(shared_layout.results_directory(target_root, state_root) / f"{session_id}.json"))
    for name, text in loaded.notices:
        session_id = name.partition(".")[0]
        if not shared_layout.valid_session_id(session_id):
            continue
        destination = shared_layout.notices_directory(route(session_id)[0], state_root) / name
        if not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(destination, text, fsync=True)
            continue
        try:
            present = destination.read_text(encoding="utf-8") == text
        except OSError, UnicodeError:
            present = False
        if not present:
            blocked.append(str(destination))
    return blocked


def _status(path: pathlib.Path) -> object:
    try:
        value = _load(path)
    except _Unreadable:
        return None
    return value.get("status") if isinstance(value, dict) else None


def _load(path: pathlib.Path) -> object:
    """JSONを読む。不在なら`None`を返し、読めないか解釈できなければ`_Unreadable`を送出する。  pyfltr: allow-comment"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as error:
        raise _Unreadable(f"{path}: {error}") from error
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise _Unreadable(f"{path}: {error}") from error


_LOG = logging.getLogger("agent-toolkit.agents-server.wait")
