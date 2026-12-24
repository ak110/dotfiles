from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
from collections.abc import Sequence

from agent_toolkit._agents_server import (
    tool_names as _agents_server_tool_names,
)
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._agents_server import managed_interrupt, tool_arguments
lazy from agent_toolkit._common import delegated_session, session_launchers
lazy from agent_toolkit._common.shell_segments import extract_execution_segments
lazy from agent_toolkit._common.shell_tokens import is_atk_command
lazy from agent_toolkit._hooks import agent_id as _agent_id
lazy from agent_toolkit._hooks.host import is_antigravity_payload
lazy from agent_toolkit._hooks.notice_text import GENERIC_AGENT_LAUNCH, SUBAGENT_KILL_MAIN_ONLY
lazy from agent_toolkit._hooks.pretooluse.notices import _block_notice

_AGENTS_SERVER_NAMESPACES = _agents_server_tool_names.MCP_NAMESPACES
_AGENTS_SERVER_START_TOOLS = frozenset(
    f"{namespace}{tool}" for namespace in _AGENTS_SERVER_NAMESPACES for tool in _agents_server_tool_names.START_OPERATIONS
)
_AGENTS_SERVER_SEND_TOOLS = frozenset(f"{namespace}send_message" for namespace in _AGENTS_SERVER_NAMESPACES)
_AGENTS_SERVER_KILL_TOOLS = frozenset(f"{namespace}kill" for namespace in _AGENTS_SERVER_NAMESPACES)
_AGENTS_SERVER_LIST_TOOLS = frozenset(f"{namespace}list" for namespace in _AGENTS_SERVER_NAMESPACES)
_AGENTS_SERVER_TOOL_NAMES = (
    _AGENTS_SERVER_START_TOOLS
    | _AGENTS_SERVER_SEND_TOOLS
    | _AGENTS_SERVER_KILL_TOOLS
    | _AGENTS_SERVER_LIST_TOOLS
    | {f"{namespace}start_submit" for namespace in _AGENTS_SERVER_NAMESPACES}
)

AGENTS_SERVER_HOOK_TOOL_NAMES = _AGENTS_SERVER_TOOL_NAMES

AGENT_TOOL_NAMES = frozenset({"Agent", "Task"})
_GENERIC_AGENT_TYPES = frozenset({"", "claude", "general-purpose"})
_AGENT_REASON = re.compile(r"^[ \t]*Agentを使う理由:[ \t]*\S", re.MULTILINE)


def _check_generic_agent_launch(payload: dict, tool_input: dict) -> str | None:
    if is_antigravity_payload(payload) or delegated_session.is_lightweight_delegated(os.environ):
        return None
    if (tool_input.get("subagent_type") or "") not in _GENERIC_AGENT_TYPES:
        return None
    if _AGENT_REASON.search(str(tool_input.get("prompt") or "")):
        return None
    return _block_notice(GENERIC_AGENT_LAUNCH, check=Check.MISTAKE)


def _check_subagent_kill(payload: dict, command: str) -> str | None:
    """対話の会話の`atk agents kill`は、process-loopの配下の会話を中断できる（`_agents_server/managed_interrupt.py`）。
    サブエージェントのシェルはメインと同じ環境変数を持ち、`atk`からは区別できない。
    pyfltr: allow-comment(判断の理由)
    """
    if "kill" not in command or delegated_session.is_delegated(os.environ) or not _is_subagent(payload):
        return None
    for segment in extract_execution_segments(command):
        if not segment.resolved or not is_atk_command(segment.tokens) or tuple(segment.tokens[1:3]) != ("agents", "kill"):
            continue
        if "--schema" in segment.tokens or {"-h", "--help"} & set(segment.tokens):
            continue
        arguments = _kill_arguments(segment.tokens[3:])
        if arguments is None or managed_interrupt.covers(arguments):
            return _block_notice(SUBAGENT_KILL_MAIN_ONLY, check=Check.AUTHORITY)
    return None


def _is_subagent(payload: dict) -> bool:
    if is_antigravity_payload(payload):
        # Antigravityのhookの入力は、サブエージェントでも自身の会話IDだけを示す。 pyfltr: allow-comment(外部制約)
        return not managed_interrupt.interactive_antigravity(str(payload.get("session_id") or ""))
    return not _agent_id.is_main_agent_context(payload, {})


def _kill_arguments(tokens: Sequence[str]) -> dict | None:
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    tool_arguments.add_flags(parser, tool_arguments.KILL)
    parser.add_argument("--arguments")
    parser.add_argument("--arguments-file", type=pathlib.Path)
    try:
        args, unknown = parser.parse_known_args(list(tokens))
        text = args.arguments if args.arguments_file is None else args.arguments_file.read_text(encoding="utf-8")
        written = {} if text is None else json.loads(text)
    except argparse.ArgumentError, OSError, ValueError, SystemExit:
        return None
    if unknown or not isinstance(written, dict):
        return None
    arguments = {**written, **tool_arguments.given(args, tool_arguments.KILL)}
    if not session_launchers.valid_launcher(arguments.get("session_id")):
        return None
    return arguments
