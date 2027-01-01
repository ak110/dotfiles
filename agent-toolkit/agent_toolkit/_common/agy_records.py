from __future__ import annotations

import json
import re
from collections import deque
from typing import Any

from agent_toolkit._common import message_format, record_rows
from agent_toolkit._common.json_lines import split_lines


def _acp_usage(entry: dict[str, Any]) -> dict[str, Any] | None:
    match entry:
        case {"jsonrpc": "2.0", "result": {"stopReason": str(), "usage": dict() as usage}}:
            return usage if "inputTokens" in usage or "outputTokens" in usage else None
    return None


def is_agy_entry(entry: dict[str, Any]) -> bool:
    return (
        "_agy_original" in entry
        or isinstance(entry.get("step_index"), int)
        and isinstance(entry.get("source"), str)
        or entry.get("event") in {"init", "step_update", "result"}
        or entry.get("method") == "session/update"
        and entry.get("jsonrpc") == "2.0"
        or _acp_usage(entry) is not None
        or entry.get("type") == "agent_toolkit_input"
        and entry.get("engine") == "agy"
    )


def recorded_at(entry: dict[str, Any]) -> Any:
    body = entry.get("step_update")
    inner = body.get("created_at") if isinstance(body, dict) else None
    return entry.get("created_at", entry.get("timestamp", inner))


def response_model(entry: dict[str, Any]) -> str | None:
    entry = entry.get("_agy_original", entry)
    body = entry.get("step_update")
    model = body.get("model", entry.get("model")) if isinstance(body, dict) else entry.get("model")
    return model if isinstance(model, str) else None


def decoded(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _arguments(value: Any) -> dict[str, Any]:
    value = decoded(value)
    return {key: decoded(item) for key, item in value.items()} if isinstance(value, dict) else {}


def user_text(content: Any) -> str:
    if not isinstance(content, str):
        return ""
    match = re.fullmatch(r"<USER_REQUEST>\n(.*)\n</USER_REQUEST>(?:\n.*)?", content, re.DOTALL)
    return match.group(1) if match else content


def question_result(questions: Any, value: Any) -> dict[str, Any] | None:
    if not isinstance(questions, list) or not isinstance(value, str):
        return None
    markers = list(re.finditer(r"(?m)^A(\d+): ?", value))
    if len(markers) != len(questions) or [int(marker[1]) for marker in markers] != list(range(1, len(questions) + 1)):
        return None
    answers = {}
    for index, (question, marker) in enumerate(zip(questions, markers, strict=True)):
        if not isinstance(question, dict) or not isinstance(question.get("question"), str):
            return None
        end = markers[index + 1].start() if index + 1 < len(markers) else len(value)
        answers[question["question"]] = value[marker.end() : end].rstrip("\r\n")
    return {"questions": questions, "answers": answers}


def normalize_entries(entries: list[dict[str, Any]], *, hook_view: bool = False) -> list[dict[str, Any]]:
    pending: deque[tuple[str, str, dict[str, Any]]] = deque()
    stream_tools: set[str] = set()
    result: list[dict[str, Any]] = []
    for entry in entries:
        if not is_agy_entry(entry) or "_agy_original" in entry:
            result.append(entry)
            continue
        if entry.get("method") == "session/update" or entry.get("type") == "agent_toolkit_input":
            result.append(_normalize_acp_entry(entry, len(result)) or entry)
            continue
        original = entry
        body = entry.get("step_update")
        body = body if isinstance(body, dict) else entry
        kind = body.get("type", body.get("step_type"))
        content: list[dict[str, Any]] = []
        normalized: dict[str, Any] = {
            "_agy_original": original,
            "timestamp": recorded_at(entry),
            **_position(entry),
        }
        if record_rows.is_sidechain(entry):
            normalized[record_rows.SIDECHAIN] = True
        role = "assistant"
        identity = str(body.get("step_index", len(result)))
        if kind in ("USER_INPUT", "user_input"):
            role = "user"
            text = user_text(body.get("content", body.get("text")))
            if text:
                content.append({"type": "text", "text": text})
            # フックが作業の途中で渡した委譲元の追送は、出所がフックになる。 pyfltr: allow-comment(外部制約)
            if body.get("source") not in {None, "USER_EXPLICIT"} and not message_format.has_request_marker(text):
                normalized["isMeta"] = True
        elif kind == "GENERIC" and pending:
            role = "user"
            call_id, name, args = pending.popleft()
            text = body.get("content", "")
            content.append(
                {
                    "type": "tool_result",
                    "tool_use_id": call_id,
                    "content": text,
                    "is_error": body.get("status") == "ERROR" or body.get("error") is not None,
                }
            )
            normalized["toolUseResult"] = _result_mapping(text)
            if name == "ask_question" and (answer := question_result(args.get("questions"), text)):
                normalized["toolUseResult"] = answer
        elif kind in {"PLANNER_RESPONSE", "agent_response"}:
            # 結果に操作のIDはなく、並び順だけで対応を決める。結果は次の応答の前に出そろうため、残りは中断した操作である。
            # pyfltr: allow-comment(外部制約)
            pending.clear()
            text = body.get("content", body.get("text", body.get("text_delta")))
            if isinstance(text, str) and text:
                content.append({"type": "text", "text": text})
            thinking = body.get("thinking")
            if isinstance(thinking, str) and thinking:
                content.append({"type": "thinking", "thinking": thinking})
            calls = body.get("tool_calls", [])
            for index, call in enumerate(calls if isinstance(calls, list) else []):
                if not isinstance(call, dict) or not isinstance(call.get("name"), str):
                    continue
                name, args = call["name"], _arguments(call.get("args"))
                call_id = str(call.get("id") or f"agy-{identity}-{index}")
                pending.append((call_id, name, args))
                content.append({"type": "tool_use", "id": call_id, "name": name, "input": args})
        elif kind == "tool":
            info = body.get("tool_info")
            info = info if isinstance(info, dict) else {}
            call_id = str(body.get("tool_call_id") or f"agy-tool-{identity}")
            name = str(body.get("tool_name") or "")
            args = _arguments(info.get("parameters"))
            if call_id not in stream_tools:
                content.append({"type": "tool_use", "id": call_id, "name": name, "input": args})
                stream_tools.add(call_id)
            if body.get("state") != "ACTIVE":
                content.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": call_id,
                        "content": info.get("result", info.get("output", "")),
                        "is_error": body.get("state") == "ERROR" or info.get("error") is not None,
                    }
                )
        elif entry.get("event") == "result":
            response = entry.get("result")
            response = response if isinstance(response, dict) else {}
            text = response.get("response")
            if isinstance(text, str):
                content.append({"type": "text", "text": text})
        message: dict[str, Any] = {"id": f"agy-{identity}", "role": role, "content": content}
        usage = usage_tokens(original)
        if usage is not None:
            message["usage"] = usage
        for key in ("model", "effort"):
            value = body.get(key, entry.get(key))
            if isinstance(value, str):
                if key == "model":
                    message[key] = value
                else:
                    normalized[key] = value
        if kind in {"PLANNER_RESPONSE", "agent_response"} and not body.get("tool_calls"):
            message["stop_reason"] = "end_turn"
        normalized.update(type=role, message=message)
        result.append(normalized)
    return [_hook_entry(entry) for entry in result] if hook_view else result


def _position(entry: dict[str, Any]) -> dict[str, Any]:
    return {"_serve_line": entry["_serve_line"]} if "_serve_line" in entry else {}


def _normalize_acp_entry(entry: dict[str, Any], index: int) -> dict[str, Any] | None:
    role, content = "user", entry.get("prompt")
    kind = "text"
    if entry.get("method") == "session/update":
        params = entry.get("params")
        update = params.get("update") if isinstance(params, dict) else None
        if not isinstance(update, dict):
            return None
        match update.get("sessionUpdate"):
            case "agent_message_chunk":
                role = "assistant"
            case "agent_thought_chunk":
                role, kind = "assistant", "thinking"
            case "tool_call" | "tool_call_update":
                return _acp_tool(entry, index, update)
            case "user_message_chunk":
                return None
            case _:
                return None
        raw = update.get("content")
        content = raw.get("text") if isinstance(raw, dict) and raw.get("type") == "text" else None
    if not isinstance(content, str) or not content:
        return None
    return _acp_message(entry, index, role, [{"type": kind, kind: content}])


def _acp_tool(entry: dict[str, Any], index: int, update: dict[str, Any]) -> dict[str, Any] | None:
    call_id = update.get("toolCallId")
    if not isinstance(call_id, str) or not call_id:
        return None
    blocks: list[dict[str, Any]] = []
    if update["sessionUpdate"] == "tool_call":
        args = update.get("rawInput", update.get("args"))
        name = update.get("name") or update.get("title") or update.get("kind")
        blocks.append({"type": "tool_use", "id": call_id, "name": name, "input": args})
    if update.get("status") in ("completed", "failed"):
        output = update.get("rawOutput")
        if output is None:
            output = [item["content"] for item in update.get("content") or [] if isinstance(item, dict) and "content" in item]
        elif not isinstance(output, str):
            output = json.dumps(output, ensure_ascii=False)
        blocks.append(
            {
                "type": "tool_result",
                "tool_use_id": call_id,
                "content": output,
                "is_error": update["status"] == "failed",
            }
        )
    if not blocks:
        return None
    role = "assistant" if blocks[0]["type"] == "tool_use" else "user"
    return _acp_message(entry, index, role, blocks)


def _acp_message(entry: dict[str, Any], index: int, role: str, blocks: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "_agy_original": entry,
        "timestamp": entry.get("timestamp"),
        **_position(entry),
        "type": role,
        "message": {"id": f"agy-{index}", "role": role, "content": blocks},
    }


def normalize_tool_call(name: str, args: Any) -> tuple[str, dict[str, Any]]:
    return _canonical_tool_call(name, _arguments(args))


def _canonical_tool_call(name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    names = {
        "run_command": "Bash",
        "read_file": "Read",
        "view_file": "Read",
        "edit_file": "Edit",
        "write_file": "Write",
        "ask_question": "AskUserQuestion",
        "invoke_subagent": "Agent",
        "manage_task": "TaskUpdate",
        "manage_subagents": "TaskList",
    }
    keys = {
        "CommandLine": "command",
        "Path": "file_path",
        "Content": "content",
        "Target": "old_string",
        "Replacement": "new_string",
        "Prompt": "prompt",
        "Role": "description",
        "Model": "model",
        "TypeName": "subagent_type",
        "StartLine": "offset",
    }
    canonical = {keys.get(key, key): value for key, value in args.items()}
    if name == "edit_file" and isinstance(edits := canonical.pop("Edits", None), list):
        canonical["edits"] = [
            {keys.get(key, key): value for key, value in edit.items()} for edit in edits if isinstance(edit, dict)
        ]
        return "MultiEdit", canonical
    if name == "ask_question" and isinstance(canonical.get("questions"), list):
        canonical["questions"] = [
            {
                **question,
                "options": [{"label": option} if isinstance(option, str) else option for option in question.get("options", [])],
            }
            for question in canonical["questions"]
            if isinstance(question, dict)
        ]
    return names.get(name, name), canonical


def _hook_entry(entry: dict[str, Any]) -> dict[str, Any]:
    if "_agy_original" not in entry:
        return entry
    message = entry.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), list):
        return entry
    content = []
    for block in message["content"]:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            raw_args = block.get("input")
            name, args = _canonical_tool_call(str(block.get("name", "")), raw_args if isinstance(raw_args, dict) else {})
            block = {**block, "name": name, "input": args}
        content.append(block)
    return {**entry, "message": {**message, "content": content}}


def _result_mapping(value: Any) -> dict[str, Any] | None:
    parsed = decoded(value)
    if isinstance(parsed, dict):
        return parsed
    if isinstance(value, str):
        for line in split_lines(value):
            parsed = decoded(line)
            if isinstance(parsed, dict):
                return parsed
        for match in re.finditer(r"\{", value):
            try:
                parsed, _end = json.JSONDecoder().raw_decode(value[match.start() :])
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed
    return None


def usage_tokens(entry: dict[str, Any]) -> dict[str, int] | None:
    entry = entry.get("_agy_original", entry)
    acp = _acp_usage(entry)
    if acp is not None:
        usage = {
            "input_tokens": acp.get("inputTokens"),
            "output_tokens": acp.get("outputTokens"),
            "cache_read_tokens": acp.get("cachedReadTokens"),
            "cache_write_tokens": acp.get("cachedWriteTokens"),
        }
    else:
        body = entry.get("step_update", entry)
        if not isinstance(body, dict) or body.get("type", body.get("step_type")) not in {"PLANNER_RESPONSE", "agent_response"}:
            return None
        usage = body.get("usage", body)
    if not isinstance(usage, dict) or not any(key in usage for key in ("input_tokens", "output_tokens")):
        return None

    def number(key: str) -> int:
        value = usage.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0

    return {
        "input_tokens": number("input_tokens"),
        "output_tokens": number("output_tokens"),
        "cache_creation_input_tokens": number("cache_write_tokens"),
        "cache_read_input_tokens": number("cache_read_tokens"),
    }
