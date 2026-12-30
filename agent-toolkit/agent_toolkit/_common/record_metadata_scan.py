from __future__ import annotations

import datetime
import re
from collections import deque
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

from agent_toolkit._common import agents_server_tools as _agents_server_tool_names
from agent_toolkit._common import record_rows
from agent_toolkit._common.agy_records import is_agy_entry, normalize_entries
from agent_toolkit._common.bash_invocations import bash_commands
from agent_toolkit._common.codex_execution_inputs import command_inputs
from agent_toolkit._common.record_operations import (
    ToolCall,
    ToolResult,
    codex_result,
    completed_item,
    tool_calls,
    tool_results,
    virtual_output,
)
from agent_toolkit._common.record_rows import is_codex_event
from agent_toolkit._common.session_ids import is_agent_id, submitted_agent_id
from agent_toolkit._common.session_record_data import (
    _detect_runtime,
    _gaps,
    _iter_records,
    _json_object,
    _Record,
    _record_timestamp,
    _RecordLoadFailure,
    _RecordReadError,
    _RecordRecovery,
    _recoveries,
    _Runtime,
    _text_blocks,
    _timestamp_value,
)
from agent_toolkit._common.shell_segments import resolve_execution_segment
from agent_toolkit._common.shell_tokens import agents_start_operation


class _RecordMetadata(NamedTuple):
    path: Path
    runtime: _Runtime | None = None
    record_id: str = ""
    thread_id: str | None = None
    start: datetime.datetime | None = None
    end: datetime.datetime | None = None
    start_value: Any = None
    end_value: Any = None
    child_ids: tuple[str, ...] = ()
    is_subagent: bool = False
    record_count: int = 0
    recoveries: tuple[_RecordRecovery, ...] = ()
    failure: _RecordLoadFailure | None = None
    child_references: tuple[tuple[str, int], ...] = ()


def _metadata_records(path: Path, skipped: list[record_rows.Skipped]) -> Iterator[_Record]:
    pending: deque[dict[str, str]] = deque()
    for index, record in enumerate(_iter_records(path, skipped)):
        entry = record.entry
        if not is_agy_entry(entry) or "_agy_original" in entry:
            yield record
            continue
        body = entry.get("step_update")
        body = body if isinstance(body, dict) else entry
        prefix = []
        if body.get("type", body.get("step_type")) == "GENERIC" and pending:
            prefix = [{"step_index": 0, "source": "metadata", "type": "PLANNER_RESPONSE", "tool_calls": [pending.popleft()]}]
        normalized = normalize_entries([*prefix, {**entry, "step_index": entry.get("step_index", index)}])[-1]
        if body.get("type", body.get("step_type")) in {"PLANNER_RESPONSE", "agent_response"}:
            pending.clear()
            for block in normalized["message"]["content"]:
                if block.get("type") == "tool_use":
                    pending.append({"id": block["id"], "name": block["name"]})
        yield record._replace(entry=normalized)


def _scan_record_metadata(path: Path) -> _RecordMetadata:
    skipped: list[record_rows.Skipped] = []
    runtime: _Runtime | None = None
    priority: dict[_Runtime | None, int] = {None: 0, "claude": 1, "codex": 2, "agy": 3, "opencode": 4}
    thread_id = None
    start = end = None
    start_value = end_value = None
    calls: set[str] = set()
    references: list[tuple[set[str], tuple[str, ...], tuple[str, ...], int]] = []
    is_subagent = path.parent.name == "subagents"
    count = 0
    try:
        for record in _metadata_records(path, skipped):
            count += 1
            detected = _detect_runtime([record.entry])
            if priority[detected] > priority[runtime]:
                runtime = detected
            if thread_id is None:
                thread_id = _codex_thread_id_from_records([record])
            timestamp = _record_timestamp(record)
            if timestamp is not None:
                if start is None or timestamp < start:
                    start, start_value = timestamp, record.entry["timestamp"]
                if end is None or timestamp > end:
                    end, end_value = timestamp, record.entry["timestamp"]
            calls.update(_agents_server_call_ids([record]), _start_reply_calls([record]))
            payload = record.entry.get("payload")
            source = payload.get("source") if isinstance(payload, dict) else None
            is_subagent |= isinstance(source, dict) and "subagent" in source
            message = record.entry.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            result_ids = (
                {
                    block["tool_use_id"]
                    for block in content
                    if isinstance(block, dict)
                    and block.get("type") == "tool_result"
                    and isinstance(block.get("tool_use_id"), str)
                }
                if isinstance(content, list)
                else set()
            )
            if isinstance(payload, dict) and isinstance(payload.get("call_id"), str):
                result_ids.add(payload["call_id"])
            direct = tuple(_thread_ids_from_record(record, set()))
            conditional = tuple(_thread_ids_from_record(record, result_ids))
            if direct or conditional:
                references.append((result_ids, direct, conditional, record.line))
    except _RecordReadError as error:
        return _RecordMetadata(path, failure=error.failure)

    child_references = tuple(
        dict.fromkeys(
            (child, line) for ids, direct, conditional, line in references for child in (conditional if ids & calls else direct)
        )
    )
    gaps = _gaps(skipped)
    children = tuple(dict.fromkeys(child for child, _line in child_references))
    identity_records = [_Record(0, "", {"type": "session_meta", "payload": {"id": thread_id}})] if thread_id else []
    return _RecordMetadata(
        path,
        runtime,
        _physical_record_id(path, identity_records, runtime),
        thread_id,
        start,
        end,
        start_value,
        end_value,
        children,
        is_subagent,
        count,
        _recoveries(path, skipped),
        gaps[0] if gaps else None,
        child_references=child_references,
    )


class RecordSummary(NamedTuple):
    runtime: _Runtime | None
    record_id: str
    thread_id: str | None
    start_value: Any
    end_value: Any
    child_references: tuple[tuple[str, int], ...]
    failure: _RecordLoadFailure | None
    is_subagent: bool

    @property
    def start(self) -> datetime.datetime | None:
        return _timestamp_value(self.start_value)

    @property
    def end(self) -> datetime.datetime | None:
        return _timestamp_value(self.end_value)

    @property
    def child_ids(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(child for child, _ in self.child_references))


def summary(path: Path) -> RecordSummary:
    meta = _scan_record_metadata(path)
    return RecordSummary(
        meta.runtime,
        meta.record_id,
        meta.thread_id,
        meta.start_value,
        meta.end_value,
        meta.child_references,
        meta.failure,
        meta.is_subagent,
    )


def encode(value: RecordSummary) -> list[Any]:
    return [
        *value[:5],
        [list(reference) for reference in value.child_references],
        None if value.failure is None else list(value.failure),
        value.is_subagent,
    ]


def decode(fields: list[Any]) -> RecordSummary:
    runtime, record_id, thread_id, start_value, end_value, references, failure, is_subagent = fields
    return RecordSummary(
        runtime,
        record_id,
        thread_id,
        start_value,
        end_value,
        tuple((child, line) for child, line in references),
        None if failure is None else _RecordLoadFailure(*failure),
        is_subagent,
    )


def _codex_text_blocks(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    result: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") in {"input_text", "output_text", "text"} and isinstance(block.get("text"), str):
            result.append(block["text"])
    return result


_THREAD_ID_KEYS = ("session_id", "sessionId", "threadId", "conversationId")


_AGENTS_SERVER_TOOL_NAMES = frozenset(
    f"{namespace}{name}"
    for namespace in _agents_server_tool_names.MCP_NAMESPACES
    for name in _agents_server_tool_names.RECORDED_START_OPERATIONS
)


_TASK_RESULT_PATTERN = re.compile(r"<task-notification\b[^>]*>.*?<result>\s*(.*?)\s*</result>", re.DOTALL | re.ASCII)


def _thread_id_from_mapping(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    for key in _THREAD_ID_KEYS:
        thread = value.get(key)
        if isinstance(thread, str) and thread:
            return thread
    structured = value.get("structuredContent")
    if isinstance(structured, dict):
        for key in _THREAD_ID_KEYS:
            thread = structured.get(key)
            if isinstance(thread, str) and thread:
                return thread
    return None


def _agents_server_call_ids(records: list[_Record]) -> set[str]:
    names = {*_AGENTS_SERVER_TOOL_NAMES, "invoke_subagent"}
    return {
        call.identifier
        for record in records
        for call in tool_calls(record.entry)
        if call.identifier is not None and call.name in names
    }


def _shell_commands(call: ToolCall) -> list[str]:
    value = call.decoded_input
    if isinstance(value, str):
        return command_inputs(call.name, value) if call.name == "exec" else []
    command = value.get("command", value.get("cmd")) if isinstance(value, dict) else None
    if isinstance(command, list) and command:
        command = command[-1]
    return [command] if isinstance(command, str) else []


CLI_START = "agents start"


_ASYNC_START_TOOLS = {
    f"{namespace}{operation}": operation
    for namespace in _agents_server_tool_names.MCP_NAMESPACES
    for operation in _agents_server_tool_names.ASYNC_START_RESULT_OPERATIONS
}


def _start_operations(call: ToolCall) -> set[str]:
    """決まった形の結果を残さない起動の操作。MCPの`start`は`_agents_server_call_ids`が扱う。
    pyfltr: allow-comment(判断の理由)
    """
    if (operation := _ASYNC_START_TOOLS.get(call.name) if isinstance(call.name, str) else None) is not None:
        return {operation}
    return {
        operation
        for command in _shell_commands(call)
        # 構文解析は1件数ミリ秒かかるため、起動を含み得るコマンドに限る。 pyfltr: allow-comment(判断の理由)
        if CLI_START in command
        for tokens in bash_commands(command)
        if (operation := agents_start_operation(resolve_execution_segment(list(tokens)).tokens)) is not None
    }


class _StartCall(NamedTuple):
    launches: bool
    """それ自身が担当を起動するか。受付の照会は起動しない。 pyfltr: allow-comment(判断の理由)"""
    called_at: datetime.datetime | None
    continued: tuple[str, ...]


_CONTINUED = re.compile(r"handoff[_-]from[^\w]+(a2-[\w-]+)")


def _start_reply_calls(records: Iterable[_Record]) -> dict[str, _StartCall]:
    return {
        call.identifier: _StartCall(
            operations != {"start_status"},
            _record_timestamp(record),
            tuple(_CONTINUED.findall("\n".join(_shell_commands(call)))),
        )
        for record in records
        for call in tool_calls(record.entry)
        if call.identifier is not None and (operations := _start_operations(call))
    }


_QUOTE = r'\\*"'


_NEXT = r",(?:\s|\\+n)*"


_STARTED_REPLY = re.compile(
    rf"{_QUOTE}session_id{_QUOTE}:\s*{_QUOTE}([\w-]+){_QUOTE}{_NEXT}{_QUOTE}(status|label|engine|root_session_id){_QUOTE}:"
)
"""起動の返答。同じコマンドの追送などの返答も`session_id`を持つため、続く項目まで見る。

Codexの記録では、出力がJSONの文字列の中にもう一度入ることがある。 pyfltr: allow-comment(外部制約)
"""


_SUBMITTED_REPLY = re.compile(
    rf"{_QUOTE}request_id{_QUOTE}:\s*{_QUOTE}([\w-]+){_QUOTE}{_NEXT}{_QUOTE}request_status{_QUOTE}:\s*{_QUOTE}(\w+)"
)


def _result_text(entry: dict[str, Any], result: ToolResult) -> str:
    return "\n".join(_codex_text_blocks(result.output)) or virtual_output(entry)


def _started_ids(text: str) -> list[str]:
    found = [
        identifier
        for identifier, following in _STARTED_REPLY.findall(text)
        # 受付の照会は起動した会話でなくてもできるため、親がDBから決まる担当のIDだけを使う。
        # pyfltr: allow-comment(判断の理由)
        if following in {"status", "root_session_id"} or is_agent_id(identifier)
    ]
    if not found:
        found = [submitted_agent_id(request) for request, status in _SUBMITTED_REPLY.findall(text) if status == "pending"]
    return found


def _codex_mcp_start_item(entry: dict[str, Any]) -> dict[str, Any] | None:
    item = completed_item(entry.get("payload"))
    if (
        is_codex_event(entry)
        and item is not None
        and item.get("type") == "McpToolCall"
        and item.get("server") == "agents_server"
        and isinstance(item.get("tool"), str)
        and item.get("tool") in _agents_server_tool_names.RECORDED_START_OPERATIONS
    ):
        return item
    return None


def _thread_ids_from_record(
    record: _Record,
    agents_server_call_ids: set[str],
) -> list[str]:
    entry = record.entry
    found: list[str] = _native_agent_thread_ids(entry) if "SubAgentActivity" in record.text else []

    def add_mapping(value: Any) -> None:
        mapping = value if isinstance(value, dict) else _json_object(value)
        if not isinstance(mapping, dict):
            return
        session_id = _thread_id_from_mapping(mapping)
        if session_id:
            found.append(session_id)

    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if started := [result for result in tool_results(entry) if result.identifier in agents_server_call_ids]:
        for result in started:
            found.extend(_started_ids(_result_text(entry, result)))
        mcp_meta = entry.get("mcpMeta")
        if isinstance(mcp_meta, dict):
            add_mapping(mcp_meta.get("structuredContent"))

        add_mapping(entry.get("toolUseResult"))

    payload = entry.get("payload")
    if isinstance(payload, dict):
        result = codex_result(payload)
        if result is not None and result.call_id in agents_server_call_ids:
            add_mapping(result.output)
            for text in _codex_text_blocks(result.output):
                add_mapping(text)
        if item := _codex_mcp_start_item(entry):
            add_mapping(item.get("result"))

    notification_texts: list[str] = []
    if entry.get("type") == "queue-operation":
        notification_texts.extend(_text_blocks(entry.get("content")))
    notification_texts.extend(_text_blocks(content))
    for text in notification_texts:
        for match in _TASK_RESULT_PATTERN.finditer(text):
            add_mapping(match.group(1))
    return list(dict.fromkeys(found))


def _native_agent_thread_ids(value: Any) -> list[str]:
    """全記録行の全要素を辿るため、要素ごとの再帰呼び出しとリストの生成を避けて明示的なスタックで走査する。
    数MBの記録の詳細表示で、この走査が所要の大半を占めていた。 pyfltr: allow-comment(判断の理由)
    """
    found: dict[str, None] = {}
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if item.get("type") == "SubAgentActivity":
                thread_id = item.get("agent_thread_id")
                if isinstance(thread_id, str) and thread_id:
                    found[thread_id] = None
            children: Iterable[Any] = item.values()
        elif isinstance(item, list):
            children = item
        else:
            continue
        stack.extend(reversed([child for child in children if isinstance(child, (dict, list))]))
    return list(found)


def _codex_thread_id_from_records(records: list[_Record]) -> str | None:
    for record in records:
        entry = record.entry
        payload = entry.get("payload")
        if entry.get("type") == "session_meta" and isinstance(payload, dict):
            thread_id = payload.get("id")
            if isinstance(thread_id, str) and thread_id:
                return thread_id
    return None


def _physical_record_id(path: Path, records: list[_Record], runtime: _Runtime | None) -> str:
    if runtime == "codex":
        return f"codex:{_codex_thread_id_from_records(records) or path.stem.removeprefix('rollout-')}"
    if runtime == "claude":
        if path.parent.name == "subagents":
            return f"claude:{path.parent.parent.name}/{path.stem}"
        return f"claude:{path.stem}"
    if runtime == "agy" and path.name in {"transcript.jsonl", "transcript_full.jsonl"}:
        return f"agy:{path.parents[2].name}"
    if runtime in {"agy", "opencode"}:
        return f"{runtime}:{path.stem}"
    return f"record:{path.stem}"
