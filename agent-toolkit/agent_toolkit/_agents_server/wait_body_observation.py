from __future__ import annotations

import hashlib
import pathlib
import re
from typing import Any

from agent_toolkit._agents_server import shared_layout, wait_file, wait_journal
from agent_toolkit._atk.managed_temp.creation import find_session_temp
from agent_toolkit._common import session_registry, session_state
lazy from agent_toolkit._agents_server import wait_legacy

BODY_DIRECTORY = "agents-wait"


def remember_delivery(recipient: str | None, delivered: dict[str, tuple[pathlib.Path, int, int]]) -> None:
    """本文を案内した子ごとに、案内の記録とその行（`seq`）、turnを受け取った会話の状態へ残す。  pyfltr: allow-comment"""
    if not recipient or not delivered:
        return

    def remember(state: dict) -> dict | None:
        records = state.get("agents_server_sessions")
        if not isinstance(records, dict):
            return None
        changed = False
        for identifier, (journal, seq, turn) in delivered.items():
            record = records.get(identifier)
            if not isinstance(record, dict) or record.get("pending_observation") is not True:
                continue
            reference = {"path": str(journal), "seq": seq, "turn": turn}
            previous = record.get("wait_result_run")
            if isinstance(previous, dict) and type(known := previous.get("turn")) is int and known > turn:
                continue
            if previous != reference:
                record["wait_result_run"] = reference
                changed = True
        return state if changed else None

    session_state.update_state(recipient, remember)


def _matching_body(row: dict[str, Any], recipient: str, session_id: str, directory: pathlib.Path) -> bool:
    receipt = row.get(wait_journal.SAVED_BODY_RECEIPT_KEY)
    if not isinstance(receipt, dict) or receipt.get("recipient") != recipient:
        return False
    path_text = row.get("agent_message_path")
    if not isinstance(path_text, str):
        return False
    path = pathlib.Path(path_text)
    if path.parent != directory or re.fullmatch(rf"{re.escape(session_id)}(?:-[1-9][0-9]{{0,3}})?\.md", path.name) is None:
        return False
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        return False
    stamp = wait_file.stamp(path)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return digest == receipt.get("sha256") and wait_file.stamp(path) == stamp


def _current_turn(session_id: str) -> int | None:
    resolution = session_registry.resolve(session_id)
    if resolution.state is session_registry.Resolution.TERMINAL and not resolution.resume_pending:
        return resolution.recorded_turn_seq
    return None


def was_delivered(recipient: str, session_id: str, reference: dict) -> bool:
    """会話の状態が指す案内の記録の行が、現在のturnの本文を受け取った会話へ案内したものかを返す。  pyfltr: allow-comment"""
    if not shared_layout.valid_session_id(session_id):
        return False
    path_text, seq, turn = reference.get("path"), reference.get("seq"), reference.get("turn")
    if not isinstance(path_text, str) or type(turn) is not int:
        return False
    try:
        if type(seq) is not int:
            # 更新前の版が残した参照は`seq`を持たず、待機runを指す。  # pyfltr: allow-comment
            located = wait_legacy.journal_reference(path_text, session_id)
            if located is None:
                return False
            path_text, seq = str(located[0]), located[1]
        journal = pathlib.Path(path_text)
        if not journal.is_absolute():
            return False
        entry = wait_journal.find(journal, seq)
        if entry is None or entry["row"].get("session_id") != session_id or entry["row"].get("turn_seq") != turn:
            return False
        if _current_turn(session_id) != turn or (area := find_session_temp(recipient)) is None:
            return False
        return _matching_body(entry["row"], recipient, session_id, area / BODY_DIRECTORY) and _current_turn(session_id) == turn
    except OSError, UnicodeError, ValueError:
        return False
