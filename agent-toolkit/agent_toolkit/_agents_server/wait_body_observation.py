from __future__ import annotations

import hashlib
import json
import pathlib
import re
from collections.abc import Iterator
from typing import Any

from agent_toolkit._agents_server import shared_layout, wait_file, wait_run
from agent_toolkit._atk.managed_temp.creation import find_session_temp
from agent_toolkit._common import session_registry, session_state
from agent_toolkit._common.json_lines import split_lines

BODY_DIRECTORY = "agents-wait"


def add_receipt(row: dict[str, Any], recipient: str | None, turns: dict[str, int]) -> None:
    identifier = row.get("session_id")
    body = row.get("agent_message")
    path = row.get("agent_message_path")
    if recipient and isinstance(identifier, str) and identifier in turns and isinstance(path, str) and isinstance(body, str):
        row[wait_run.SAVED_BODY_RECEIPT_KEY] = {
            "recipient": recipient,
            "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        }


def _saved_rows(output: str) -> Iterator[dict[str, Any]]:
    for line in split_lines(output):
        if line.strip() and isinstance(row := json.loads(line), dict):
            yield row


def remember_run(recipient: str | None, run_path: pathlib.Path, output: str, turns: dict[str, int]) -> None:
    if not recipient or not turns:
        return
    children = {
        identifier
        for row in _saved_rows(output)
        if isinstance(identifier := row.get("session_id"), str)
        and identifier in turns
        and isinstance(receipt := row.get(wait_run.SAVED_BODY_RECEIPT_KEY), dict)
        and receipt.get("recipient") == recipient
    }
    if not children:
        return

    def remember(state: dict) -> dict | None:
        records = state.get("agents_server_sessions")
        if not isinstance(records, dict):
            return None
        changed = False
        for identifier in children:
            record = records.get(identifier)
            if not isinstance(record, dict) or record.get("pending_observation") is not True:
                continue
            reference = {"path": str(run_path), "turn": turns[identifier]}
            previous = record.get("wait_result_run")
            if (
                isinstance(previous, dict)
                and (seq := previous.get("turn")) is not None
                and type(seq) is int
                and seq > turns[identifier]
            ):
                continue
            if previous != reference:
                record["wait_result_run"] = reference
                changed = True
        return state if changed else None

    session_state.update_state(recipient, remember)


def _matching_body(row: dict[str, Any], recipient: str, session_id: str, directory: pathlib.Path) -> bool:
    receipt = row.get(wait_run.SAVED_BODY_RECEIPT_KEY)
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
    if not shared_layout.valid_session_id(session_id):
        return False
    path_text, turn = reference.get("path"), reference.get("turn")
    if not isinstance(path_text, str) or type(turn) is not int or not pathlib.Path(path_text).is_absolute():
        return False
    run_path = pathlib.Path(path_text)
    try:
        stamp = wait_file.stamp(run_path)
        run = wait_run.read_run(run_path)
        if not isinstance(run, (wait_run.ForegroundDeliveredRun, wait_run.ConsumedRun)):
            return False
        if run.stream != "stdout" or run.exit_code != 0 or run.result_turns.get(session_id) != turn:
            return False
        if _current_turn(session_id) != turn or (area := find_session_temp(recipient)) is None:
            return False
        for row in _saved_rows(run.output):
            if row.get("session_id") == session_id:
                return (
                    _matching_body(row, recipient, session_id, area / BODY_DIRECTORY)
                    and wait_file.stamp(run_path) == stamp
                    and _current_turn(session_id) == turn
                )
    except OSError, UnicodeError, ValueError:
        return False
    return False
