from __future__ import annotations

import datetime
import json
import re
from pathlib import Path
from typing import Any

from agent_toolkit._common import message_format
from session_conversation_arrivals import ARRIVAL_KIND, runtime_arrival, task_notification_events, wait_arrival_events
from session_conversation_arrivals import completion_arrival as _completion_arrival
from session_evidence_extract import (
    _TEXT_LIMIT,
    _claude_entry_events,
    _codex_entry_events,
    _CodexPendingQuestions,
    _CollectedRecord,
    _detect_runtime,
    _events_with_record,
    _extract_records,
    _finalize,
    _generated_user_event,
    _is_subagent_record,
    _load_records,
    _parse_timestamp,
    _PendingQuestion,
    _Record,
    _record_timestamp,
)
from session_evidence_records import _codex_record_thread_id, _collect_records
from session_evidence_tool_calls import (
    _conversation_tool_calls,
)
from session_evidence_tool_calls_records import _conversation_body


def _saved_user_events_at(path: Path, position: str) -> list[dict[str, Any]]:
    record, separator, raw_line = position.rpartition(":")
    if not separator or not record or not raw_line.isascii() or not raw_line.isdecimal() or int(raw_line) < 1:
        raise ValueError(f"記録位置が不正: {position}（record全体と正の整数lineをコロンで区切る）")
    if not path.is_absolute():
        raise ValueError(f"保存済み出力には絶対パスを指定する: {path}")
    line = int(raw_line)
    events: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as stream:
        for physical_line, text in enumerate(stream, start=1):
            if not text.strip():
                continue
            try:
                event = json.loads(text)
            except json.JSONDecodeError as error:
                raise ValueError(f"JSONLが不正: {path}の物理行{physical_line}: {error.msg}") from error
            if not isinstance(event, dict):
                raise ValueError(f"JSONLのイベントがオブジェクトでない: {path}の物理行{physical_line}")
            if event.get("record") == record and event.get("line") == line:
                events.append(event)
    if not events:
        raise ValueError(f"保存済み出力に一致する記録位置がない: {path}の{position}")
    return events


def _user_events_since(
    collected: list[_CollectedRecord], since: datetime.datetime | None, *, source_positions: bool = False
) -> list[dict[str, Any]]:
    token = _TEXT_LIMIT.set(None)
    try:
        return _collect_user_events_since(collected, since, source_positions=source_positions)
    finally:
        _TEXT_LIMIT.reset(token)


_CLAUDE_INTERRUPT_MARKERS = frozenset({"[Request interrupted by user]", "[Request interrupted by user for tool use]"})
"""Claude Codeが中断時にユーザーロールへ書く定型文。本文全体がこの定型文の記録だけが該当する。

人間が書いた本文ではないため逐語引用の出所から除く。会話の流れと介入候補では、ツール実行の中断として
振り返りの判定対象に残すため、共通の生成本文判定には加えず`--user-events`の抽出だけで除く。
"""


def _collect_user_events_since(
    collected: list[_CollectedRecord], since: datetime.datetime | None, *, source_positions: bool = False
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for item in collected:
        if item.role != "main":
            continue
        runtime = _detect_runtime([record.entry for record in item.records])
        if runtime is None:
            break
        selected_events: list[dict[str, Any]] = []
        pending_claude_questions: dict[str, _PendingQuestion] = {}
        pending_questions: _CodexPendingQuestions = {}
        subagent_record = _is_subagent_record([record.entry for record in item.records])
        for record in item.records:
            record_events = (
                _codex_entry_events(record.entry, record.line, pending_questions)
                if runtime == "codex"
                else _claude_entry_events(record.entry, record.line, pending_claude_questions, subagent_record)
            )
            for event in record_events:
                event.setdefault("line", record.line)
                if source_positions:
                    event["line"] = record.line
                    event["timestamp"] = record.entry.get("timestamp")
            timestamp = _record_timestamp(record) if since is not None else None
            if since is None or (timestamp is not None and timestamp > since):
                selected_events.extend(record_events)
        user_events = [
            event
            for event in _finalize(selected_events)
            if event["kind"] == "user"
            and not _generated_user_event(event)
            and not (runtime == "claude" and event["text"] in _CLAUDE_INTERRUPT_MARKERS)
        ]
        events.extend(_events_with_record(user_events, item.record_id))
        break
    events.append({"kind": "summary", "count": len(events)})
    return events


def _query_user_events(
    item: _CollectedRecord,
    since: datetime.datetime | None,
    boundary: datetime.datetime | None,
    pattern: re.Pattern[str] | None,
    *,
    preceding_assistant: bool = False,
) -> list[dict[str, Any]]:
    users = _user_events_since([item._replace(role="main")], None, source_positions=True)
    assistants = (
        [event for event in _record_conversation_events(item) if event.get("role") == "assistant"]
        if preceding_assistant
        else []
    )
    events: list[dict[str, Any]] = []
    session_id = _codex_record_thread_id(item) or (
        item.record_id.split(":", 1)[1] if item.runtime == "opencode" else item.path.stem
    )
    for event in users:
        if event["kind"] != "user" or (pattern is not None and pattern.search(event["text"]) is None):
            continue
        try:
            timestamp = _parse_timestamp(event["timestamp"]) if isinstance(event.get("timestamp"), str) else None
        except ValueError:
            timestamp = None
        if (since is not None or boundary is not None) and timestamp is None:
            events.append(
                {
                    "kind": "user-event-undated",
                    "record": item.record_id,
                    "line": event["line"],
                    "session_id": session_id,
                    "next_action": "`--detail <record>:<line>`で元記録を読み、期間を確定できない入力として扱う",
                }
            )
            continue
        if timestamp is not None and (
            since is not None and timestamp <= since or boundary is not None and timestamp > boundary
        ):
            continue
        result = {**event, "session_id": session_id}
        if preceding_assistant:
            result["preceding_assistant"] = next(
                (assistant for assistant in reversed(assistants) if assistant["line"] < event["line"]), None
            )
        events.append(result)
    return events


def _conversation_events(
    collected: list[_CollectedRecord], *, compact: bool = False, include_reply_evidence: bool = False
) -> list[dict[str, Any]]:
    return [
        event
        for item in collected
        for event in _record_conversation_events(item, compact=compact, include_reply_evidence=include_reply_evidence)
    ]


def last_compaction_line(records: list[_Record]) -> int:
    return max(
        (
            record.line
            for record in records
            if record.entry.get("type") == "compacted"
            or (record.entry.get("type") == "system" and record.entry.get("subtype") == "compact_boundary")
        ),
        default=0,
    )


def extract_session_context(path: Path) -> dict[str, Any]:
    records = _load_records(str(path))
    if records is None:
        raise ValueError(f"セッション記録を読み込めない: {path}。実在する絶対パスのUTF-8 JSONLを指定する")
    collected, _ = _collect_records(str(path), records, main_only=True)
    item = collected[0]
    boundary = last_compaction_line(records)
    return {
        "record": item.record_id,
        "last_compaction_line": boundary,
        "user_events": _query_user_events(item, None, None, None),
        "conversation_events": [event for event in _record_conversation_events(item) if event["line"] > boundary],
    }


def _record_conversation_events(
    main_record: _CollectedRecord, *, compact: bool = False, include_reply_evidence: bool = False
) -> list[dict[str, Any]]:
    token = _TEXT_LIMIT.set(None)
    try:
        events = _extract_records(main_record.records)
    finally:
        _TEXT_LIMIT.reset(token)
    # 同じ記録行の中では発話を先に、ツール呼び出しを内容の順に、失敗の標識を最後に並べる。
    ordered: list[tuple[int, int, dict[str, Any]]] = []
    startup = True
    for event in events:
        kind = event.get("kind")
        text = event.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        raw_line = event.get("line")
        line = raw_line if isinstance(raw_line, int) else 0
        if kind == "failed-tool":
            ordered.append(
                (
                    line,
                    2,
                    {
                        "kind": "tool-failure",
                        "record": main_record.record_id,
                        "line": event.get("line"),
                        "timestamp": event.get("timestamp"),
                        "call_id": event.get("tool"),
                        **_conversation_body(text, compact),
                    },
                )
            )
            continue
        # Codexの完了イベントは自分の最終回答であり、届いた結果ではない。  pyfltr: allow-comment
        # `<task-notification>`の本文は状態によらず`task_notification_events`が到着にする。  pyfltr: allow-comment
        if kind == "agent-completion" and main_record.runtime == "claude":
            if text.lstrip().startswith("<task-notification>"):
                continue
            arrival = _completion_arrival(text)
            ordered.append(
                (
                    line,
                    0,
                    {
                        "kind": ARRIVAL_KIND,
                        "record": main_record.record_id,
                        "line": event.get("line"),
                        "timestamp": event.get("timestamp"),
                        **arrival,
                    },
                )
            )
            continue
        if kind == "user":
            if _generated_user_event(event):
                # 起動時の依頼の後に届いた委譲元の追送も、同じ種類の行に印を付けて要約へ全文で届ける。  # pyfltr: allow-comment
                task = _delegation_request(text)
                if task:
                    ordered.append(
                        (
                            line,
                            0,
                            {
                                "kind": "delegation-request",
                                "record": main_record.record_id,
                                "line": event.get("line"),
                                "timestamp": event.get("timestamp"),
                                "text": task,
                                **({} if startup else {"follow_up": True}),
                            },
                        )
                    )
                    startup = False
                elif arrival := runtime_arrival(text):
                    ordered.append(
                        (
                            line,
                            0,
                            {
                                "kind": ARRIVAL_KIND,
                                "record": main_record.record_id,
                                "line": event.get("line"),
                                "timestamp": event.get("timestamp"),
                                **arrival,
                            },
                        )
                    )
                continue
            role = "user"
        elif kind in {"assistant", "final-result"}:
            role = "assistant"
        else:
            continue
        startup = False
        reply_evidence = {}
        if include_reply_evidence and role == "assistant":
            if "phase" in event:
                reply_evidence["phase"] = event["phase"]
            if main_record.runtime == "claude" and "delivery" not in event:
                reply_evidence["handback"] = True
        ordered.append(
            (
                line,
                0,
                {
                    "kind": "utterance",
                    "role": role,
                    "record": main_record.record_id,
                    "line": event.get("line"),
                    "timestamp": event.get("timestamp"),
                    "text": text,
                    **{field: event[field] for field in ("delivery", "text_length") if field in event},
                    **reply_evidence,
                },
            )
        )
    ordered.extend(
        (call["line"], 1 if call["kind"] == "tool-call" else 2, {**call, "record": main_record.record_id})
        for call in _conversation_tool_calls(main_record.records, compact=compact, include_result_status=include_reply_evidence)
    )
    ordered.extend(
        (arrival["line"], 3, {**arrival, "record": main_record.record_id})
        for arrival in (*wait_arrival_events(main_record.records), *task_notification_events(main_record.records))
    )
    ordered.sort(key=lambda item: (item[0], item[1]))
    return [item for _, _, item in ordered]


def _delegation_request(text: str) -> str | None:
    """最外周の配送境界を外し、入れ子の機械生成要素を除いた依頼を返す。

    配送本文はXMLエスケープされない自由記述なので、本文全体をXMLとして解釈しない。
    message_formatの生成契約に従い、先頭の開始タグと最後の終了タグを配送境界とする。
    """
    body = message_format.delegation_delivery_body(text)
    if body is None:
        return None
    parts: list[str] = []
    depth = 0
    start = 0
    for tag in re.finditer(rf"</?(?:{message_format.AUTO_ELEMENT_NAME_PATTERN})\b[^>]*>", body):
        if depth == 0:
            parts.append(body[start : tag.start()])
        depth += -1 if tag[0].startswith("</") else 0 if tag[0].endswith("/>") else 1
        start = tag.end()
    if depth == 0:
        parts.append(body[start:])
    return "".join(parts).strip() or None
