from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
from collections.abc import Sequence

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._agents_server import managed_interrupt, tool_arguments
lazy from agent_toolkit._common import delegated_session, session_launchers, task_documents
lazy from agent_toolkit._common.shell_cwd import CwdResolution, bash_invocation_cwds
lazy from agent_toolkit._common.shell_tokens import is_atk_command
lazy from agent_toolkit._hooks import agent_id as _agent_id
lazy from agent_toolkit._hooks.host import is_antigravity_payload
lazy from agent_toolkit._hooks.notice_text import GENERIC_AGENT_LAUNCH, NATIVE_AGENT_LAUNCH, SUBAGENT_KILL_MAIN_ONLY
lazy from agent_toolkit._hooks.pretooluse.file_reads import read_regular_text
lazy from agent_toolkit._hooks.pretooluse.notices import _block_notice

_AGY_WORKFLOW = "run_workflow"
AGENT_TOOL_NAMES = frozenset({"Agent", "Task", _AGY_WORKFLOW})
_GENERIC_AGENT_TYPES = frozenset({"", "claude", "general-purpose"})
_AGY_GENERIC_AGENT_TYPES = _GENERIC_AGENT_TYPES | {"self", "research"}
_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[3]
_AGENT_REASON = re.compile(r"^[ \t#]*Agentを使う理由:[ \t]*\S", re.MULTILINE)


def _check_generic_agent_launch(payload: dict, tool_input: dict) -> str | None:
    if delegated_session.is_lightweight_delegated(os.environ):
        return None
    if is_antigravity_payload(payload):
        return _check_native_launch(payload, tool_input) if delegated_session.is_delegated(os.environ) else None
    if (tool_input.get("subagent_type") or "") not in _GENERIC_AGENT_TYPES:
        return None
    if _AGENT_REASON.search(str(tool_input.get("prompt") or "")):
        return None
    return _block_notice(GENERIC_AGENT_LAUNCH, check=Check.MISTAKE)


def _check_native_launch(payload: dict, tool_input: dict) -> str | None:
    if payload.get("tool_name") == _AGY_WORKFLOW:
        inputs = ("Description", "Script")
    elif _is_agy_generic_type(str(tool_input.get("subagent_type") or "")):
        inputs = ("prompt",)
    else:
        return None
    if any(_AGENT_REASON.search(str(tool_input.get(name) or "")) for name in inputs):
        return None
    return _block_notice(NATIVE_AGENT_LAUNCH, check=Check.MISTAKE)


def _is_agy_generic_type(agent_type: str) -> bool:
    if agent_type in _AGY_GENERIC_AGENT_TYPES:
        return True
    document = agent_type.removeprefix("agent-toolkit:") + task_documents.TASK_DOCUMENT_SUFFIX
    return (_PLUGIN_ROOT / task_documents.ROLE_DOCUMENT_DIRECTORY / document).is_file()


def _check_subagent_kill(payload: dict, command: str) -> str | None:
    """対話の会話の`atk agents kill`は、process-loopの配下の会話を中断できる（`_agents_server/managed_interrupt.py`）。
    サブエージェントのシェルはメインと同じ環境変数を持ち、`atk`からは区別できない。
    pyfltr: allow-comment(判断の理由)
    """
    if "kill" not in command or delegated_session.is_delegated(os.environ) or not _is_subagent(payload):
        return None
    cwd = payload.get("cwd")
    for invocation, position in bash_invocation_cwds(command, cwd if isinstance(cwd, str) else "", effects=True):
        tokens = invocation.variable_tokens
        if not is_atk_command(tokens) or tokens[1:3] != ("agents", "kill"):
            continue
        if "--schema" in tokens or {"-h", "--help"} & set(tokens):
            continue
        arguments = _kill_arguments(tokens[3:], position)
        if arguments is None or managed_interrupt.covers(arguments):
            return _block_notice(SUBAGENT_KILL_MAIN_ONLY, check=Check.OWNER)
    return None


def _is_subagent(payload: dict) -> bool:
    if is_antigravity_payload(payload):
        # Antigravityのフックの入力は、サブエージェントでも自身の会話IDだけを示す。 pyfltr: allow-comment(外部制約)
        return not managed_interrupt.interactive_antigravity(str(payload.get("session_id") or ""))
    return not _agent_id.is_main_agent_context(payload, {})


def _kill_arguments(tokens: Sequence[str], position: CwdResolution) -> dict | None:
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    tool_arguments.add_flags(parser, tool_arguments.KILL)
    parser.add_argument("--arguments")
    parser.add_argument("--arguments-file", type=pathlib.Path)
    try:
        args, unknown = parser.parse_known_args(list(tokens))
        text = args.arguments
        if args.arguments_file is not None:
            if not args.arguments_file.is_absolute() and not position.resolved:
                return None
            text = read_regular_text(pathlib.Path(position.path, args.arguments_file))
            if text is None:
                return None
        written = {} if text is None else json.loads(text)
    except argparse.ArgumentError, OSError, ValueError, SystemExit:
        return None
    if unknown or not isinstance(written, dict):
        return None
    arguments = {**written, **tool_arguments.given(args, tool_arguments.KILL)}
    if not session_launchers.valid_launcher(arguments.get("session_id")):
        return None
    return arguments
