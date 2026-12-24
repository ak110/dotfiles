from __future__ import annotations

import datetime
import json
import statistics
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from session_evidence_extract import _CollectedRecord, _Record, _Runtime


_TIMEOUT_MARKERS = ("timed out", "timeout", "タイムアウト", "時間上限")


def _timeout_result_count(records: list[_Record]) -> int:
    count = 0
    for record in records:
        entry = record.entry
        texts: list[str] = []
        message = entry.get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), list):
            texts.extend(
                str(block.get("content", ""))
                for block in message["content"]
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error")
            )
        payload = entry.get("payload")
        if isinstance(payload, dict) and payload.get("type") in {"function_call_output", "custom_tool_call_output"}:
            output = payload.get("output")
            text = str(output)[:2000]
            if "exit code" in text.lower() or "error" in text.lower():
                texts.append(text)
        count += sum(1 for text in texts if any(marker in text.lower() for marker in _TIMEOUT_MARKERS))
    return count


def _max_concurrency(intervals: list[tuple[datetime.datetime, datetime.datetime]]) -> int:
    points = sorted([(start, 1) for start, _ in intervals] + [(end, -1) for _, end in intervals])
    current = peak = 0
    for _, delta in points:
        current += delta
        peak = max(peak, current)
    return peak


def _merge(intervals: list[tuple[datetime.datetime, datetime.datetime]]) -> list[tuple[datetime.datetime, datetime.datetime]]:
    merged: list[tuple[datetime.datetime, datetime.datetime]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _report_lengths(records: list[_Record]) -> list[int]:
    lengths: list[int] = []
    for record in records:
        message = record.entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and str(block.get("name", "")).endswith("send_to_user")
            ):
                lengths.append(len(json.dumps(block.get("input", ""), ensure_ascii=False)))
        payload = record.entry.get("payload")
        if (
            isinstance(payload, dict)
            and payload.get("type") in {"function_call", "custom_tool_call"}
            and str(payload.get("name", "")).endswith("send_to_user")
        ):
            lengths.append(len(str(payload.get("arguments", payload.get("input", "")))))
    return lengths


def _is_request(entry: dict[str, Any]) -> bool:
    message = entry.get("message")
    if entry.get("type") == "user" or (isinstance(message, dict) and message.get("role") == "user"):
        return True
    payload = entry.get("payload")
    if not isinstance(payload, dict):
        return False
    kind = payload.get("type")
    return kind in {"function_call_output", "custom_tool_call_output", "user_message"} or (
        kind == "message" and payload.get("role") == "user"
    )


def unit_cost_event(
    collected: list[_CollectedRecord],
    *,
    call_entries: Callable[[list[_Record], _Runtime], list[dict[str, Any]]],
    response_usages: Callable[[list[_Record], _Runtime], list[dict[str, int]]],
    record_timestamp: Callable[[_Record], datetime.datetime | None],
) -> dict[str, Any]:
    call_seconds: list[float] = []
    usages: list[dict[str, int]] = []
    response_seconds: list[float] = []
    unmeasured_responses = 0
    timeouts = 0
    reports: list[int] = []
    active: list[tuple[datetime.datetime, datetime.datetime]] = []
    for item in collected:
        if item.runtime is None:
            continue
        stamps = {record.line: stamp for record in item.records if (stamp := record_timestamp(record)) is not None}
        requests = sorted(record.line for record in item.records if record.line in stamps and _is_request(record.entry))
        work: list[tuple[datetime.datetime, datetime.datetime]] = []
        for call in call_entries(item.records, item.runtime):
            call_seconds.append(call["seconds"])
            start = stamps.get(call["line"])
            if start is not None:
                work.append((start, start + datetime.timedelta(seconds=call["seconds"])))
        record_usages = response_usages(item.records, item.runtime)
        usages.extend(record_usages)
        for usage in record_usages:
            line = usage.get("line", -1)
            end = stamps.get(line)
            earlier = [value for value in requests if value < line]
            if end is None or not earlier:
                unmeasured_responses += 1
                continue
            start = stamps[earlier[-1]]
            response_seconds.append(max((end - start).total_seconds(), 0.0))
            work.append((start, end))
        active.extend(_merge(work))
        timeouts += _timeout_result_count(item.records)
        reports.extend(_report_lengths(item.records))
    event: dict[str, Any] = {
        "kind": "stats-unit-costs",
        "tool_calls": len(call_seconds),
        "responses": len(usages),
        "responses_unmeasured": unmeasured_responses,
        "reports": len(reports),
        "max_concurrent_records": _max_concurrency(active),
        "timeout_failures": timeouts,
        "unmeasured": ["wi_minutes: 計画ファイルの進捗ログから求める"],
    }
    if call_seconds:
        event["tool_call_median_seconds"] = round(statistics.median(call_seconds), 2)
    if response_seconds:
        event["response_mean_seconds"] = round(sum(response_seconds) / len(response_seconds), 2)
    if usages:
        event["response_input_tokens_median"] = int(statistics.median(usage["input"] for usage in usages))
        event["response_output_tokens_mean"] = round(sum(usage["output"] for usage in usages) / len(usages), 1)
        event["response_reasoning_tokens_mean"] = round(sum(usage["reasoning"] for usage in usages) / len(usages), 1)
    if reports:
        event["report_mean_chars"] = round(sum(reports) / len(reports), 1)
    return event
