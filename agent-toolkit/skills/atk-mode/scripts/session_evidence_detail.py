from __future__ import annotations

import datetime
import json
import re
from pathlib import Path
from typing import Any

from agent_toolkit._common import transcript as _transcript
from agent_toolkit._common.persisted_output_reference import PERSISTED_OUTPUT_PREFIX
from agent_toolkit._common.record_operations import codex_call, codex_result, completed_item
from agent_toolkit._common.record_rows import CODEX_EVENT, CODEX_ITEM, is_codex_item
from session_evidence_extract import (
    _BODY_KEYS,
    _LINE_NUMBER_PREFIX,
    _METADATA_KEYS,
    _RECORD_LOCATOR_NEXT_ACTION,
    _clip,
    _codex_text_blocks,
    _CollectedRecord,
    _DetailBudget,
    _error_event,
    _events_with_record,
    _Record,
    _record_timestamp,
    _scannable_records,
    _text_blocks,
    _unresolved_events,
    _UnresolvedRecord,
)

_MAX_DETAIL_LENGTH = 8000
_RANGE_TEXT_LENGTH = 1000
_LINE_RANGE = re.compile(r"(?:(?P<record>.+):)?(?P<start>[0-9]+)-(?P<end>[0-9]+)")


def _grep_events(
    records: list[_Record], pattern: re.Pattern[str], since: datetime.datetime | None, boundary: datetime.datetime | None
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    matched = 0
    for record in _scannable_records(records):
        if since is not None:
            timestamp = _record_timestamp(record)
            if timestamp is None or timestamp <= since or (boundary is not None and timestamp > boundary):
                continue
        matched_lines = _matched_lines(record.raw_entry, pattern)
        events.extend(
            {"kind": "match", "line": record.line, "timestamp": _entry_timestamp(record.entry), "text": _clip(line_text)}
            for line_text in matched_lines
        )
        matched += 1 if matched_lines else 0
    events.append({"kind": "summary", "count": matched})
    return events


def _entry_detail_events(
    line: int,
    entry: dict[str, Any],
    *,
    limit: int = _MAX_DETAIL_LENGTH,
    full_message_text: bool = False,
    codex: bool = False,
) -> list[dict[str, Any]]:
    """クリップの上限はエントリ全体で共有し、ブロックの出現順に予算を配分する。
    予算超過で省略が生じたエントリは、そのエントリの全イベントへ`omitted`を付ける。
    予算が尽きた後の本文は空文字列となるため、この標識がなければ空の出力が元から空だったのか省略の結果なのか
    を判別できない。
    `full_message_text`では、ユーザーとアシスタントの発話本文（送信本文を含む）を予算の外で切り詰めずに先頭へ返す。
    会話の流れは長い発話の先頭と末尾だけを載せて記録位置を添えるため、その位置の照会で全文へ到達できる必要がある。
    pyfltr: allow-comment(判断の理由)
    """
    budget = _DetailBudget(limit)
    timestamp = _entry_timestamp(entry)
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    events: list[dict[str, Any]] = []
    if full_message_text:
        events.extend(
            {"kind": "detail", "line": line, "timestamp": timestamp, "role": role, "text": text}
            for role, text in _message_texts(entry)
        )
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                if full_message_text and entry.get("type") == "assistant" and _transcript.visible_text_blocks([block]):
                    continue
                events.append(
                    {
                        "kind": "detail",
                        "line": line,
                        "timestamp": timestamp,
                        "name": str(block.get("name", "")),
                        "input": _clip_structure(block.get("input"), budget),
                    }
                )
            elif block.get("type") == "tool_result":
                events.append(
                    {
                        "kind": "detail",
                        "line": line,
                        "timestamp": timestamp,
                        "tool": str(block.get("tool_use_id", "")),
                        **({"is_error": block["is_error"]} if isinstance(block.get("is_error"), bool) else {}),
                        "text": budget.clip(_tool_result_body(block, entry)),
                    }
                )
    if not events:
        events = _codex_detail_events(line, entry, budget)
    if not events:
        payload = entry.get("payload")
        outer_type = entry.get("type")
        if codex or isinstance(outer_type, str) and outer_type in {"session_meta", CODEX_ITEM, CODEX_EVENT, "turn_context"}:
            event_type = payload.get("type") if isinstance(payload, dict) else None
            if not isinstance(event_type, str):
                event_type = outer_type if isinstance(outer_type, str) else "unknown"
            events = [{"kind": "detail", "line": line, "timestamp": timestamp, "event_type": budget.clip(event_type)}]
        else:
            events = [
                {
                    "kind": "detail",
                    "line": line,
                    "timestamp": timestamp,
                    "text": budget.clip(json.dumps(entry, ensure_ascii=False, indent=2)),
                }
            ]
    source = entry.get("opencode_source")
    if isinstance(source, dict):
        for event in events:
            event["opencode_source"] = {key: value for key, value in source.items() if key != "data"}
    if budget.omitted:
        for event in events:
            event["omitted"] = True
    return events


def _codex_detail_events(line: int, entry: dict[str, Any], budget: _DetailBudget) -> list[dict[str, Any]]:
    payload = entry.get("payload")
    if not isinstance(payload, dict):
        return []
    kind = payload.get("type")
    if not isinstance(kind, str):
        return []
    common = {"kind": "detail", "line": line, "timestamp": _entry_timestamp(entry)}
    if is_codex_item(entry):
        if kind == "message":
            if payload.get("role") == "developer":
                return [
                    {**common, "role": "developer", "text": budget.clip(text)}
                    for text in _codex_text_blocks(payload.get("content"))
                    if text.strip()
                ]
            return [{**common, "role": role, "text": budget.clip(text)} for role, text in _message_texts(entry)]
        if (call := codex_call(payload)) is not None:
            return [
                {
                    **common,
                    "name": call.name,
                    "call_id": call.call_id,
                    "input": _clip_structure(call.decoded_input, budget),
                }
            ]
        if (result := codex_result(payload)) is not None:
            text = result.output if isinstance(result.output, str) else json.dumps(result.output, ensure_ascii=False)
            return [{**common, "tool": result.call_id, "call_id": result.call_id, "text": budget.clip(text)}]
    item = completed_item(payload)
    if item is None:
        return []
    if item.get("type") == "CommandExecution":
        output = next(
            (item[key] for key in ("aggregated_output", "output", "stdout") if isinstance(item.get(key), str) and item[key]),
            "",
        )
        return [
            {
                **common,
                "name": "CommandExecution",
                "call_id": item.get("id"),
                "command": _clip_structure(item.get("command"), budget),
                "status": item.get("status"),
                "exit_code": item.get("exit_code"),
                "text": budget.clip(output),
                **({"stderr": budget.clip(item["stderr"])} if isinstance(item.get("stderr"), str) else {}),
                **({"error": _clip_structure(item["error"], budget)} if "error" in item else {}),
            }
        ]
    if item.get("type") == "McpToolCall":
        result = item.get("result")
        texts = _text_blocks(result.get("content")) if isinstance(result, dict) else []
        text = "\n".join(texts) if texts else result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        return [
            {
                **common,
                "name": f"mcp__{item.get('server')}__{item.get('tool')}",
                "call_id": item.get("id"),
                "input": _clip_structure(item.get("arguments"), budget),
                "status": item.get("status"),
                "text": budget.clip(text),
                **({"error": _clip_structure(item["error"], budget)} if "error" in item else {}),
            }
        ]
    return []


def _message_texts(entry: dict[str, Any]) -> list[tuple[str, str]]:
    if entry.get("type") == "attachment" and (queued := _transcript.queued_message(entry.get("attachment"))) is not None:
        return [("user", queued[0])] if queued[0].strip() else []
    message = entry.get("message")
    if (
        isinstance(message, dict)
        and entry.get("type") in {"user", "assistant"}
        and message.get("role") in {"user", "assistant"}
    ):
        content = message.get("content")
        texts = (
            _transcript.visible_text_blocks(content)
            if entry.get("type") == "assistant" and message.get("role") == "assistant" and isinstance(content, list)
            else _text_blocks(content)
        )
        return [(str(message["role"]), text) for text in texts if text.strip()]
    payload = entry.get("payload")
    if (
        is_codex_item(entry)
        and isinstance(payload, dict)
        and payload.get("type") == "message"
        and payload.get("role") in {"user", "assistant"}
    ):
        return [(str(payload["role"]), text) for text in _codex_text_blocks(payload.get("content")) if text.strip()]
    return []


def _entry_timestamp(entry: dict[str, Any]) -> str | None:
    timestamp = entry.get("timestamp")
    return timestamp if isinstance(timestamp, str) else None


def _persisted_result(result: Any) -> Any:
    if not isinstance(result, dict):
        return result
    path = result.get("persistedOutputPath")
    if not isinstance(path, str) or not path.strip():
        return result
    try:
        content = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result
    return {**result, "stdout": content}


def _tool_result_body(block: dict[str, Any], entry: dict[str, Any]) -> str:
    """大きなツール出力は退避先ファイルへ移され、message側のcontentには退避通知だけが残る。
    pyfltr: allow-comment(外部制約)
    """
    body = "\n".join(_text_blocks(block.get("content")))
    if body.strip() and not body.lstrip().startswith(PERSISTED_OUTPUT_PREFIX):
        return body
    result = _persisted_result(entry.get("toolUseResult"))
    if isinstance(result, str):
        return result or body
    if not isinstance(result, dict):
        return body
    streams = [value for key in ("stdout", "stderr") if isinstance(value := result.get(key), str) and value.strip()]
    return "\n".join(streams) or body


def _clip_structure(value: Any, budget: _DetailBudget) -> Any:
    if isinstance(value, str):
        return budget.clip(value)
    if isinstance(value, dict):
        return {key: _clip_structure(item, budget) for key, item in value.items()}
    if isinstance(value, list):
        return [_clip_structure(item, budget) for item in value]
    return value


def _clip_event_body(event: dict[str, Any], budget: _DetailBudget) -> dict[str, Any]:
    local_budget = _DetailBudget(budget.remaining)
    body_fields = {"text", "input", "command", "stderr", "error"}
    result = {key: _clip_structure(value, local_budget) if key in body_fields else value for key, value in event.items()}
    budget.remaining = local_budget.remaining
    if local_budget.omitted:
        result["omitted"] = True
        budget.omitted = True
    return result


def _entry_texts(entry: dict[str, Any]) -> list[str]:
    """既知フィールドを列挙する方式は、通知の格納先が増えるたびに新しい格納先が検索対象にならないため採らない。
    エントリ・`message`・`payload`・`item`・各ブロックのようなプロトコル構造は、深さを問わず区分値と識別子を保持する
    ため除外の対象とする。
    `input`・`output`・`arguments`・`prompt`のような自由形式の本文フィールドでは、`mode`・`status`のような汎用語のキ
    ーがユーザーの入力そのものを保持するため、その内部のキーを除外しない。 pyfltr: allow-comment(判断の理由)
    """
    texts: list[str] = []
    _collect_texts(entry, texts)

    result = entry.get("toolUseResult")
    persisted = _persisted_result(result)
    if persisted is not result:
        _collect_texts(persisted.get("stdout"), texts)
    return texts


def _collect_texts(value: Any, texts: list[str], *, in_body: bool = False) -> None:
    if isinstance(value, str):
        if value.strip():
            texts.append(value)
    elif isinstance(value, dict):
        for key, item in value.items():
            if not in_body and key in _METADATA_KEYS:
                continue
            _collect_texts(item, texts, in_body=in_body or key in _BODY_KEYS)
    elif isinstance(value, list):
        for item in value:
            _collect_texts(item, texts, in_body=in_body)


def _matched_lines(entry: dict[str, Any], pattern: re.Pattern[str]) -> list[str]:
    texts = _entry_texts(entry)
    unnumbered_lines_by_text: list[set[str]] | None = None
    seen: set[str] = set()
    matched: list[str] = []
    for index, text in enumerate(texts):
        for line_text in text.splitlines():
            if not pattern.search(line_text):
                continue
            key = line_text.strip()
            numbered = _LINE_NUMBER_PREFIX.match(line_text)
            if numbered and unnumbered_lines_by_text is None:
                unnumbered_lines_by_text = [
                    {line.strip() for line in other.splitlines() if _LINE_NUMBER_PREFIX.match(line) is None} for other in texts
                ]
            if numbered and any(
                other_index != index and numbered.group(1).strip() in other_lines
                for other_index, other_lines in enumerate(unnumbered_lines_by_text or [])
            ):
                key = numbered.group(1).strip()
            if key in seen:
                continue
            seen.add(key)
            matched.append(line_text)
    return matched


def _tool_hint(entry: dict[str, Any]) -> str | None:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                command = (block.get("input") or {}).get("command")
                if isinstance(command, str) and command.strip():
                    return _clip(command.splitlines()[0])
                if isinstance(block.get("id"), str):
                    return block["id"]
            if block.get("type") == "tool_result" and isinstance(block.get("tool_use_id"), str):
                return block["tool_use_id"]

    payload = entry.get("payload")
    item = payload.get("item") if isinstance(payload, dict) else None
    command = item.get("command") if isinstance(item, dict) else None
    if isinstance(command, list) and command:
        text = " ".join(part for part in command if isinstance(part, str)).strip()
        return _clip(text.splitlines()[0]) if text else None
    return None


def _grep_collection_events(
    collected: list[_CollectedRecord],
    unresolved: list[_UnresolvedRecord],
    pattern: re.Pattern[str],
    since: datetime.datetime | None = None,
    boundary: datetime.datetime | None = None,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    total = 0
    for item in collected:
        record_events = _grep_events(item.records, pattern, since, boundary)
        record_count = record_events[-1]["count"]
        total += record_count
        events.extend(_events_with_record(record_events[:-1], item.record_id))
        if record_count:
            events.extend(_events_with_record(record_events[-1:], item.record_id))
    events.append({"kind": "summary", "count": total})
    events.extend(_unresolved_events(unresolved))
    return events


def _fixed_string_collection_events(
    collected: list[_CollectedRecord], unresolved: list[_UnresolvedRecord], phrases: list[str]
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for phrase in phrases:
        locators: list[dict[str, Any]] = []
        pattern = re.compile(re.escape(phrase))
        for item in collected:
            for record in _scannable_records(item.records):
                if not _matched_lines(record.raw_entry, pattern):
                    continue
                locators.append(
                    {
                        "record": item.record_id,
                        "line": record.line,
                        "timestamp": _entry_timestamp(record.entry),
                    }
                )
        events.append({"kind": "fixed-string-summary", "query": phrase, "count": len(locators), "locators": locators})
    events.extend(_unresolved_events(unresolved))
    return events


def _resolve_record_alias(collected: list[_CollectedRecord], record_id: str) -> tuple[_CollectedRecord | None, bool]:
    canonical = [item for item in collected if item.record_id == record_id]
    if canonical:
        return canonical[0], False
    matches = [item for item in collected if record_id in item.aliases or record_id == str(item.path)]
    if len(matches) == 1:
        return matches[0], False
    return None, len(matches) > 1


def _resolve_record_locator(
    collected: list[_CollectedRecord], locator: str
) -> tuple[_CollectedRecord | None, int | None, list[dict[str, Any]] | None]:
    if ":" in locator:
        record_id, raw_line = locator.rsplit(":", 1)
    else:
        record_id, raw_line = "main", locator
    if not record_id or not raw_line.isdecimal():
        return None, None, [_error_event(f"詳細位置が不正: {locator}", next_action=_RECORD_LOCATOR_NEXT_ACTION)]
    selected, ambiguous = _resolve_record_alias(collected, record_id)
    if ambiguous:
        return None, None, [_error_event(f"記録別名が曖昧: {record_id}", next_action=_RECORD_LOCATOR_NEXT_ACTION)]
    if selected is None:
        return None, None, [_error_event(f"記録が不明: {record_id}", next_action=_RECORD_LOCATOR_NEXT_ACTION)]
    line = int(raw_line)
    if not any(record.line == line for record in selected.records):
        return None, None, [_error_event(f"行番号{line}は範囲外", next_action=_RECORD_LOCATOR_NEXT_ACTION)]
    return selected, line, None


def _range_events(selected: _CollectedRecord, start: int, end: int) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for record in selected.records:
        if not start <= record.line <= end:
            continue
        for event in _entry_detail_events(
            record.line,
            record.raw_entry,
            limit=_RANGE_TEXT_LENGTH,
            full_message_text=True,
            codex=selected.runtime == "codex",
        ):
            if not event.keys() & {"role", "name", "tool"}:
                continue
            if "role" in event and len(event["text"]) > _RANGE_TEXT_LENGTH:
                event.update(text=_clip(event["text"], _RANGE_TEXT_LENGTH), omitted=True)
            events.append(event)
    return events


def _detail_collection_events(collected: list[_CollectedRecord], locators: list[str]) -> tuple[list[dict[str, Any]], int]:
    events: list[dict[str, Any]] = []
    for locator in locators:
        span = _LINE_RANGE.fullmatch(locator)
        # `-`を含む記録IDと1行だけの位置は、範囲と読まない。 pyfltr: allow-comment(判断の理由)
        name = (span["record"] or "main") if span is not None else ""
        if span is not None and (found := _resolve_record_alias(collected, name)[0]) is not None:
            start, end = int(span["start"]), int(span["end"])
            if not any(start <= record.line <= end for record in found.records):
                return [_error_event(f"行{start}から{end}に記録がない", next_action=_RECORD_LOCATOR_NEXT_ACTION)], 2
            events.extend(_events_with_record(_range_events(found, start, end), found.record_id))
            continue
        selected, line, error_events = _resolve_record_locator(collected, locator)
        if error_events is not None:
            return error_events, 2
        assert selected is not None and line is not None
        record = next(
            item for group in (selected.fork_context, selected.records) for item in reversed(group) if item.line == line
        )
        record_events = _entry_detail_events(line, record.raw_entry, full_message_text=True, codex=selected.runtime == "codex")
        events.extend(_events_with_record(record_events, selected.record_id))
    return events, 0
