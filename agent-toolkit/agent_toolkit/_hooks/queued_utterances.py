"""ターン途中の人発話へ通常発話と同じ注記を届ける（Claude Codeのメインだけ）。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import os
import pathlib
from typing import NamedTuple
lazy from collections.abc import Callable

lazy from agent_toolkit._common import automated_prompt, runtime_inserted
lazy from agent_toolkit._common.compaction_copies import recorded_before
lazy from agent_toolkit._common.delegated_session import is_delegated
lazy from agent_toolkit._common.session_state import update_state
lazy from agent_toolkit._common.transcript import queued_prompt_text
lazy from agent_toolkit._hooks import notice_render
lazy from agent_toolkit._hooks.agent_id import is_main_agent_context
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice import formatter, informational

STATE_KEY = "queued_utterance_notices"
_HOOK_ID = "posttooluse"


class QueuedCommand(NamedTuple):
    offset: int
    reference: str
    source_uuid: str
    prompt: str
    human: bool


def read_queued_commands(path: str, start: int) -> tuple[list[QueuedCommand], int]:
    """セッション記録から位置`start`より後の`queued_command`入力と読了位置を返す。  pyfltr: allow-comment"""
    queued: list[tuple[int, bytes]] = []
    position = start
    with pathlib.Path(path).open("rb") as stream:
        stream.seek(start)
        for raw in stream:
            if not raw.endswith(b"\n"):
                break
            position += len(raw)
            if b'"queued_command"' in raw:
                queued.append((position, raw))
    commands: list[QueuedCommand] = []
    for offset, raw in queued:
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        attachment = entry.get("attachment") if isinstance(entry, dict) and entry.get("type") == "attachment" else None
        if not isinstance(attachment, dict) or attachment.get("type") != "queued_command" or entry.get("isSidechain"):
            continue
        if recorded_before(path, entry, offset - len(raw)):
            continue
        prompt = queued_prompt_text(attachment.get("prompt"))
        if not prompt:
            continue
        origin = attachment.get("origin")
        human = (
            isinstance(origin, dict)
            and origin.get("kind") == "human"
            and not runtime_inserted.is_runtime_inserted_text(prompt)
            and not automated_prompt.contains(prompt)
        )
        uuid_val = entry.get("uuid")
        reference = f"queued-{uuid_val}" if isinstance(uuid_val, str) and uuid_val else f"queued-{offset}"
        source_uuid = attachment.get("source_uuid")
        source_uuid = source_uuid if isinstance(source_uuid, str) else ""
        commands.append(QueuedCommand(offset, reference, source_uuid, prompt, human))
    return commands, position


def _identity(command: QueuedCommand) -> str:
    return command.source_uuid or command.reference


def _queued_utterance_notice(command: QueuedCommand) -> str:
    return informational(
        formatter(_HOOK_ID)(notice_render.queued_utterance(prompt=command.prompt), repeat_identity=_identity(command))
    )


def _transcript(payload: dict) -> str | None:
    if (
        not is_main_agent_context(payload)
        or is_codex_payload(payload)
        or is_antigravity_payload(payload)
        or is_delegated(os.environ)
    ):
        return None
    path = payload.get("transcript_path")
    return path if isinstance(path, str) and path else None


def _size(path: str) -> int | None:
    try:
        return pathlib.Path(path).stat().st_size
    except OSError:
        return None


def start_turn(payload: dict, session_id: str) -> None:
    path = _transcript(payload)
    size = _size(path) if path is not None else None
    if not session_id or path is None or size is None:
        return

    def record(state: dict) -> dict:
        state[STATE_KEY] = {"transcript_path": path, "offset": size}
        return state

    update_state(session_id, record)


def _take_new(session_id: str, path: str) -> list[QueuedCommand]:
    found: list[QueuedCommand] = []

    def advance(state: dict) -> dict | None:
        record = state.get(STATE_KEY)
        offset = record.get("offset") if isinstance(record, dict) and record.get("transcript_path") == path else None
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            size = _size(path)
            if size is None:
                return None
            state[STATE_KEY] = {"transcript_path": path, "offset": size}
            return state
        try:
            commands, position = read_queued_commands(path, offset)
        except OSError:
            return None
        found.extend(command for command in commands if command.human)
        if position == offset:
            return None
        state[STATE_KEY] = {"transcript_path": path, "offset": position}
        return state

    update_state(session_id, advance)
    return found


def notices(payload: dict, session_id: str, content_notices: Callable[..., list[str]]) -> list[str]:
    path = _transcript(payload)
    if not session_id or path is None:
        return []
    try:
        commands = _take_new(session_id, path)
    except OSError, ValueError:
        return []
    texts: list[str] = []
    for command in commands:
        texts.extend(content_notices(command.prompt, _HOOK_ID, subject=_identity(command)))
        texts.append(_queued_utterance_notice(command))
    return [text for text in texts if text]
