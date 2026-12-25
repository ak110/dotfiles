from __future__ import annotations

from typing import Any

EXPECTED_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "apply_runtime_changes": {
        "annotations": {"destructive_hint": False},
        "input_schema": {
            "properties": {
                "targets": {"items": {"enum": ["plugins", "agents_server"], "type": "string"}, "minItems": 1, "type": "array"}
            },
            "required": ["targets"],
            "type": "object",
        },
        "output_schema": {"additionalProperties": True, "title": "apply_runtime_changesDictOutput", "type": "object"},
    },
    "atk_agents": {
        "annotations": {"destructive_hint": True},
        "input_schema": {
            "properties": {
                "args": {"items": {"type": "string"}, "minItems": 1, "type": "array"},
                "cwd": {"type": "string"},
            },
            "required": ["args", "cwd"],
            "type": "object",
        },
        "output_schema": {"additionalProperties": True, "title": "atk_agentsDictOutput", "type": "object"},
    },
    "compact_conversation": {
        "annotations": {"destructive_hint": False},
        "input_schema": {"properties": {"resume": {"default": False, "type": "boolean"}}, "type": "object"},
        "output_schema": {"additionalProperties": True, "title": "compact_conversationDictOutput", "type": "object"},
    },
    "permissions": {
        "annotations": {"destructive_hint": True},
        "input_schema": {
            "properties": {
                "action": {"default": "list", "enum": ["list", "get", "prepare", "adopt", "revoke"], "type": "string"},
                "request_id": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
                "scope": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
                "source_session": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
            },
            "type": "object",
        },
        "output_schema": {"additionalProperties": True, "title": "permissionsDictOutput", "type": "object"},
    },
    "send_to_user": {
        "annotations": {"destructive_hint": False},
        "input_schema": {
            "properties": {
                "message": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
                "body_ref": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
                "kind": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None, "enum": ["completion", None]},
                "misdetection": {
                    "anyOf": [
                        {"items": {"additionalProperties": {"type": "string"}, "type": "object"}, "type": "array"},
                        {"type": "null"},
                    ],
                    "default": None,
                },
            },
            "type": "object",
        },
        "output_schema": {"additionalProperties": True, "title": "send_to_userDictOutput", "type": "object"},
    },
    "send_to_user_preflight": {
        "annotations": {"read_only_hint": True},
        "input_schema": {
            "properties": {
                "checked": {"default": False, "type": "boolean"},
                "draft": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
                "ready": {"default": False, "type": "boolean"},
            },
            "type": "object",
        },
        "output_schema": {"additionalProperties": True, "title": "send_to_user_preflightDictOutput", "type": "object"},
    },
}

EXPECTED_TOOL_NAMES = frozenset(EXPECTED_TOOL_SCHEMAS)
