from __future__ import annotations

import json
import re
from typing import Any, NamedTuple

import session_evidence_execution
from agent_toolkit._common import agy_records
from agent_toolkit._common.session_record_data import _json_object, _Record, _text_blocks, _with_entries

_APPLY_PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.MULTILINE)
_CLAUDE_HINT_KEYS = ("command", "CommandLine", "file_path", "path", "Path", "pattern", "url", "query")


def _claude_call_hint(block_input: Any) -> str | None:
    if not isinstance(block_input, dict):
        return None
    for key in _CLAUDE_HINT_KEYS:
        value = block_input.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _codex_call_hint(payload: dict[str, Any]) -> str | None:
    """実行内容の格納先は呼び出しの種類で異なり、`arguments`のJSONへ`command`または`cmd`を持つ呼び出しと、`arguments`を
    持たず自由形式の`input`へ実行内容を埋め込む呼び出し（`exec`など）が実在する。 pyfltr: allow-comment(外部制約)
    """
    arguments = _json_object(payload.get("arguments"))
    if arguments is not None:
        for key in ("command", "cmd"):
            command = arguments.get(key)
            if isinstance(command, list):
                joined = " ".join(part for part in command if isinstance(part, str))
                if joined.strip():
                    return joined.strip()
            elif isinstance(command, str) and command.strip():
                return command.strip()
    value = payload.get("input")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _recorded_input(entry: dict[str, Any], call_id: str | None) -> dict[str, Any]:
    message = entry.get("message", {})
    if isinstance(message, dict) and isinstance(message.get("content"), list):
        for block in message["content"]:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id") == call_id:
                value = block.get("input")
                return value if isinstance(value, dict) else {}
    payload = entry.get("payload", {})
    if isinstance(payload, dict):
        raw = payload.get("arguments", payload.get("input"))
        item = payload.get("item")
        if raw is None and isinstance(item, dict) and item.get("type") == "McpToolCall":
            raw = item.get("arguments")
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str):
            try:
                value = json.loads(raw)
            except ValueError:
                return {}
            return value if isinstance(value, dict) else {}
    return {}


def _recorded_result(entry: dict[str, Any], call_id: str | None, *, restore_virtual: bool = False) -> str | None:
    message = entry.get("message", {})
    if isinstance(message, dict) and isinstance(message.get("content"), list):
        for block in message["content"]:
            if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") == call_id:
                body = "\n".join(_text_blocks(block.get("content")))
                if body or not restore_virtual or entry.get("isVirtual") is not True:
                    return body
                virtual_result = entry.get("toolUseResult")
                value = virtual_result.get("stdout") if isinstance(virtual_result, dict) else virtual_result
                return value if isinstance(value, str) else body
    payload = entry.get("payload", {})
    item = payload.get("item") if isinstance(payload, dict) else None
    if isinstance(item, dict) and item.get("type") in {"McpToolCall", "CommandExecution"}:
        return json.dumps(item.get("result", item), ensure_ascii=False)
    value = payload.get("output") if isinstance(payload, dict) else None
    return value if isinstance(value, str) else None


class _ToolCall(NamedTuple):
    line: int
    timestamp: str | None
    tool: str
    call_id: str | None
    turn_id: str | None
    text: str
    result_line: int | None


def _record_turn_id(entry: dict[str, Any]) -> str | None:
    payload = entry.get("payload")
    if not isinstance(payload, dict):
        return None
    value = payload.get("turn_id")
    if not isinstance(value, str):
        metadata = payload.get("internal_chat_message_metadata_passthrough")
        value = metadata.get("turn_id") if isinstance(metadata, dict) else None
    return value if isinstance(value, str) else None


def _record_tool_calls(records: list[_Record]) -> list[_ToolCall]:
    boundaries = [index for index, record in enumerate(records) if index and record.entry.get("_record_gap_before")]
    if boundaries:
        starts = [0, *boundaries, len(records)]
        return [call for start, end in zip(starts, starts[1:], strict=False) for call in _record_tool_calls(records[start:end])]
    records = _with_entries(records, agy_records.normalize_entries([record.entry for record in records]))
    pending: list[tuple[int, str | None, str, str | None, str | None, str]] = []
    pending_ids: set[str] = set()

    def remember(call: tuple[int, str | None, str, str | None, str | None, str]) -> None:
        pending.append(call)
        if call[3] is not None:
            pending_ids.add(call[3])

    result_lines: dict[str, list[int]] = {}
    active_turn_id: str | None = None
    for record in records:
        raw_timestamp = record.entry.get("timestamp")
        timestamp = raw_timestamp if isinstance(raw_timestamp, str) else None
        recorded_turn_id = _record_turn_id(record.entry)
        payload = record.entry.get("payload")
        payload_type = payload.get("type") if isinstance(payload, dict) else None
        if payload_type == "task_started":
            active_turn_id = recorded_turn_id
        turn_id = recorded_turn_id or active_turn_id
        message = record.entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    name = str(block.get("name", ""))
                    call_id = block.get("id")
                    remember(
                        (
                            record.line,
                            timestamp,
                            name,
                            call_id if isinstance(call_id, str) else None,
                            turn_id,
                            _claude_call_input(name, block.get("input")),
                        )
                    )
                elif block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
                    result_lines.setdefault(block["tool_use_id"], []).append(record.line)
            continue
        if not isinstance(payload, dict):
            continue
        call_id = payload.get("call_id")
        item = payload.get("item")
        if payload_type == "item_completed" and isinstance(item, dict) and item.get("type") == "CommandExecution":
            identity = item.get("id")
            if isinstance(identity, str) and identity in pending_ids:
                continue
            command = item.get("command", "")
            text = session_evidence_execution.command_execution_input(command)
            remember(
                (record.line, timestamp, "CommandExecution", str(identity) if identity is not None else None, turn_id, text)
            )
            if isinstance(identity, str):
                result_lines.setdefault(identity, []).append(record.line)
            continue
        if payload_type == "item_completed" and isinstance(item, dict) and item.get("type") == "McpToolCall":
            identity = item.get("id")
            if isinstance(identity, str) and identity in pending_ids:
                continue
            tool = f"mcp__{item.get('server')}__{item.get('tool')}"
            remember(
                (
                    record.line,
                    timestamp,
                    tool,
                    identity if isinstance(identity, str) else None,
                    turn_id,
                    json.dumps(item.get("arguments", {}), ensure_ascii=False),
                )
            )
            if isinstance(identity, str):
                result_lines.setdefault(identity, []).append(record.line)
            continue
        if payload_type in {"function_call", "custom_tool_call"}:
            name = str(payload.get("name", ""))
            remember(
                (
                    record.line,
                    timestamp,
                    name,
                    call_id if isinstance(call_id, str) else None,
                    turn_id,
                    _codex_call_input(name, payload),
                )
            )
        elif payload_type in {"function_call_output", "custom_tool_call_output"} and isinstance(call_id, str):
            result_lines.setdefault(call_id, []).append(record.line)
        if payload_type in {"task_complete", "turn_aborted"}:
            active_turn_id = None
    calls: list[_ToolCall] = []
    completed_lines = {
        record.line
        for record in records
        if isinstance(record.entry.get("payload"), dict) and record.entry["payload"].get("type") == "item_completed"
    }
    for line, timestamp, name, call_id, turn_id, text in pending:
        result_line = (
            next((value for value in result_lines.get(call_id, ()) if value >= line), None) if call_id is not None else None
        )
        if result_line is None and line in completed_lines:
            result_line = line
        calls.append(_ToolCall(line, timestamp, name, call_id, turn_id, text, result_line))
    return calls


def _claude_call_input(name: str, block_input: Any) -> str:
    hint = _claude_call_hint(block_input)
    if hint is not None:
        return hint
    if not isinstance(block_input, dict):
        return ""
    keys = {"Agent": ("description", "prompt"), "Task": ("description", "prompt"), "Skill": ("skill", "args")}.get(name)
    if keys is not None:
        return " ".join(str(block_input[key]) for key in keys if isinstance(block_input.get(key), str) and block_input[key])
    return json.dumps(block_input, ensure_ascii=False, sort_keys=True)


def _codex_call_input(name: str, payload: dict[str, Any]) -> str:
    raw = payload.get("input")
    if name == "apply_patch" and isinstance(raw, str):
        return " ".join(_APPLY_PATCH_FILE.findall(raw)) or name
    hint = _codex_call_hint(payload)
    if hint is not None:
        return hint
    arguments = payload.get("arguments")
    return arguments if isinstance(arguments, str) else raw if isinstance(raw, str) else ""
