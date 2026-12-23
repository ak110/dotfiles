from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import sys
import uuid
from collections.abc import Mapping
from typing import Any, cast

lazy from mcp.types import CallToolRequestParams, CallToolResult, TextContent

from agent_toolkit._agents_server import host_observation, logging_config
from agent_toolkit._atk import help_text as _help
from agent_toolkit._common import agents_db, delegated_session, runtime_environment, send_delivery_ids
from agent_toolkit._common.next_action import with_next_action
lazy from agent_toolkit._agents_server import direct

TOOLS = {
    "start": "start",
    "start-submit": "start_submit",
    "start-status": "start_status",
    "send-message": "send_message",
    "kill": "kill",
    "stop": "stop",
    "transfer-ownership": "transfer_ownership",
}


def build_parsers(sub: argparse._SubParsersAction) -> None:
    for command in TOOLS:
        parser = _help.add_command(sub, command, **_help.HELP[f"atk agents {command}"])
        parser.set_defaults(error_parser=parser)
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument("--arguments", help="MCPツールへ渡す引数のJSONオブジェクト。")
        source.add_argument(
            "--arguments-file",
            type=pathlib.Path,
            help="MCPツールへ渡す引数のJSONオブジェクトを保持するUTF-8ファイルの絶対パス。",
        )
        source.add_argument("--schema", action="store_true", help="MCPツールの説明と引数の定義（JSON Schema）を表示する。")


def dispatch(args: argparse.Namespace, environment: Mapping[str, str]) -> int:
    tool = TOOLS[args.agents_subcommand]
    if args.schema:
        print(json.dumps(_tool_definition(tool), ensure_ascii=False, indent=2))
        return 0
    arguments = _load_arguments(args)
    if tool != "transfer_ownership" and isinstance(target := arguments.get("session_id"), str):
        arguments = {**arguments, "session_id": agents_db.seat(target) or target}
    conversation = delegated_session.current_conversation_session_id(environment)
    if tool == "send_message" and not arguments.get("delivery_id"):
        # 呼出元の会話が分かれば、未確定の後の同じ宛先・本文の出し直しへ同じ配送IDを付ける。  # pyfltr: allow-comment
        reserved = send_delivery_ids.reserve(conversation, arguments, "cli") if conversation else None
        arguments = reserved or {**arguments, "delivery_id": f"cli-{uuid.uuid4().hex}"}
    if agents_db.is_agent_id(arguments.get("session_id")) and tool in {"send_message", "kill", "stop"}:
        code = _runner_call(tool, arguments)
        if tool == "send_message" and code == 0 and conversation:
            send_delivery_ids.release(conversation, "cli", arguments)
        return code
    logging_config.configure_command_logging()
    try:
        result = asyncio.run(_run_tool(tool, arguments, environment))
    finally:
        logging_config.close_logging()
    for item in result.content:
        if isinstance(item, TextContent):
            print(item.text)
    if tool == "send_message" and not result.is_error and conversation:
        send_delivery_ids.release(conversation, "cli", arguments)
    return 1 if result.is_error else 0


async def _run_tool(tool: str, arguments: Mapping[str, Any], environment: Mapping[str, str]) -> CallToolResult:
    params = CallToolRequestParams(name=tool, arguments=dict(arguments))
    return cast("CallToolResult", await direct.Tools(_caller(environment)).call(None, params))


def _runner_call(tool: str, arguments: Mapping[str, Any]) -> int:
    """呼出元の会話を求めずに操作する。引数の検査と誤りの本文は、MCPからの呼び出しと同じにする。  pyfltr: allow-comment"""
    from agent_toolkit._agents_server.mcp_tools import mcp

    result = asyncio.run(mcp.call_local_tool(tool, arguments))
    if result.is_error:
        print("\n".join(item.text for item in result.content if item.type == "text"), file=sys.stderr)
        return 1
    print(json.dumps(result.structured_content, ensure_ascii=False))
    return 0


def _load_arguments(args: argparse.Namespace) -> dict[str, Any]:
    text = args.arguments
    if args.arguments_file is not None:
        if not args.arguments_file.is_absolute():
            args.error_parser.error(
                with_next_action("--arguments-fileが絶対パスではない", "--arguments-fileには絶対パスを指定する")
            )
        try:
            text = args.arguments_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            args.error_parser.error(
                with_next_action(f"--arguments-fileをUTF-8で読めません: {error}", "UTF-8で保存した引数のファイルを指定する")
            )
    value: Any = None
    try:
        value = json.loads(text)
    except ValueError as error:
        args.error_parser.error(
            with_next_action(f"引数がJSONとして不正: {error}", "`--schema`で引数の定義を確かめ、JSONオブジェクトで指定する")
        )
    if not isinstance(value, dict):
        args.error_parser.error(
            with_next_action("引数がJSONオブジェクトではない", "`--schema`で引数の定義を確かめ、JSONオブジェクトで指定する")
        )
    return value


def _caller(environment: Mapping[str, str]) -> runtime_environment.CallerContext:
    host, settings = host_observation.observe_host(os.getpid())
    return runtime_environment.CallerContext(
        {**environment, delegated_session.CALLER_PLUGIN_ROOT_ENV: str(pathlib.Path(__file__).resolve().parents[2])},
        pathlib.Path.cwd(),
        parent_settings=settings,
        host_process=dict(host) if host is not None else None,
    )


def _tool_definition(tool: str) -> dict[str, Any]:
    from agent_toolkit._agents_server.mcp_tools import mcp

    definition = next(item for item in asyncio.run(mcp.list_tools()) if item.name == tool)
    return definition.model_dump(by_alias=True, exclude_none=True)
