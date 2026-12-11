from __future__ import annotations

import json
from typing import Any

from agent_toolkit._common.persisted_output_reference import PERSISTED_OUTPUT_PREFIX
from agent_toolkit._common.session_record_data import _Record
from session_evidence_calls import _record_tool_calls, _recorded_input, _recorded_result, _ToolCall
from session_evidence_detail import _tool_result_body

__all__ = ["_record_tool_calls", "_recorded_input", "_recorded_result", "_ToolCall"]


def _conversation_tool_calls(
    records: list[_Record], *, compact: bool = False, include_result_status: bool = False
) -> list[dict[str, Any]]:
    entries = {record.line: record.entry for record in records}
    events: list[dict[str, Any]] = []
    for record in records:
        entry = record.entry
        step = entry.get("step_update")
        if entry.get("event") != "step_update" or not isinstance(step, dict):
            continue
        info = step.get("tool_info")
        if step.get("step_type") != "tool" or step.get("state") == "ACTIVE" or not isinstance(info, dict):
            continue
        common = {
            "record": "main",
            "line": record.line,
            "timestamp": entry.get("timestamp"),
            "call_id": None,
            "tool": str(step.get("tool_name", "")),
        }
        events.extend(
            [
                {
                    **common,
                    "kind": "tool-call",
                    **_conversation_body(json.dumps(info.get("parameters"), ensure_ascii=False), False),
                },
                {**common, "kind": "tool-result", **_conversation_body(json.dumps(info, ensure_ascii=False), compact)},
            ]
        )
    for call in _record_tool_calls(records):
        inputs = _recorded_input(entries[call.line], call.call_id)
        payload = entries[call.line].get("payload")
        raw_input = payload.get("input") if isinstance(payload, dict) else None
        events.append(
            {
                "kind": "tool-call",
                "record": "main",
                "line": call.line,
                "timestamp": call.timestamp,
                "tool": call.tool,
                "call_id": call.call_id,
                **_conversation_body(
                    json.dumps(inputs, ensure_ascii=False)
                    if inputs
                    else raw_input
                    if isinstance(raw_input, str)
                    else call.text,
                    False,
                ),
                "result_line": call.result_line,
            }
        )
        if call.result_line is not None:
            result_entry = entries[call.result_line]
            result = _recorded_result(result_entry, call.call_id) if compact else _restored_result(result_entry, call.call_id)
            if result is not None:
                events.append(
                    {
                        "kind": "tool-result",
                        "record": "main",
                        "line": call.result_line,
                        "timestamp": result_entry.get("timestamp"),
                        "call_id": call.call_id,
                        "tool": call.tool,
                        **_conversation_body(result, compact),
                        **(_claude_result_status(result_entry, call.call_id) if include_result_status else {}),
                        "input_line": call.line,
                    }
                )
    return events


def _claude_result_status(entry: dict[str, Any], call_id: str | None) -> dict[str, str]:
    message = entry.get("message")
    blocks = message.get("content") if isinstance(message, dict) else None
    for block in blocks if isinstance(blocks, list) else []:
        if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") == call_id:
            return {"result_status": "failed" if block.get("is_error") is True else "succeeded"}
    return {}


def _conversation_body(text: str, compact: bool) -> dict[str, Any]:
    """概要は保存前から抜粋と原文量だけを持ち、全呼び出しの巨大本文を同時に複製しない。"""
    if not compact:
        return {"text": text}
    return {
        "text": text if len(text) <= 1200 else text[:600] + "…" + text[-600:],
        "text_utf8_bytes": len(text.encode("utf-8")),
        "text_truncated": len(text) > 1200,
    }


def _restored_result(entry: dict[str, Any], call_id: str | None) -> str | None:
    """中身を表示する照会用に、Claudeの退避された結果を復元する。"""
    message = entry.get("message", {})
    if isinstance(message, dict) and isinstance(message.get("content"), list):
        for block in message["content"]:
            if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") == call_id:
                return _tool_result_body(block, entry)
    return _recorded_result(entry, call_id)


def _persisted_result_metrics(entry: dict[str, Any], call_id: str | None) -> dict[str, Any]:
    received = _recorded_result(entry, call_id)
    if received is None or not received.lstrip().startswith(PERSISTED_OUTPUT_PREFIX):
        return {}
    original = _restored_result(entry, call_id)
    original = original if original != received else None
    return {
        "persisted": True,
        "original_characters": len(original) if original is not None else None,
        "original_utf8_bytes": len(original.encode("utf-8")) if original is not None else None,
    }
