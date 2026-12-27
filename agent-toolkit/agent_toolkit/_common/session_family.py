from __future__ import annotations

import datetime
import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Literal, NamedTuple, cast

from agent_toolkit._common import file_times, json_file, launch_tree
from agent_toolkit._common import session_record_paths as _record_paths
from agent_toolkit._common.agy_records import normalize_entries
from agent_toolkit._common.record_metadata_scan import (
    _SUBMITTED_REPLY,
    _agents_server_call_ids,
    _codex_mcp_start_item,
    _codex_text_blocks,
    _codex_thread_id_from_records,
    _physical_record_id,
    _result_text,
    _start_reply_calls,
    _StartCall,
    _thread_ids_from_record,
)
from agent_toolkit._common.record_operations import (
    codex_result,
    tool_results,
)
from agent_toolkit._common.session_ids import is_agent_id
from agent_toolkit._common.session_record_data import (
    _analysis_entry,
    _detect_runtime,
    _json_object,
    _load_records,
    _load_records_checked,
    _parse_timestamp,
    _Record,
    _record_timestamp,
    _RecordLoad,
    _RecordLoadFailure,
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


def _started_after_boundary(records: list[_Record], boundary: datetime.datetime) -> bool:
    timestamps = [_record_timestamp(record) for record in records]
    known = [timestamp for timestamp in timestamps if timestamp is not None]
    return bool(known) and min(known) > boundary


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


_REFUSED_REPLY = "Error executing tool start"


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


def _codex_mcp_start_rejected(item: dict[str, Any]) -> bool:
    result = item.get("result")
    return isinstance(result, dict) and result.get("isError") is True


def _delegation_output_call_id(record: _Record, agents_server_call_ids: set[str]) -> str | None:
    result = codex_result(record.entry.get("payload"))
    return result.identifier if result is not None and result.identifier in agents_server_call_ids else None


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


def _codex_record_thread_id(item: _CollectedRecord) -> str | None:
    if item.runtime != "codex":
        return None
    return _codex_thread_id_from_records(item.records)
