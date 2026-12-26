from __future__ import annotations

import datetime
import re
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, Literal, NamedTuple, cast

from agent_toolkit._common import agents_server_tools as _agents_server_tool_names
from agent_toolkit._common import file_times, json_file, launch_tree, record_rows
from agent_toolkit._common import session_record_paths as _record_paths
from agent_toolkit._common.agents_db import is_agent_id, submitted_agent_id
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
)
from agent_toolkit._common.record_rows import is_codex_event
from agent_toolkit._common.session_record_data import (
    _analysis_entry,
    _detect_runtime,
    _gaps,
    _iter_records,
    _json_object,
    _load_records,
    _load_records_checked,
    _parse_timestamp,
    _Record,
    _record_timestamp,
    _RecordLoad,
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

__all__ = [
    "_analysis_entry",
    "_codex_text_blocks",
    "_detect_runtime",
    "_json_object",
    "_load_records",
    "_load_records_checked",
    "_parse_timestamp",
    "_Record",
    "_RecordLoad",
    "_RecordLoadFailure",
    "_RecordRecovery",
    "_record_timestamp",
    "_Runtime",
    "_text_blocks",
    "_timestamp_value",
]


class _CollectedRecord(NamedTuple):
    record_id: str
    path: Path
    records: list[_Record]
    runtime: _Runtime | None
    source_record: str | None
    source_line: int | None
    agent_type: str | None
    role: Literal["main", "subagent", "session"]
    aliases: tuple[str, ...] = ()
    recoveries: tuple[_RecordRecovery, ...] = ()
    gaps: tuple[_RecordLoadFailure, ...] = ()
    fork_context: tuple[_Record, ...] = ()
    fork_parent: str | None = None
    fork_attribution_known: bool = False


class _UnresolvedRecord(NamedTuple):
    record_id: str
    line: int
    kind: Literal["unresolved-record", "unresolved-delegation"] = "unresolved-record"
    reason: str | None = None
    failure_line: int | None = None
    source_record: str | None = None
    source_line: int | None = None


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


def _started_after_boundary(records: list[_Record], boundary: datetime.datetime) -> bool:
    timestamps = [_record_timestamp(record) for record in records]
    known = [timestamp for timestamp in timestamps if timestamp is not None]
    return bool(known) and min(known) > boundary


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


class _UnidentifiedStart(NamedTuple):
    call_id: str
    line: int
    called_at: datetime.datetime | None
    returned_at: datetime.datetime | None


_CALL_DELAY = datetime.timedelta(seconds=2)
"""並列の呼び出しは、起動が終わってから呼び出しの行が記録されることがある（実測で最大0.8秒）。
pyfltr: allow-comment(外部制約)
"""
_START_DELAY = datetime.timedelta(seconds=60)
"""背景へ移った起動の担当は、返答から40秒以内に作られ、次に近い子は返答の128秒後だった。

2026年12月25日のcirceの151会話で、IDを読めない起動98件を測った。 pyfltr: allow-comment(判断の理由)
"""


def _without_agent(starts: Iterable[_UnidentifiedStart], times: Iterable[datetime.datetime]) -> list[_UnidentifiedStart]:
    """起動のうち、直後に始まった担当を割り当てられないもの。1つの担当は1つの起動にだけ割り当てる。

    失敗した起動のやり直しでは後の起動が担当を作るため、後の起動から順に、最も近い担当を割り当てる。
    pyfltr: allow-comment(判断の理由)
    """
    free = sorted(times)
    left = []
    for start in sorted(starts, key=lambda item: item.line, reverse=True):
        found = None
        if start.called_at is not None and start.returned_at is not None:
            first, last = start.called_at - _CALL_DELAY, start.returned_at + _START_DELAY
            found = next((moment for moment in free if first <= moment <= last), None)
        if found is None:
            left.append(start)
        else:
            free.remove(found)
    return left[::-1]


_FAILED_TASK = re.compile(
    r"<tool-use-id>([^<]+)</tool-use-id>(?:(?!</task-notification>).)*?<status>failed</status>", re.DOTALL
)


def _failed_tasks(record: _Record) -> list[str]:
    content = record.entry.get("content") if record.entry.get("type") == "queue-operation" else None
    return _FAILED_TASK.findall(content) if isinstance(content, str) else []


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
_REFUSED_REPLY = "Error executing tool start"


def _result_text(result: ToolResult) -> str:
    return "\n".join(_codex_text_blocks(result.output))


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


def _unidentified_starts(record: _Record, calls: dict[str, _StartCall]) -> list[_UnidentifiedStart]:
    return [
        _UnidentifiedStart(result.identifier, record.line, call.called_at, _record_timestamp(record))
        for result in tool_results(record.entry)
        if result.identifier is not None
        and (call := calls.get(result.identifier)) is not None
        and call.launches
        and result.is_error is not True
        and _REFUSED_REPLY not in (text := _result_text(result))
        and _SUBMITTED_REPLY.search(text) is None
    ]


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


def _codex_mcp_start_rejected(item: dict[str, Any]) -> bool:
    result = item.get("result")
    return isinstance(result, dict) and result.get("isError") is True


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
            found.extend(_started_ids(_result_text(result)))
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


def _delegation_output_call_id(record: _Record, agents_server_call_ids: set[str]) -> str | None:
    result = codex_result(record.entry.get("payload"))
    return result.identifier if result is not None and result.identifier in agents_server_call_ids else None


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


def _resolve_claude_transcript(session_id: str) -> Path:
    found = _record_paths.find_session_record(session_id)
    if found is None or found.engine != "claude":
        raise ValueError(f"対象記録を解決できない: Claude Codeのセッション識別子{session_id}に一致する記録が無い")
    first, *others = found.paths
    if others or first.parent.name == "subagents":
        joined = ", ".join(str(path) for path in found.paths)
        raise ValueError(
            f"対象記録を解決できない: Claude Codeのセッション識別子{session_id}が親セッションの記録1件に一致しない: {joined}"
        )
    return first


def _session_path(
    session_id: str,
    codex_home: str | None = None,
    session_resolver: Callable[[str], tuple[Path, _Runtime] | None] | None = None,
) -> tuple[Path, _Runtime] | None:
    if session_resolver is not None:
        return session_resolver(session_id)
    found = _record_paths.find_session_record(session_id, codex_home=Path(codex_home) if codex_home else None)
    if found is None or found.engine not in _record_paths.RECORD_ENGINES:
        return None
    first, *others = found.paths
    if found.engine == "codex" and others:
        return None
    return first, cast(_Runtime, found.engine)


def _subagent_records(
    source: _CollectedRecord,
    unresolved: list[_UnresolvedRecord],
    modified_since: datetime.datetime | None = None,
    record_loader: Callable[[str], _RecordLoad] = _load_records_checked,
) -> list[_CollectedRecord]:
    if source.runtime != "claude":
        return []
    subagent_dir = source.path.with_suffix("") / "subagents"
    try:
        paths = sorted(subagent_dir.glob("agent-*.jsonl"))
    except OSError:
        return []
    selected: list[_CollectedRecord] = []
    for path in paths:
        if modified_since is not None and not file_times.maybe_written_after(path.stat(), modified_since.timestamp()):
            continue
        loaded = record_loader(str(path))
        records = loaded.records
        if records is None:
            unresolved.append(
                _UnresolvedRecord(
                    f"{source.record_id}/{path.stem}",
                    0,
                    reason=loaded.failure.reason if loaded.failure else None,
                    failure_line=loaded.failure.line if loaded.failure else None,
                )
            )
            continue
        meta_path = path.with_name(f"{path.stem}.meta.json")
        agent_type = (json_file.read_object(meta_path) or {}).get("agentType")
        record_id = f"{source.record_id}/{path.stem}"
        legacy_id = path.stem if source.role == "main" else record_id
        selected.append(
            _CollectedRecord(
                record_id,
                path,
                records,
                _detect_runtime([record.entry for record in records]),
                source.record_id,
                None,
                agent_type if isinstance(agent_type, str) else None,
                "subagent",
                (legacy_id,) if legacy_id != record_id else (),
                loaded.recoveries,
                loaded.gaps,
            )
        )
    return selected


def _collect_records(
    transcript_path: str,
    main_records: list[_Record],
    codex_home: str | None = None,
    boundary: datetime.datetime | None = None,
    *,
    main_only: bool = False,
    session_resolver: Callable[[str], tuple[Path, _Runtime] | None] | None = None,
    modified_since: datetime.datetime | None = None,
    main_recoveries: tuple[_RecordRecovery, ...] = (),
    record_loader: Callable[[str], _RecordLoad] = _load_records_checked,
    state_root: Path | None = None,
) -> tuple[list[_CollectedRecord], list[_UnresolvedRecord]]:
    main_records = [
        record if (normalized := _analysis_entry(record.entry)) is record.entry else record._replace(entry=normalized)
        for record in main_records
    ]
    main_records = [
        record._replace(entry=entry)
        for record, entry in zip(main_records, normalize_entries([record.entry for record in main_records]), strict=True)
    ]
    main_path = Path(transcript_path)
    main_runtime = _detect_runtime([record.entry for record in main_records])
    main_id = _physical_record_id(main_path, main_records, main_runtime)
    collected = [
        _CollectedRecord(
            main_id,
            main_path,
            main_records,
            main_runtime,
            None,
            None,
            None,
            "main",
            ("main",),
            main_recoveries,
        )
    ]
    if main_only:
        return collected, []
    tree = launch_tree.current(state_root)
    seen_paths = {main_path.resolve()}
    seen_sessions: set[str] = set()
    unresolved: list[_UnresolvedRecord] = []
    # サブエージェントの記録と会話の記録が、同じ会話の子を根拠に使うため、会話ごとに集めてから照合する。
    # pyfltr: allow-comment(判断の理由)
    unidentified: dict[str, list[tuple[str, _UnidentifiedStart]]] = {}
    identified: set[str] = set()
    failed: set[str] = set()

    def add_session(source: _CollectedRecord, session_id: str, line: int | None, *, launched: bool = False) -> None:
        if session_id in seen_sessions:
            return
        seen_sessions.add(session_id)

        def missing(reason: str | None, failure_line: int | None = None) -> None:
            unresolved.append(
                _UnresolvedRecord(
                    session_id,
                    line or 0,
                    reason=reason,
                    failure_line=failure_line,
                    source_record=source.record_id,
                    source_line=line,
                )
            )

        resolved_session = _session_path(session_id, codex_home, session_resolver)
        if resolved_session is None:
            missing("record-location-unresolved")
            return
        path, resolved_engine = resolved_session
        resolved = path.resolve()
        if resolved in seen_paths:
            return
        if modified_since is not None and not file_times.maybe_written_after(path.stat(), modified_since.timestamp()):
            return
        loaded = record_loader(str(path))
        records = loaded.records
        if records is None:
            missing(loaded.failure.reason if loaded.failure else None, loaded.failure.line if loaded.failure else None)
            return
        # 担当の後任の会話は、境界より前に起動した担当でも、境界の後に始まることがある。 pyfltr: allow-comment(判断の理由)
        if launched and boundary is not None and _started_after_boundary(records, boundary):
            return
        seen_paths.add(resolved)
        collected.append(
            _CollectedRecord(
                f"{resolved_engine}:{session_id}",
                path,
                records,
                resolved_engine,
                source.record_id,
                line,
                None,
                "session",
                (),
                loaded.recoveries,
                loaded.gaps,
            )
        )

    index = 0
    while index < len(collected):
        source = collected[index]
        index += 1
        conversation = _conversation_id(source)
        launched = () if tree is None else tree.children(conversation)
        launched_ids = {agent.agent_id for agent in launched}
        launch_lines: dict[str, int] = {}
        agents_server_call_ids = _agents_server_call_ids(source.records)
        start_reply_calls = _start_reply_calls(source.records)
        unresolved_delegation_calls: set[str] = set()
        for subagent in _subagent_records(source, unresolved, modified_since, record_loader):
            if boundary is not None and _started_after_boundary(subagent.records, boundary):
                continue
            resolved = subagent.path.resolve()
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            collected.append(subagent)
        for record in source.records:
            if boundary is not None and (timestamp := _record_timestamp(record)) is not None and timestamp > boundary:
                continue
            thread_ids = _thread_ids_from_record(record, agents_server_call_ids | start_reply_calls.keys())
            replied = [call for item in tool_results(record.entry) if (call := start_reply_calls.get(item.identifier or ""))]
            if tree is not None and any(call.continued and all(map(tree.decides, call.continued)) for call in replied):
                # 交代の受付の返答は、元の担当のIDを持たない。 pyfltr: allow-comment(判断の理由)
                continues = True
                thread_ids = [
                    identifier for identifier in thread_ids if not is_agent_id(identifier) or tree.decides(identifier)
                ]
            else:
                continues = False
            identified.update(thread_ids)
            failed.update(_failed_tasks(record))
            call_id = _delegation_output_call_id(record, agents_server_call_ids)
            if call_id and not thread_ids and call_id not in unresolved_delegation_calls:
                unresolved.append(_UnresolvedRecord(source.record_id, record.line, "unresolved-delegation"))
                unresolved_delegation_calls.add(call_id)
            start_item = _codex_mcp_start_item(record.entry)
            if start_item is not None and not thread_ids and not _codex_mcp_start_rejected(start_item):
                unresolved.append(_UnresolvedRecord(source.record_id, record.line, "unresolved-delegation"))
            for start in () if thread_ids or continues else _unidentified_starts(record, start_reply_calls):
                text = "\n".join(_result_text(result) for result in tool_results(record.entry))
                named = {agent_id for agent_id in launched_ids if agent_id in text}
                identified.update(named)
                if not named:
                    unidentified.setdefault(conversation, []).append((source.record_id, start))
            for session_id in thread_ids:
                launch_lines.setdefault(session_id, record.line)
                if tree is None or not tree.decides(session_id):
                    add_session(source, session_id, record.line)
        # 会話の中のサブエージェントが起動した担当は、DBでは会話が起動したものになる。 pyfltr: allow-comment(判断の理由)
        if source.path.parent.name == "subagents":
            continue
        for agent in launched:
            if boundary is not None and datetime.datetime.fromisoformat(agent.created_at) > boundary:
                continue
            for session_id in agent.conversations:
                line = launch_lines.get(agent.agent_id, launch_lines.get(session_id))
                add_session(source, session_id, line, launched=True)
    for conversation, starts in unidentified.items():
        times = [
            datetime.datetime.fromisoformat(moment)
            for agent in (() if tree is None else tree.children(conversation))
            for moment in agent.starts[agent.agent_id in identified :]
        ]
        left = {start.call_id for start in _without_agent([start for _record_id, start in starts], times)}
        unresolved.extend(
            _UnresolvedRecord(record_id, start.line, "unresolved-delegation")
            for record_id, start in starts
            if start.call_id in left and (tree is None or start.call_id not in failed)
        )
    return collected, unresolved


def _conversation_id(item: _CollectedRecord) -> str:
    if item.path.parent.name == "subagents":
        return item.path.parent.parent.name
    return item.record_id.partition(":")[2]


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


def _codex_record_thread_id(item: _CollectedRecord) -> str | None:
    if item.runtime != "codex":
        return None
    return _codex_thread_id_from_records(item.records)
