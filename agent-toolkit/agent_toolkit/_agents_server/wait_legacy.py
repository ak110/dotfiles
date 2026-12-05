"""旧版の`atk agents wait`が残した待機runと退避物を読むだけの互換層。  pyfltr: allow-comment

旧版は`wait-results/<書込主体>/<run_id>.json`に待機runを、同名のディレクトリに待ち行列から取り出した原本
（`results/`、`notices/`、移譲時の`handoff-results/`）を置いた。
更新途中は旧版の待機CLIが同じrunを読み書きし続けるため、新版はrun・退避物・旧版の受領記録を読むだけにする。
ロックを取らず、何も消さず、移さない。
案内前（`running`・`published`）のrunの退避物と、案内済み（`foreground-delivered`・`consumed`）のrunでも出力の行に無いsessionの退避物、
`handoff-results/`の未受領（`received: false`）の結果を候補とする。
旧版は移譲済みの子の行を出力から除いて退避物を後任用に残したため、それらは案内されていない。
候補のうち案内の記録に鍵の無いものを待機が案内し、鍵を新版の記録にだけ書く。
旧版の待機が同じ結果を同時に案内する重複は、at-least-onceの契約の内側として許す。
読めないファイルと書きかけのファイルは候補に加えず、次の確認で読み直す。
案内済みのrunの行は、本文の受領と進捗の受領の証拠を引き継ぐため、runの所在を添えて案内の記録へ写す。
旧版の証拠はrunのパスを参照し、`journal_reference`がそれを記録の行へ読み替える。
旧版が同じ表を読み書きする間は所有表の`wait_stashes`列を残す（`STASH_COLUMN`）。
旧形式のファイル・列・本モジュールは、全ての利用環境が新版になった後の版で消す。
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import pathlib
import sqlite3
from collections.abc import Iterable
from typing import Any

from agent_toolkit._agents_server import delegation_ownership, retained_results, shared_layout, wait_journal
from agent_toolkit._common import json_lines, state_paths
lazy from agent_toolkit._agents_server import notice_inbox, wait_status

_DELIVERED = frozenset({"foreground-delivered", "consumed"})
_LEGACY_RUN_KEY = "legacy_run"


@dataclasses.dataclass(frozen=True)
class Item:
    """旧版の退避物にある未案内の終了か通知の1件。  pyfltr: allow-comment

    移譲された子（`transfer`あり）は移譲先の会話が、それ以外はrunの`(root, 書込主体)`が受け取る。
    案内の鍵は、待ち行列の経路と同じroot（移譲された子は移譲前のroot）の記録に置く。
    """

    session_id: str
    run_root: str
    run_writer: str
    transfer: delegation_ownership.Transfer | None
    key: str
    result: dict[str, Any] | None = None
    notice: notice_inbox.PendingNotice | None = None

    @property
    def journal_root(self) -> str:
        return self.transfer.source_root if self.transfer is not None else self.run_root

    def addressed_to(self, root: str, writer: str, recipient: str | None) -> bool:
        if self.transfer is not None:
            return self.transfer.owner == recipient
        return (self.run_root, self.run_writer) == (root, writer)


def unannounced(state_root: pathlib.Path | None = None, *, roots: Iterable[str] | None = None) -> list[Item]:
    """旧版の退避物のうち、案内の記録に鍵の無い終了と通知を返す。  pyfltr: allow-comment

    `roots`を渡すとそのrootのrunだけを読む。
    """
    snapshots: dict[str, wait_journal.Snapshot] = {}
    transfers: dict[str, delegation_ownership.Transfer | None] = {}
    items: dict[tuple[str, str], Item] = {}
    for run_path in _run_paths(state_root, roots):
        root, writer = run_path.parent.parent.parent.name, run_path.parent.name
        for session_id, result, notice in _candidates(run_path):
            if session_id not in transfers:
                transfers[session_id] = delegation_ownership.lookup(session_id, state_root)
            if result is not None:
                key = wait_journal.end_key(session_id, retained_results.result_end(result))
            else:
                assert notice is not None
                key = wait_status.notice_key(session_id, notice_inbox.wait_notice(notice))
            item = Item(session_id, root, writer, transfers[session_id], key, result, notice)
            if item.journal_root not in snapshots:
                snapshots[item.journal_root] = wait_journal.read(wait_journal.journal_path(item.journal_root, state_root))
            if key not in snapshots[item.journal_root]:
                items.setdefault((item.journal_root, key), item)
    return list(items.values())


def record_delivered(state_root: pathlib.Path | None = None, *, deadline: float | None = None) -> None:
    """案内済みのrunの出力の行を、runの所在を添えて案内の記録へ写す。写し済みの行は鍵で除く。  pyfltr: allow-comment

    記録のロックを期限までに取れないrootは次の待機で写す。
    """
    for run_path in _run_paths(state_root, None):
        try:
            run = _load(run_path)
        except _Unreadable:
            continue
        if not isinstance(run, dict) or run.get("status") not in _DELIVERED:
            continue
        root, writer = run_path.parent.parent.parent.name, run_path.parent.name
        marker = _marker(run_path)
        items = [
            (["legacy-run:" + marker + ":" + row["session_id"]], _receipt_row(row, run, marker)) for row in _output_rows(run)
        ]
        if not items:
            continue
        # 旧版の宛先は書込主体の名前が示す会話（`root.json`はroot自身）である。  # pyfltr: allow-comment
        recipient = root if writer == "root.json" else writer.removesuffix(".json")
        try:
            wait_journal.record(root, items, recipient=recipient, state_root=state_root, deadline=deadline)
        except OSError as error:
            _LOG.info("legacy_wait_receipts_deferred path=%s error=%s", run_path, error)


def _receipt_row(row: dict[str, Any], run: dict[str, Any], marker: str) -> dict[str, Any]:
    session_id = row["session_id"]
    recorded: dict[str, Any] = {"session_id": session_id, _LEGACY_RUN_KEY: marker}
    for key in ("status", "agent_message_path", wait_journal.SAVED_BODY_RECEIPT_KEY):
        if key in row:
            recorded[key] = row[key]
    turns = run.get("result_turns")
    turn = (turns if isinstance(turns, dict) else {}).get(session_id, row.get("turn_seq"))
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
    return recorded


STASH_COLUMN = "wait_stashes TEXT NOT NULL DEFAULT '[]'"
"""旧版が移譲先へ退避物の所在を渡した列。新版は読まず、挿入時に空の一覧を書く。  pyfltr: allow-comment

更新途中の旧版（更新前から動く待機CLIを含む）は同じ表を`SELECT *`の6列で読み、6つの値で挿入するため、列を残す。
"""


def keep_stash_column(connection: sqlite3.Connection) -> None:
    """旧版の列を消した版が作った表へ列を戻す。  pyfltr: allow-comment"""
    if "wait_stashes" not in {row[1] for row in connection.execute("PRAGMA table_info(ownership)")}:
        connection.execute(f"ALTER TABLE ownership ADD COLUMN {STASH_COLUMN}")


def journal_reference(value: object, session_id: str) -> tuple[pathlib.Path, int] | None:
    """旧版の証拠が指す待機runのパスを、写した案内の記録の行（記録のパスと`seq`）へ読み替える。  pyfltr: allow-comment"""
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


def _run_paths(state_root: pathlib.Path | None, roots: Iterable[str] | None) -> list[pathlib.Path]:
    base = (state_paths.state_dir() if state_root is None else state_root) / "agents-server"
    try:
        paths = [
            path
            for pattern in (
                [f"{root}/wait-results/*/*.json" for root in roots] if roots is not None else ["*/wait-results/*/*.json"]
            )
            for path in base.glob(pattern)
        ]
    except OSError:
        return []
    return sorted(
        path for path in paths if path.name != "current.json" and shared_layout.valid_session_id(path.parent.parent.parent.name)
    )


type _Candidate = tuple[str, dict[str, Any] | None, notice_inbox.PendingNotice | None]
_CACHE: dict[pathlib.Path, tuple[tuple[Any, ...], tuple[_Candidate, ...]]] = {}
"""runごとの候補。runと退避物の更新時刻と大きさが変わらない間は読み直さない。  pyfltr: allow-comment"""


def _candidates(run_path: pathlib.Path) -> tuple[_Candidate, ...]:
    stash = run_path.with_suffix("")
    stamp = _stamp(run_path, stash)
    if stamp is None:
        return ()
    cached = _CACHE.get(run_path)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    found, complete = _read_candidates(run_path, stash)
    if complete:
        _CACHE[run_path] = (stamp, found)
    return found


def _stamp(run_path: pathlib.Path, stash: pathlib.Path) -> tuple[Any, ...] | None:
    paths = [
        run_path,
        *(pathlib.Path(directory, name) for directory, _subdirectories, names in os.walk(stash) for name in names),
    ]
    try:
        return tuple(sorted((str(path), (stat := path.stat()).st_mtime_ns, stat.st_size) for path in paths))
    except OSError:
        return None


def _read_candidates(run_path: pathlib.Path, stash: pathlib.Path) -> tuple[tuple[_Candidate, ...], bool]:
    """runと退避物から候補を読む。  pyfltr: allow-comment

    読めないファイルを候補に加えなかった場合は第2要素を偽にし、次の確認で読み直す。
    """
    try:
        run = _load(run_path)
    except _Unreadable as error:
        _LOG.info("legacy_wait_run_skipped %s", error)
        return (), False
    if not isinstance(run, dict):
        return (), False
    announced = {row["session_id"] for row in _output_rows(run)} if run.get("status") in _DELIVERED else set()
    found: list[_Candidate] = []
    complete = True
    for path in sorted(stash.rglob("*.json")) if stash.is_dir() else ():
        kind = path.relative_to(stash).parts[0]
        session_id = path.name.partition(".")[0]
        if session_id in announced or not shared_layout.valid_session_id(session_id) or path.parent.name != kind:
            continue
        try:
            payload = _load(path)
            if kind == "results":
                found.append((session_id, _result(path, payload), None))
            elif kind == "handoff-results":
                found.extend((session_id, result, None) for result in _unreceived(path, payload))
            elif kind == "notices":
                found.append((session_id, None, _notice(path, session_id, payload)))
        except _Unreadable as error:
            _LOG.info("legacy_wait_file_skipped %s", error)
            complete = False
    return tuple(found), complete


def _result(path: pathlib.Path, payload: object) -> dict[str, Any]:
    """待ち行列が読める結果（`status`が文字列の辞書）かを確かめる。  pyfltr: allow-comment"""
    if not isinstance(payload, dict) or not isinstance(payload.get("status"), str):
        raise _Unreadable(f"{path}: 結果の形式ではない（statusが文字列の辞書でない）")
    return payload


def _unreceived(path: pathlib.Path, snapshot: object) -> list[dict[str, Any]]:
    """旧版の移譲の退避（`{鍵: {payload, received, received_by?}}`）の未受領の結果を返す。  pyfltr: allow-comment"""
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


def _notice(path: pathlib.Path, session_id: str, payload: object) -> notice_inbox.PendingNotice:
    if (
        isinstance(payload, dict)
        and payload.get("version") == 1
        and payload.get("session_id") == session_id
        and isinstance(payload.get("sent_at"), str)
        and isinstance(payload.get("body"), str)
    ):
        return notice_inbox.PendingNotice(path, payload["sent_at"], payload["body"])
    raise _Unreadable(f"{path}: 通知の形式ではない")


def _output_rows(run: dict[str, Any]) -> list[dict[str, Any]]:
    """旧版が前景へ出力した行（本文を除いたJSON Lines）のうち、sessionの行を返す。  pyfltr: allow-comment"""
    output = run.get("output")
    if run.get("status") not in _DELIVERED or run.get("stream", "stdout") != "stdout" or not isinstance(output, str):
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


class _Unreadable(Exception):
    """在るのに読めない、書きかけ、または解釈できない。次の確認で読み直す。  pyfltr: allow-comment"""


def _load(path: pathlib.Path) -> object:
    """JSONを読む。読めないか解釈できなければ`_Unreadable`を送出する。  pyfltr: allow-comment"""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise _Unreadable(f"{path}: {error}") from error
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise _Unreadable(f"{path}: {error}") from error


_LOG = logging.getLogger("agent-toolkit.agents-server.wait")
