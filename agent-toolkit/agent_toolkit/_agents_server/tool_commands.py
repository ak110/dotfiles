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

from agent_toolkit._agents_server import host_observation, logging_config, tool_arguments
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

_ARGUMENTS = {
    "start": tool_arguments.START,
    "start_submit": (tool_arguments.REQUEST_ID, *tool_arguments.START),
    "start_status": tool_arguments.START_STATUS,
    "send_message": tool_arguments.SEND,
    "kill": tool_arguments.KILL,
    "stop": tool_arguments.STOP,
    "transfer_ownership": tool_arguments.TRANSFER,
}


def build_parsers(sub: argparse._SubParsersAction) -> None:
    for command, tool in TOOLS.items():
        parser = _help.add_command(sub, command, **_help.HELP[f"atk agents {command}"])
        parser.set_defaults(error_parser=parser)
        tool_arguments.add_flags(parser, _ARGUMENTS[tool])
        if tool in _BODY_TOOLS:
            parser.add_argument("--prompt-file", metavar="PATH", help="本文を保持するUTF-8のファイル。`-`は標準入力から読む。")
        # process-loopと以前の版の手順は、引数をJSONで渡す。  # pyfltr: allow-comment
        parser.add_argument("--arguments", help=argparse.SUPPRESS)
        parser.add_argument("--arguments-file", type=pathlib.Path, help=argparse.SUPPRESS)
        parser.add_argument("--schema", action="store_true", help=argparse.SUPPRESS)


_BODY_TOOLS = frozenset({"start", "start_submit", "send_message"})


def dispatch(args: argparse.Namespace, environment: Mapping[str, str]) -> int:
    tool = TOOLS[args.agents_subcommand]
    if args.schema:
        print(json.dumps(_tool_definition(tool), ensure_ascii=False, indent=2))
        return 0
    arguments = _load_arguments(args, tool)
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


def _load_arguments(args: argparse.Namespace, tool: str) -> dict[str, Any]:
    """引数で渡された値と、JSONで渡された値を合わせる。両方にある値は引数を使う。  pyfltr: allow-comment"""
    given = tool_arguments.given(args, _ARGUMENTS[tool])
    if tool in _BODY_TOOLS and (source := args.prompt_file or ("-" if given.get("prompt") == "-" else None)) is not None:
        try:
            given["prompt"] = sys.stdin.read() if source == "-" else pathlib.Path(source).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            args.error_parser.error(
                with_next_action(f"--prompt-fileをUTF-8で読めません: {error}", "UTF-8で保存した本文のファイルを指定する")
            )
    if tool == "start_submit":
        identifier = given.pop("request_id", None)
        given = {**({"request_id": identifier} if identifier else {}), **({"arguments": given} if given else {})}
    written = _json_arguments(args)
    if not (merged := {**written, **given}):
        args.error_parser.error(with_next_action("引数がない", "`--help`で引数を確かめて指定する"))
    return merged


def _json_arguments(args: argparse.Namespace) -> dict[str, Any]:
    text = args.arguments
    if args.arguments_file is not None:
        try:
            text = args.arguments_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            args.error_parser.error(
                with_next_action(f"--arguments-fileをUTF-8で読めません: {error}", "UTF-8で保存した引数のファイルを指定する")
            )
    if text is None:
        return {}
    value: Any = None
    try:
        value = json.loads(text)
    except ValueError as error:
        args.error_parser.error(
            with_next_action(f"引数がJSONとして不正: {error}", "`--help`の引数で1つずつ渡すか、JSONオブジェクトを直す")
        )
    if not isinstance(value, dict):
        args.error_parser.error(
            with_next_action("引数がJSONオブジェクトではない", "`--help`の引数で1つずつ渡すか、JSONオブジェクトを直す")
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
