"""Claude Codeはplugin経由で配布したMCPサーバーのツール名を`mcp__plugin_<plugin-name>_<server-key>__`で、Codexは
`mcp__<server-key>__`で修飾する。 pyfltr: allow-comment(外部制約)
"""

import json
from collections.abc import Mapping
from typing import Any, Literal

from agent_toolkit._common import session_layout

MCP_NAMESPACES: tuple[str, ...] = (
    "mcp__plugin_agent-toolkit_agents_server__",
    "mcp__agents_server__",
)

_SEND_TO_USER_TOOLS = {prefix + "send_to_user" for prefix in MCP_NAMESPACES} | {
    "mcp__plugin_agent-toolkit_agent-toolkit__send_to_user",
    "mcp__agent-toolkit__send_to_user",
}


def is_send_to_user_tool(name: object) -> bool:
    return isinstance(name, str) and name in _SEND_TO_USER_TOOLS


UNSANDBOXED_ATK = "atk_agents"

START_OPERATIONS: frozenset[str] = frozenset(("start",))

type StartMode = Literal["task", "delegate", "explore", "write", "shell"]

START_MODES: tuple[StartMode, ...] = ("task", "delegate", "explore", "write", "shell")

START_MODE_MODEL_TYPES: Mapping[str, str] = {"explore": "chores_fast", "write": "write", "shell": "chores_fast"}


LEGACY_START_MODES: Mapping[str, StartMode] = {
    "start_custom": "delegate",
    "start_explore": "explore",
    "start_write": "write",
    "start_shell": "shell",
}

RECORDED_START_OPERATIONS: frozenset[str] = START_OPERATIONS | frozenset(LEGACY_START_MODES)

ASYNC_START_RESULT_OPERATIONS = frozenset({"start_submit", "start_status"})


def async_started_child_id(result: Mapping[str, object]) -> str | None:
    child = result.get("session_id")
    if result.get("request_status") == "started" and isinstance(child, str) and session_layout.valid_session_id(child):
        return child
    return None


LIGHT_ROLES: frozenset[str] = frozenset({"explore", "write", "shell"})

DELEGATE_STEP = "execute"


def text_value(value: object) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def text_value_or_none(value: object) -> str | None:
    return None if value is None else text_value(value)


def canonical_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    given = {name: value for name, value in arguments.items() if value is not None}
    role = given.pop("role", None)
    if role in ("delegate", *LIGHT_ROLES):
        given["mode"] = role
    elif role and role != "task":
        given["subagent_md_path"] = role
    if step := given.pop("step", None):
        given["model_type"] = step
    named = [given.pop(name, None) for name in ("extra_params", "params")]
    if any(isinstance(params, Mapping) for params in named):
        given["extra_params"] = {
            name: text_value(value)
            for params in named
            if isinstance(params, Mapping)
            for name, value in params.items()
            if value is not None
        }
    return given


def _start_mode(given: Mapping[str, Any]) -> StartMode | None:
    if given.get("subagent_md_path"):
        return "task"
    mode = given.get("mode")
    if mode not in (None, "task"):
        return mode if mode in START_MODES else None
    if given.get("prompt") is not None:
        return "delegate"
    return "shell" if given.get("command") is not None else "task"


def start_mode(operation: str, arguments: Mapping[str, Any] | None) -> StartMode | None:
    if operation in START_OPERATIONS:
        return _start_mode(canonical_arguments(arguments) if isinstance(arguments, Mapping) else {})
    return LEGACY_START_MODES.get(operation)
