"""`atk agents wait`が宛先ごとに案内した行の追記記録。  pyfltr: allow-comment

未案内の終了と通知は、委譲元の経路の結果ファイルと通知ファイル（待ち行列）にある。
待機は待ち行列にあって本記録に鍵の無いものを案内し、本記録へ1行1件で追記してから出力し、原本を待ち行列から消す。
同じ識別（`keys`）は二度案内しないため、受領の確認が無くても案内済みの行が再び待機を終わらせることはない。
`seq`は記録の読み位置で、本文の受領や進捗の受領の証拠は`<path>#<seq>`で参照する。
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
from collections.abc import Iterable, Mapping
from typing import Any

from agent_toolkit._agents_server import shared_layout
from agent_toolkit._common import json_lines
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock
from agent_toolkit._common.wi_layout import DATED_NAME

FILE_NAME = "journal.jsonl"
SAVED_BODY_RECEIPT_KEY = "saved_body_receipt"
KEEP_ENTRIES = 512
"""切り詰めた後に残す行数。案内済みの原本は案内と同時に消えるため、古い行は重複の判定に使わない。  pyfltr: allow-comment"""
MAX_RECORD_BYTES = 8 * 1024 * 1024


def directory(root_session_id: str, writer: str, state_root: pathlib.Path | None = None) -> pathlib.Path:
    return shared_layout.status_directory(root_session_id, state_root) / "wait-results" / writer


def journal_path(root_session_id: str, writer: str, state_root: pathlib.Path | None = None) -> pathlib.Path:
    return directory(root_session_id, writer, state_root) / FILE_NAME


def reference(path: pathlib.Path, seq: int) -> str:
    return f"{path}#{seq}"


def parse_reference(value: object) -> tuple[pathlib.Path, int] | None:
    if not isinstance(value, str):
        return None
    path, marker, seq = value.rpartition("#")
    if not marker or not seq.isdigit() or not pathlib.Path(path).is_absolute():
        return None
    return pathlib.Path(path), int(seq)


def entries(path: pathlib.Path) -> list[dict[str, Any]]:
    """記録の全行を返す。改行で終わらない末尾の行と解釈できない行は読み飛ばす。  pyfltr: allow-comment"""
    try:
        if path.stat().st_size > MAX_RECORD_BYTES:
            raise OSError(f"待機の記録が上限を超えています: {path}")
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    # 改行で終わらない末尾は追記の途中で止まった行で、案内の前に止まったため案内済みとして扱わない。  # pyfltr: allow-comment
    text = text[: text.rfind("\n") + 1]
    rows = []
    for line in json_lines.split_lines(text):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(value, dict)
            and isinstance(value.get("seq"), int)
            and isinstance(value.get("keys"), list)
            and isinstance(value.get("row"), dict)
        ):
            rows.append(value)
    return rows


def keys(path: pathlib.Path) -> set[str]:
    return {key for entry in entries(path) for key in entry["keys"] if isinstance(key, str)}


def find(path: pathlib.Path, seq: int) -> dict[str, Any] | None:
    return next((entry for entry in entries(path) if entry["seq"] == seq), None)


def append(path: pathlib.Path, items: Iterable[tuple[list[str], Mapping[str, Any]]], *, recipient: str | None) -> list[int]:
    """案内する行を追記し、各行の`seq`を返す。

    全ての`keys`を記録済みの行は書かず、記録済みの`seq`を返す。
    追記の途中で止まった前回の書込が残した改行の無い末尾は、追記の前に切り詰める。その行は出力前に止まった案内であり、
    原本が待ち行列に残るため次の待機が案内し直す。  pyfltr: allow-comment
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(f"{FILE_NAME}.lock").open("a+b") as lock:
        acquire_lock(lock, blocking=True)
        try:
            _truncate_torn_tail(path)
            current = entries(path)
            known = {key: entry["seq"] for entry in current for key in entry["keys"]}
            last = max((entry["seq"] for entry in current), default=0)
            now = datetime.datetime.now(datetime.UTC).isoformat()
            added: list[dict[str, Any]] = []
            seqs: list[int] = []
            for row_keys, row in items:
                if row_keys and all(key in known for key in row_keys):
                    seqs.append(known[row_keys[0]])
                    continue
                last += 1
                entry: dict[str, Any] = {"seq": last, "at": now, "keys": row_keys, "recipient": recipient, "row": dict(row)}
                added.append(entry)
                known.update(dict.fromkeys(row_keys, last))
                seqs.append(last)
            if not added:
                return seqs
            if len(current) + len(added) > KEEP_ENTRIES * 2:
                kept = [*current, *added][-KEEP_ENTRIES:]
                atomic_write(path, "".join(_line(entry) for entry in kept), fsync=True)
            else:
                with path.open("a", encoding="utf-8") as stream:
                    stream.write("".join(_line(entry) for entry in added))
                    stream.flush()
                    os.fsync(stream.fileno())
            return seqs
        finally:
            release_lock(lock)


def _truncate_torn_tail(path: pathlib.Path) -> None:
    try:
        with path.open("r+b") as stream:
            size = stream.seek(0, os.SEEK_END)
            if size == 0:
                return
            stream.seek(size - 1)
            if stream.read(1) == b"\n":
                return
            stream.seek(0)
            complete = stream.read().rfind(b"\n") + 1
            stream.truncate(complete)
            stream.flush()
            os.fsync(stream.fileno())
    except FileNotFoundError:
        return


def _line(entry: Mapping[str, Any]) -> str:
    return json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"


def delivered_turns(path: pathlib.Path, turns: Mapping[str, int]) -> set[str]:
    return {
        session_id
        for entry in entries(path)
        if isinstance(session_id := entry["row"].get("session_id"), str)
        and isinstance(turn := entry["row"].get("turn_seq"), int)
        and turns.get(session_id) == turn
    }


def previous_completed_body(path: pathlib.Path, session_id: str, turn_seq: int) -> str | None:
    found = None
    for entry in entries(path):
        row = entry["row"]
        turn = row.get("turn_seq")
        if (
            row.get("session_id") == session_id
            and row.get("status") == "completed"
            and isinstance(turn, int)
            and turn < turn_seq
        ):
            body = row.get("agent_message_path")
            found = body if isinstance(body, str) and body else found
    return found


def assignment_wis(body: str) -> frozenset[str]:
    """受領の定型欄だけを読む。  pyfltr: allow-comment"""
    fields = iter(line.rstrip() for line in body.strip("\r\n").splitlines())
    line = next(fields, "")
    names: set[str] = set()
    if line == "計画検査完了":
        for plan in fields:
            if not plan:
                continue
            if not plan.startswith("計画ファイル: ") or not next(fields, "").startswith("統合区分: "):
                break
            record = next(fields, "")
            if not record.startswith("AWI: "):
                break
            names.update(name.strip().strip("`") for name in record.removeprefix("AWI: ").strip("`").split(","))
    else:
        prefix = "受領WI: "
        while line.startswith(prefix):
            names.add(line.removeprefix(prefix).strip("`"))
            line = next(fields, "")
    return frozenset(name for name in names if DATED_NAME.fullmatch(name))


def assignment_notice_body(session_id: str, body: str) -> str:
    start = f'<atk-auto source="agents-notify" kind="delivery" from="delegate:{session_id}">\n'
    end = "</atk-auto>"
    body = body.rstrip()
    return body.removeprefix(start).removesuffix(end) if body.startswith(start) and body.endswith(end) else ""
