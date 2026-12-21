"""hook出力をイベントごとに検証し、PreToolUseとStopはホストの契約を区別する。  pyfltr: allow-comment

契約外のフィールドはホストが実行時に破棄し、終了コードに現れないため、公式のHooksリファレンスの契約値を写してテストで照合する。
判別共用体の枝を`oneOf`と`additionalProperties: false`で表せるためJSON Schemaを使い、
検証器を自作する案と、各hookが実行時に自己検証する案は採らない。
CodexのStopの`systemMessage`は、Codex 0.172.0で`hook/completed`の警告として届き、本文と終了の可否を変えないことを確かめた。
"""

from __future__ import annotations

from typing import Any, cast

from jsonschema import Draft202012Validator

_COMMON_PROPERTIES: dict[str, dict[str, Any]] = {
    "continue": {"type": "boolean"},
    "stopReason": {"type": "string"},
    "suppressOutput": {"type": "boolean"},
    "systemMessage": {"type": "string"},
    "terminalSequence": {"type": "string"},
}

_PERMISSION_RULE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "toolName": {"type": "string"},
        "ruleContent": {"type": "string"},
    },
    "required": ["toolName"],
    "additionalProperties": False,
}

_PERMISSION_UPDATE_SCHEMA: dict[str, Any] = {
    "oneOf": [
        {
            "type": "object",
            "properties": {
                "type": {"enum": ["addRules", "replaceRules", "removeRules"]},
                "rules": {"type": "array", "items": _PERMISSION_RULE_SCHEMA},
                "behavior": {"enum": ["allow", "deny", "ask"]},
                "destination": {"enum": ["session", "localSettings", "projectSettings", "userSettings"]},
            },
            "required": ["type", "rules", "behavior", "destination"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {
                "type": {"const": "setMode"},
                "mode": {
                    "enum": [
                        "default",
                        "auto",
                        "acceptEdits",
                        "dontAsk",
                        "bypassPermissions",
                        "plan",
                        "manual",
                    ]
                },
                "destination": {"enum": ["session", "localSettings", "projectSettings", "userSettings"]},
            },
            "required": ["type", "mode", "destination"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {
                "type": {"enum": ["addDirectories", "removeDirectories"]},
                "directories": {"type": "array", "items": {"type": "string"}},
                "destination": {"enum": ["session", "localSettings", "projectSettings", "userSettings"]},
            },
            "required": ["type", "directories", "destination"],
            "additionalProperties": False,
        },
    ]
}

_PERMISSION_DECISION_SCHEMA: dict[str, Any] = {
    "oneOf": [
        {
            "type": "object",
            "properties": {
                "behavior": {"const": "allow"},
                "updatedInput": {"type": "object"},
                "updatedPermissions": {
                    "type": "array",
                    "items": _PERMISSION_UPDATE_SCHEMA,
                },
            },
            "required": ["behavior"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {
                "behavior": {"const": "deny"},
                "message": {"type": "string"},
                "interrupt": {"type": "boolean"},
            },
            "required": ["behavior"],
            "additionalProperties": False,
        },
    ]
}


def _hook_specific_schema(event_name: str, properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "hookEventName": {"const": event_name},
            **properties,
        },
        "required": ["hookEventName"],
        "additionalProperties": False,
    }


def _event_schema(
    event_name: str,
    *,
    top_level: dict[str, Any] | None = None,
    hook_specific: dict[str, Any] | None = None,
    require_reason_with_block: bool = False,
) -> dict[str, Any]:
    properties = {**_COMMON_PROPERTIES, **(top_level or {})}
    if hook_specific is not None:
        properties["hookSpecificOutput"] = _hook_specific_schema(event_name, hook_specific)
    schema: dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if require_reason_with_block:
        schema["allOf"] = [
            {
                "if": {"required": ["decision"]},
                "then": {"required": ["reason"]},
            }
        ]
    return schema


_BLOCK_PROPERTIES = {
    "decision": {"const": "block"},
    "reason": {"type": "string"},
}

HOOK_OUTPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    "PreCompact": _event_schema("PreCompact"),
    "SessionStart": _event_schema(
        "SessionStart",
        hook_specific={
            "additionalContext": {"type": "string"},
            "initialUserMessage": {"type": "string"},
            "watchPaths": {"type": "array", "items": {"type": "string"}},
            "sessionTitle": {"type": "string"},
            "reloadSkills": {"type": "boolean"},
        },
    ),
    "SubagentStart": _event_schema(
        "SubagentStart",
        hook_specific={"additionalContext": {"type": "string"}},
    ),
    "PreToolUse": _event_schema(
        "PreToolUse",
        hook_specific={
            "permissionDecision": {"enum": ["allow", "deny", "ask", "defer"]},
            "permissionDecisionReason": {"type": "string"},
            "updatedInput": {"type": "object"},
            "additionalContext": {"type": "string"},
        },
    ),
    "PostToolUse": _event_schema(
        "PostToolUse",
        top_level=_BLOCK_PROPERTIES,
        hook_specific={
            "additionalContext": {"type": "string"},
            "classifierContext": {"type": "string"},
            "updatedToolOutput": {},
            "updatedMCPToolOutput": {},
        },
    ),
    "PostToolUseFailure": _event_schema(
        "PostToolUseFailure",
        hook_specific={"additionalContext": {"type": "string"}},
    ),
    "PermissionDenied": _event_schema(
        "PermissionDenied",
        hook_specific={"retry": {"type": "boolean"}},
    ),
    "PermissionRequest": _event_schema(
        "PermissionRequest",
        hook_specific={"decision": _PERMISSION_DECISION_SCHEMA},
    ),
    "Stop": _event_schema(
        "Stop",
        top_level=_BLOCK_PROPERTIES,
        hook_specific={"additionalContext": {"type": "string"}},
        require_reason_with_block=True,
    ),
    "SubagentStop": _event_schema(
        "SubagentStop",
        top_level=_BLOCK_PROPERTIES,
        hook_specific={"additionalContext": {"type": "string"}},
        require_reason_with_block=True,
    ),
    "UserPromptSubmit": _event_schema(
        "UserPromptSubmit",
        top_level=_BLOCK_PROPERTIES,
        hook_specific={
            "additionalContext": {"type": "string"},
            "sessionTitle": {"type": "string"},
            "suppressOriginalPrompt": {"type": "boolean"},
        },
    ),
    "SessionEnd": _event_schema("SessionEnd"),
    "StopFailure": _event_schema("StopFailure"),
}


_CODEX_PRETOOLUSE_SCHEMA = _event_schema(
    "PreToolUse",
    top_level={"continue": {"const": True}, "suppressOutput": {"const": False}, "stopReason": False},
    hook_specific={
        "permissionDecision": {"enum": ["allow", "deny"]},
        "permissionDecisionReason": {"type": "string"},
        "updatedInput": {"type": "object"},
        "additionalContext": {"type": "string"},
    },
)
# Codex rust-v0.162.1のhooks/src/engine/output_parser.rsが定める受理条件。
_CODEX_PRETOOLUSE_SCHEMA["properties"]["hookSpecificOutput"]["allOf"] = [
    {
        "if": {"properties": {"permissionDecision": {"const": "allow"}}, "required": ["permissionDecision"]},
        "then": {"required": ["updatedInput"]},
    },
    {
        "if": {"required": ["updatedInput"]},
        "then": {"properties": {"permissionDecision": {"const": "allow"}}, "required": ["permissionDecision"]},
    },
    {
        "if": {"properties": {"permissionDecision": {"const": "deny"}}, "required": ["permissionDecision"]},
        "then": {
            "required": ["permissionDecisionReason"],
            "properties": {"permissionDecisionReason": {"type": "string", "pattern": r"\S"}},
        },
    },
    {"if": {"required": ["permissionDecisionReason"]}, "then": {"required": ["permissionDecision"]}},
]


def validate_hook_output(event_name: str, output: object, *, host: str = "claude-code") -> list[str]:
    """hook出力がイベントの契約を満たすか確かめ、違反内容を文字列で返す。"""
    schema = HOOK_OUTPUT_SCHEMAS.get(event_name)
    if host == "codex" and event_name == "PreToolUse":
        schema = _CODEX_PRETOOLUSE_SCHEMA
    if host == "codex" and event_name == "Stop":
        schema = {
            "oneOf": [
                {
                    "type": "object",
                    "properties": {"systemMessage": _COMMON_PROPERTIES["systemMessage"]},
                    "additionalProperties": False,
                },
                {
                    "type": "object",
                    "properties": {**_BLOCK_PROPERTIES, "systemMessage": _COMMON_PROPERTIES["systemMessage"]},
                    "required": ["decision", "reason"],
                    "additionalProperties": False,
                },
            ]
        }
    if schema is None:
        return [f"未定義のhookイベント: {event_name}"]
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(cast(Any, output)), key=lambda error: list(error.absolute_path))
    return [f"{'.'.join(str(part) for part in error.absolute_path) or '<root>'}: {error.message}" for error in errors]
