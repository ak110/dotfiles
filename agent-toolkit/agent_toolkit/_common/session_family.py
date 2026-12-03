from __future__ import annotations

import datetime
import json
import re
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, Literal, NamedTuple, cast

from agent_toolkit._common import agents_server_tools as _agents_server_tool_names
from agent_toolkit._common import session_record_paths as _record_paths
from agent_toolkit._common.agy_records import is_agy_entry, normalize_entries
from agent_toolkit._common.session_record_data import (
    _analysis_entry,
    _detect_runtime,
    _iter_record_lines,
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
    _Runtime,
    _text_blocks,
    _timestamp_value,
)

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


def _metadata_records(path: Path, recoveries: list[_RecordRecovery]) -> Iterator[_Record]:
    """メタ走査用にAGYの呼出と結果を対応させ、待機中はIDとツール名だけを保つ。"""
    pending: deque[dict[str, str]] = deque()
    for index, record in enumerate(_iter_record_lines(str(path), recoveries)):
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
    """全期間の関係と期間判定に必要な値を逐行抽出し、読込失敗時は途中結果を破棄する。"""
    recoveries: list[_RecordRecovery] = []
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
        for record in _metadata_records(path, recoveries):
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
            calls.update(_agents_server_call_ids([record]))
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
        tuple(recoveries),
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


_TASK_RESULT_PATTERN = re.compile(r"<task-notification\b[^>]*>.*?<result>\s*(.*?)\s*</result>", re.DOTALL)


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
    """ClaudeとCodexの直接呼び出し形式にある起動ツールの呼び出しIDを返す。"""
    call_ids: set[str] = set()
    for record in records:
        message = record.entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                call_id = block.get("id")
                if isinstance(call_id, str) and block.get("name") in {*_AGENTS_SERVER_TOOL_NAMES, "invoke_subagent"}:
                    call_ids.add(call_id)

        payload = record.entry.get("payload")
        if not isinstance(payload, dict) or payload.get("type") not in ("custom_tool_call", "function_call"):
            continue
        call_id = payload.get("call_id")
        if not isinstance(call_id, str):
            continue
        name = payload.get("name")
        if name in _AGENTS_SERVER_TOOL_NAMES:
            call_ids.add(call_id)
    return call_ids


def _codex_mcp_start_item(entry: dict[str, Any]) -> dict[str, Any] | None:
    """Codexのexec経由で完了したagents_server起動項目を返す。"""
    payload = entry.get("payload")
    item = payload.get("item") if isinstance(payload, dict) else None
    if (
        entry.get("type") == "event_msg"
        and isinstance(payload, dict)
        and payload.get("type") == "item_completed"
        and isinstance(item, dict)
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
    """Claude transcriptとCodex rolloutから委譲先のsession識別子を抽出する。

    識別子は実行系をまたいで一意であるため、呼び出しに現れる実行系の指定は取り出さない。
    """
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
    result_call_ids = (
        {
            block.get("tool_use_id")
            for block in content
            if isinstance(block, dict) and block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str)
        }
        if isinstance(content, list)
        else set()
    )

    if result_call_ids & agents_server_call_ids:
        mcp_meta = entry.get("mcpMeta")
        if isinstance(mcp_meta, dict):
            add_mapping(mcp_meta.get("structuredContent"))

        add_mapping(entry.get("toolUseResult"))

    payload = entry.get("payload")
    if isinstance(payload, dict):
        if payload.get("type") == "custom_tool_call_output" and payload.get("call_id") in agents_server_call_ids:
            output = payload.get("output")
            add_mapping(output)
            for text in _codex_text_blocks(output):
                add_mapping(text)
        if payload.get("type") == "function_call_output" and payload.get("call_id") in agents_server_call_ids:
            output = payload.get("output")
            add_mapping(output)
            for text in _codex_text_blocks(output):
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
    """agents_server起動に対応するCodexの出力レコードから呼び出しIDを返す。"""
    payload = record.entry.get("payload")
    if not isinstance(payload, dict) or payload.get("type") not in ("custom_tool_call_output", "function_call_output"):
        return None
    call_id = payload.get("call_id")
    return call_id if isinstance(call_id, str) and call_id in agents_server_call_ids else None


def _native_agent_thread_ids(value: Any) -> list[str]:
    """Codexの`SubAgentActivity.agent_thread_id`を構造化フィールドから再帰取得する。

    全記録行の全要素を辿るため、要素ごとの再帰呼び出しとリストの生成を避けて明示的なスタックで走査する。
    数MBの記録の詳細表示で、この走査が所要の大半を占めていた。並びは再帰と同じく、親の要素を子の要素より先に深さ優先で並べる。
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
    """Claude Codeのセッション識別子から親transcriptを1件解決する。

    委譲先の記録の解決と同じ探索を使い、Claude Codeの`projects`配下にある親セッションの記録だけを受理する。
    """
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
    """委譲先の記録を`atk agents logs`と共有する解決処理で探し、記録と実行系を返す。

    Codexの記録が複数一致する場合は、別の委譲先の記録を混入させないよう解決できない扱いとする。
    """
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
    """Claude記録に付随するサブエージェント記録をファイル名順で返す。"""
    if source.runtime != "claude":
        return []
    subagent_dir = source.path.with_suffix("") / "subagents"
    try:
        paths = sorted(subagent_dir.glob("agent-*.jsonl"))
    except OSError:
        return []
    selected: list[_CollectedRecord] = []
    for path in paths:
        if modified_since is not None and path.stat().st_mtime < modified_since.timestamp():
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
        try:
            raw_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError, ValueError:
            raw_meta = {}
        agent_type = raw_meta.get("agentType") if isinstance(raw_meta, dict) else None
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
    seen_paths = {main_path.resolve()}
    seen_sessions: set[str] = set()
    unresolved: list[_UnresolvedRecord] = []
    index = 0
    while index < len(collected):
        source = collected[index]
        index += 1
        agents_server_call_ids = _agents_server_call_ids(source.records)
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
            thread_ids = _thread_ids_from_record(record, agents_server_call_ids)
            call_id = _delegation_output_call_id(record, agents_server_call_ids)
            if call_id and not thread_ids and call_id not in unresolved_delegation_calls:
                unresolved.append(_UnresolvedRecord(source.record_id, record.line, "unresolved-delegation"))
                unresolved_delegation_calls.add(call_id)
            start_item = _codex_mcp_start_item(record.entry)
            if start_item is not None and not thread_ids and not _codex_mcp_start_rejected(start_item):
                unresolved.append(_UnresolvedRecord(source.record_id, record.line, "unresolved-delegation"))
            for session_id in thread_ids:
                if session_id in seen_sessions:
                    continue
                seen_sessions.add(session_id)
                resolved_session = _session_path(session_id, codex_home, session_resolver)
                if resolved_session is None:
                    unresolved.append(
                        _UnresolvedRecord(
                            session_id,
                            record.line,
                            reason="record-location-unresolved",
                            source_record=source.record_id,
                            source_line=record.line,
                        )
                    )
                    continue
                path, resolved_engine = resolved_session
                record_id = f"{resolved_engine}:{session_id}"
                resolved = path.resolve()
                if resolved in seen_paths:
                    continue
                if modified_since is not None and path.stat().st_mtime < modified_since.timestamp():
                    continue
                loaded = record_loader(str(path))
                records = loaded.records
                if records is None:
                    unresolved.append(
                        _UnresolvedRecord(
                            session_id,
                            record.line,
                            reason=loaded.failure.reason if loaded.failure else None,
                            failure_line=loaded.failure.line if loaded.failure else None,
                            source_record=source.record_id,
                            source_line=record.line,
                        )
                    )
                    continue
                seen_paths.add(resolved)
                collected.append(
                    _CollectedRecord(
                        record_id,
                        path,
                        records,
                        resolved_engine,
                        source.record_id,
                        record.line,
                        None,
                        "session",
                        (),
                        loaded.recoveries,
                        loaded.gaps,
                    )
                )
    return collected, unresolved


def _codex_thread_id_from_records(records: list[_Record]) -> str | None:
    """Codex記録の物理metadataからthread IDを返す。"""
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
    """Codex記録が属するthread IDを物理metadataから返す。"""
    if item.runtime != "codex":
        return None
    return _codex_thread_id_from_records(item.records)
