from __future__ import annotations

import json
import pathlib
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any, TypedDict

from agent_toolkit._atk import output_file
from agent_toolkit._common import session_registry
lazy from agent_toolkit._agents_server import result_projection, state

TERMINAL_LINE_PREFIX = "終了行: "
WAIT_BODY_START_PREFIX = "本文開始: session_id="
WAIT_BODY_END_PREFIX = "本文終了: session_id="
NOTICE_FILE_PREFIX = "通知本文ファイル: "


_SUMMARY_LEADING_KEYS = ("session_id", "label", "status", "agent_message_path")
_SUMMARY_EXCLUDED_KEYS = frozenset({"agent_message", "notices"})
_TERMINAL_STATUS_RE = re.compile(r"\sstatus=([a-z_]+)(?:\s|$)")
_SUCCESSOR_RE = re.compile(r"前任 (\S+) は後任 (\S+) へ引き継ぎ済み")
_OVERVIEW_LABEL_CHARS = 40
TERMINAL_OVERVIEW_PREFIX = "終了した担当: "
HANDOFF_REQUIRED_PREFIX = "後任起動が必要な担当: "
HANDOFF_STARTED_PREFIX = "後任起動済みの担当: "


def render(
    rows: Iterable[Mapping[str, Any]],
    *,
    reserved_bytes: int = 0,
    notices_reference: str | None = None,
    for_resume: bool = False,
    reference_only: bool = False,
) -> str:
    notice_count = 0
    required_results: list[str] = []
    notice_session_ids: set[str] = set()
    notice_bodies: list[tuple[str, str]] = []
    terminal_lines: list[tuple[str, tuple[str, str] | None]] = []
    next_actions: list[str] = []
    rows_seen: list[Mapping[str, Any]] = []
    for result in rows:
        rows_seen.append(result)
        notices = result.get("notices")
        if isinstance(notices, list) and notices:
            notice_count += len(notices)
            session_id = result.get("session_id")
            if isinstance(session_id, str):
                notice_session_ids.add(session_id)
                notice_bodies.extend(_notice_bodies(session_id, notices))
        status = result.get("status")
        if status in state.TERMINAL_STATUSES:
            if status != "completed":
                action = result.get("next_action")
                if isinstance(action, str) and action.strip():
                    operation = " ".join(action.splitlines())
                    next_actions.append(f"次の操作: session_id={result.get('session_id')} {operation}\n")
            if reference_only:
                session_id = result.get("session_id")
                message = result.get("agent_message")
                if not result.get("agent_message_path") and isinstance(session_id, str) and isinstance(message, str):
                    required_results.append(body_block(session_id, message))
                terminal_lines.append((terminal_line(result), None))
            else:
                terminal_lines.append((terminal_line(result), _terminal_body(result)))
    overview = _terminal_overview([row for row in rows_seen if row.get("status") in state.TERMINAL_STATUSES])
    notice_line = f"通知: {notice_count}件（session_id: {', '.join(sorted(notice_session_ids))}）\n" if notice_count else ""
    terminal_header = f"終了: {len(terminal_lines)}件\n" if terminal_lines else ""
    notice_file_line = f"{notices_reference}\n" if notice_bodies and notices_reference is not None else ""
    required_notices = "" if notice_file_line else "".join(body_block(*entry) for entry in notice_bodies)
    actions = "".join(next_actions) + overview
    remaining = (
        output_file.auto_save_threshold_bytes()
        - reserved_bytes
        - _utf8_size(actions + notice_line + notice_file_line + required_notices + terminal_header)
        - sum(_utf8_size(f"{line}\n") for line, _body in terminal_lines)
    )
    output = ["" if for_resume else actions, notice_line, notice_file_line, required_notices]
    if reference_only and (notice_file_line or terminal_lines):
        output.append("終了行のagent_message_pathと通知本文ファイルがある場合は、各ファイルの全文を読んでください。\n")
        output.extend(required_results)
    elif notice_file_line:
        for session_id, body in notice_bodies:
            block, remaining = _body_within(session_id, body, remaining)
            output.append(block)
    output.append(terminal_header)
    for line, body_entry in terminal_lines:
        output.append(f"{line}\n")
        if body_entry is not None:
            block, remaining = _body_within(*body_entry, remaining)
            output.append(block)
    return "".join(output)


def _terminal_overview(rows: list[Mapping[str, Any]]) -> str:
    if len(rows) < 2:
        return ""
    entries: list[str] = []
    required: list[str] = []
    started: list[str] = []
    for row in rows:
        name = _overview_name(row)
        entries.append(f"{name}={row.get('status')}")
        action = row.get("next_action")
        if not isinstance(action, str):
            continue
        if match := _SUCCESSOR_RE.search(action):
            started.append(f"{name}→{match.group(2)}")
        elif "--handoff-from" in action:
            required.append(name)
    lines = [f"{TERMINAL_OVERVIEW_PREFIX}{len(rows)}件 {'、'.join(entries)}\n"]
    if required:
        lines.append(f"{HANDOFF_REQUIRED_PREFIX}{len(required)}件 {'、'.join(required)}（操作は「次の操作:」行）\n")
    if started:
        lines.append(f"{HANDOFF_STARTED_PREFIX}{len(started)}件 {'、'.join(started)}\n")
    return "".join(lines)


def _overview_name(row: Mapping[str, Any]) -> str:
    label = row.get("label")
    if not isinstance(label, str) or not label.strip():
        return str(row.get("session_id"))
    short = " ".join(label.split())
    if len(short) > _OVERVIEW_LABEL_CHARS:
        short = short[:_OVERVIEW_LABEL_CHARS] + "…"
    return f"{row.get('session_id')}({short})"


def prepare_notices_reference(
    rows: Iterable[Mapping[str, Any]], write_file: Callable[[str], pathlib.Path]
) -> tuple[str | None, str | None]:
    text = notice_text(rows)
    if not text:
        return None, None
    try:
        return f"{NOTICE_FILE_PREFIX}{write_file(text)}", None
    except OSError as error:
        return None, (
            f"警告: 通知の本文をファイルへ書けない: {error}\n"
            "次の操作: 通知の本文は標準出力に全文を表示した。managed-tempの権限・空き容量を確認する"
        )


def notice_text(rows: Iterable[Mapping[str, Any]]) -> str:
    return "".join(
        _notice_block(session_id, notice)
        for row in rows
        if isinstance(session_id := row.get("session_id"), str) and isinstance(notices := row.get("notices"), list)
        for notice in notices
        if isinstance(notice, dict) and isinstance(notice.get("body"), str)
    )


def _notice_block(session_id: str, notice: Mapping[str, str]) -> str:
    identifier = notice.get("notice_id")
    header = f"通知ID: {identifier}\n" if identifier else ""
    return header + body_block(session_id, notice["body"])


def _notice_bodies(session_id: str, notices: list[Any]) -> list[tuple[str, str]]:
    return [
        (session_id, notice["body"]) for notice in notices if isinstance(notice, dict) and isinstance(notice.get("body"), str)
    ]


def terminal_session_ids(text: str) -> set[str]:
    collected: set[str] = set()
    for line in text.splitlines():
        if not line.startswith(f"{TERMINAL_LINE_PREFIX}session_id="):
            continue
        session_id = line.removeprefix(f"{TERMINAL_LINE_PREFIX}session_id=").split(" ", 1)[0]
        status = _TERMINAL_STATUS_RE.search(line)
        if session_id and status is not None and status.group(1) in state.TERMINAL_STATUSES:
            collected.add(session_id)
    return collected


def terminal_line(result: Mapping[str, Any]) -> str:
    fields = [
        f"session_id={_summary_value(result.get('session_id'))}",
        f"label={_summary_value(result.get('label') or 'なし')}",
        f"status={_summary_value(result.get('status'))}",
        f"agent_message_path={_summary_value(result.get('agent_message_path') or 'なし')}",
        *(
            f"{key}={_summary_value(value)}"
            for key, value in result.items()
            if key not in _SUMMARY_LEADING_KEYS and key not in _SUMMARY_EXCLUDED_KEYS
        ),
    ]
    return f"{TERMINAL_LINE_PREFIX}{' '.join(fields)}"


def _summary_value(value: object) -> str:
    if isinstance(value, str) and value and not value.startswith('"') and not any(char.isspace() for char in value):
        return value
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return re.sub(r"[\x85\u2028\u2029]|\s(?=status=)", lambda m: f"\\u{ord(m[0]):04x}", encoded)


def _terminal_body(result: Mapping[str, Any]) -> tuple[str, str] | None:
    session_id = result.get("session_id")
    body_path = result.get("agent_message_path")
    if not isinstance(session_id, str) or not isinstance(body_path, str):
        return None
    try:
        with pathlib.Path(body_path).open(encoding="utf-8", newline="") as stream:
            return session_id, stream.read()
    except OSError, UnicodeError:
        return None


def body_block(session_id: str, body: str) -> str:
    block = f"{WAIT_BODY_START_PREFIX}{session_id}\n{body}"
    if body and not body.endswith("\n"):
        block += "\n"
    return block + f"{WAIT_BODY_END_PREFIX}{session_id}\n"


def _body_within(session_id: str, body: str, remaining: int) -> tuple[str, int]:
    block = body_block(session_id, body)
    size = _utf8_size(block)
    if size > remaining:
        return "", remaining
    return block, remaining - size


def _utf8_size(text: str) -> int:
    return len(text.encode("utf-8"))


class InterruptedTarget(TypedDict):
    session_id: str
    turn_seq: int
    interruptionReason: session_registry.InterruptionReason
    diagnostics: Mapping[str, object]


def interrupted_targets_text(interrupted_sessions: list[InterruptedTarget]) -> str:
    return "中断で終了した待機対象: interrupted_sessions=" + json.dumps(interrupted_sessions, ensure_ascii=False)


def interrupted_target(
    session_id: str, resolution: session_registry.SessionResolution, state_root: pathlib.Path | None
) -> InterruptedTarget | None:
    error = result_projection.resolution_interruption_error(resolution, state_root=state_root)
    if error is None:
        return None
    return {
        "session_id": session_id,
        "turn_seq": error["diagnostics"]["turn_seq"],
        "interruptionReason": error["interruptionReason"],
        "diagnostics": error["diagnostics"],
    }
