from __future__ import annotations

from typing import Any, cast

from jsonschema import Draft202012Validator

_COMMON_INPUT_PROPERTIES: dict[str, dict[str, Any]] = {
    "session_id": {"type": "string"},
    "cwd": {"type": "string"},
    "transcript_path": {"type": "string"},
    "permission_mode": {"type": "string"},
    "agent_id": {"type": "string"},
    "agent_type": {"type": "string"},
    "model": {"type": "string"},
    "effort": {"type": "string"},
    "turn_id": {"type": "string"},
    "runtime": {"type": "string"},
}


def _input_schema(
    event_name: str,
    *,
    properties: dict[str, Any] | None = None,
    required: tuple[str, ...] = (),
) -> dict[str, Any]:
    merged: dict[str, Any] = {
        **_COMMON_INPUT_PROPERTIES,
        "hook_event_name": {"const": event_name},
        **(properties or {}),
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": merged,
        "required": ["hook_event_name", *required],
        "additionalProperties": True,
    }


HOOK_INPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    "SessionStart": _input_schema(
        "SessionStart",
        properties={"source": {"enum": ["startup", "resume", "clear", "compact", "fork"]}},
        required=("source",),
    ),
    "SubagentStart": _input_schema(
        "SubagentStart",
        properties={"agent_type": {"type": "string", "minLength": 1}},
        required=("agent_type",),
    ),
    "PreToolUse": _input_schema(
        "PreToolUse",
        properties={
            "tool_name": {"type": "string", "minLength": 1},
            "tool_input": {"type": "object"},
            "tool_use_id": {"type": "string"},
        },
        required=("tool_name", "tool_input"),
    ),
    "PostToolUse": _input_schema(
        "PostToolUse",
        properties={
            "tool_name": {"type": "string", "minLength": 1},
            "tool_input": {"type": "object"},
            "tool_response": {},
            "tool_use_id": {"type": "string"},
        },
        required=("tool_name", "tool_input"),
    ),
    "PostToolUseFailure": _input_schema(
        "PostToolUseFailure",
        properties={
            "tool_name": {"type": "string", "minLength": 1},
            "tool_input": {"type": "object"},
            "tool_use_id": {"type": "string"},
            "error": {"type": "string"},
            "is_interrupt": {"type": "boolean"},
        },
        required=("tool_name",),
    ),
    "PermissionDenied": _input_schema(
        "PermissionDenied",
        properties={
            "tool_name": {"type": "string", "minLength": 1},
            "tool_input": {"type": "object"},
            "tool_use_id": {"type": "string"},
            "reason": {"type": "string"},
        },
        required=("tool_name",),
    ),
    "PermissionRequest": _input_schema(
        "PermissionRequest",
        properties={
            "tool_name": {"type": "string", "minLength": 1},
            "tool_input": {"type": "object"},
            "tool_use_id": {"type": "string"},
        },
        required=("tool_name", "tool_input"),
    ),
    "Stop": _input_schema(
        "Stop",
        properties={
            "stop_hook_active": {"type": "boolean"},
            "last_assistant_message": {"type": "string"},
            "background_tasks": {"type": "array"},
        },
    ),
    "SubagentStop": _input_schema(
        "SubagentStop",
        properties={
            "stop_hook_active": {"type": "boolean"},
            "last_assistant_message": {"type": "string"},
            "agent_transcript_path": {"type": "string"},
        },
    ),
    "UserPromptSubmit": _input_schema(
        "UserPromptSubmit",
        properties={"prompt": {"type": "string"}},
        required=("prompt",),
    ),
    "PreCompact": _input_schema(
        "PreCompact",
        properties={
            "trigger": {"enum": ["manual", "auto"]},
            "custom_instructions": {"type": "string"},
        },
    ),
    "SessionEnd": _input_schema(
        "SessionEnd",
        properties={"reason": {"type": "string"}},
    ),
    "StopFailure": _input_schema(
        "StopFailure",
        properties={"error": {"type": "string"}, "error_details": {"type": "string"}},
    ),
    "Interrupt": _input_schema("Interrupt"),
}


_ANTIGRAVITY_RAW_COMMON: dict[str, dict[str, Any]] = {
    "conversationId": {"type": "string", "minLength": 1},
    "workspacePaths": {"type": "array", "items": {"type": "string"}},
    "transcriptPath": {"type": "string"},
    "modelName": {"type": "string"},
    "effort": {"type": "string"},
    "source": {"type": "string"},
    "error": {"type": "string"},
    "toolResult": {},
}

_ANTIGRAVITY_TOOL_CALL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "minLength": 1},
        "args": {},
        "result": {},
    },
    "required": ["name"],
    "additionalProperties": True,
}


def _antigravity_raw_schema(*, require_tool_call: bool = False) -> dict[str, Any]:
    properties: dict[str, Any] = {**_ANTIGRAVITY_RAW_COMMON, "toolCall": _ANTIGRAVITY_TOOL_CALL_SCHEMA}
    required = ["conversationId", "toolCall"] if require_tool_call else ["conversationId"]
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": True,
    }


ANTIGRAVITY_RAW_INPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    "SessionStart": _antigravity_raw_schema(),
    "PreInvocation": _antigravity_raw_schema(),
    "PreToolUse": _antigravity_raw_schema(require_tool_call=True),
    "PostToolUse": _antigravity_raw_schema(require_tool_call=True),
    "PostInvocation": _antigravity_raw_schema(),
    "Stop": _antigravity_raw_schema(),
}

_CODEX_TURN_EVENTS = frozenset({"PreToolUse", "PostToolUse", "Stop", "SubagentStop", "Interrupt"})
_SUPPORTED_HOSTS = frozenset({"claude-code", "codex", "antigravity", "antigravity-normalized"})


def _schema_for(event_name: str, host: str) -> dict[str, Any] | None:
    if host == "antigravity":
        return ANTIGRAVITY_RAW_INPUT_SCHEMAS.get(event_name)
    base = HOOK_INPUT_SCHEMAS.get(event_name)
    if base is None:
        return None
    schema: dict[str, Any] = {
        **base,
        "properties": dict(base["properties"]),
        "required": list(base["required"]),
    }
    if host == "codex":
        if event_name in _CODEX_TURN_EVENTS:
            schema["properties"]["turn_id"] = {"type": "string", "minLength": 1}
            if "turn_id" not in schema["required"]:
                schema["required"].append("turn_id")
        elif event_name == "UserPromptSubmit":
            schema["anyOf"] = [
                {"required": ["turn_id"], "properties": {"turn_id": {"type": "string", "minLength": 1}}},
                {"required": ["model"], "properties": {"model": {"type": "string", "minLength": 1}}},
            ]
    elif host == "antigravity-normalized":
        schema["properties"]["runtime"] = {"const": "agy"}
        if "runtime" not in schema["required"]:
            schema["required"].append("runtime")
    return schema


def validate_hook_input(event_name: str, payload: object, *, host: str = "claude-code") -> list[str]:
    if host not in _SUPPORTED_HOSTS:
        return [f"未定義のhookホスト: {host}"]
    schema = _schema_for(event_name, host)
    if schema is None:
        return [f"未定義のhookイベント: {event_name} (host={host})"]
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(cast(Any, payload)), key=lambda error: list(error.absolute_path))
    return [f"{'.'.join(str(part) for part in error.absolute_path) or '<root>'}: {error.message}" for error in errors]


_DEFAULT_FIELDS: dict[str, dict[str, Any]] = {
    "SessionStart": {"source": "startup"},
    "SubagentStart": {"agent_type": "general-purpose"},
    "PreToolUse": {"tool_name": "Bash", "tool_input": {}},
    "PostToolUse": {"tool_name": "Bash", "tool_input": {}, "tool_response": {}},
    "PostToolUseFailure": {"tool_name": "Bash", "tool_input": {}},
    "PermissionDenied": {"tool_name": "Bash", "tool_input": {}},
    "PermissionRequest": {"tool_name": "Bash", "tool_input": {}},
    "Stop": {},
    "SubagentStop": {},
    "UserPromptSubmit": {"prompt": "hello"},
    "PreCompact": {"trigger": "auto"},
    "SessionEnd": {},
    "StopFailure": {},
    "Interrupt": {},
}


def build_hook_input(event_name: str, *, host: str = "claude-code", **overrides: Any) -> dict[str, Any]:
    if host not in _SUPPORTED_HOSTS:
        raise ValueError(f"未定義のhookホスト: {host}")
    if host == "antigravity":
        if event_name not in ANTIGRAVITY_RAW_INPUT_SCHEMAS:
            raise ValueError(f"未定義のhookイベント: {event_name} (host={host})")
        payload: dict[str, Any] = {"conversationId": "conv-fixture"}
        if event_name in {"PreToolUse", "PostToolUse"}:
            payload["toolCall"] = {"name": "run_command", "args": {}}
        payload.update(overrides)
    else:
        if event_name not in _DEFAULT_FIELDS:
            raise ValueError(f"未定義のhookイベント: {event_name} (host={host})")
        payload = {"hook_event_name": event_name, **_DEFAULT_FIELDS[event_name]}
        if host == "codex":
            if event_name in _CODEX_TURN_EVENTS or event_name == "UserPromptSubmit":
                payload["turn_id"] = "turn-fixture"
        elif host == "antigravity-normalized":
            payload["runtime"] = "agy"
        payload.update(overrides)
    errors = validate_hook_input(event_name, payload, host=host)
    if errors:
        raise ValueError(f"hook入力契約違反 ({host}/{event_name}): {'; '.join(errors)}")
    return payload
