from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import signal
import sys
import threading
import uuid
from collections.abc import Coroutine, Mapping
from typing import Any

from agent_toolkit._agents_server import host_observation, logging_config, tool_arguments, tool_call_metrics
from agent_toolkit._atk import help_text as _help
from agent_toolkit._common import (
    agents_db,
    delegated_session,
    delivery_class,
    runtime_environment,
    send_delivery_ids,
    session_ids,
)
from agent_toolkit._common.next_action import ActionableError, with_next_action
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._agents_server import agent_operations, direct, operation_results, runner_client
lazy from agent_toolkit._atk import launch_refresh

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
    for command, tool in TOOLS.items():
        parser = _help.add_command(sub, command, **_help.HELP[f"atk agents {command}"])
        parser.set_defaults(error_parser=parser)
        tool_arguments.add_flags(parser, tool_arguments.OPERATIONS[tool])
        if tool in _BODY_TOOLS:
            parser.add_argument(
                "--prompt-file",
                "--body-file",
                dest="prompt_file",
                metavar="PATH",
                help="本文を保持するUTF-8のファイル。`-`は標準入力から読む。",
            )
        parser.add_argument("--arguments", help=argparse.SUPPRESS)
        parser.add_argument("--arguments-file", type=pathlib.Path, help=argparse.SUPPRESS)


_BODY_TOOLS = frozenset({"start", "start_submit", "send_message"})


def expand_agent_id(target: str) -> str:
    suffix = target.removeprefix(agents_db.ID_PREFIX)
    if suffix == target or len(suffix) >= 36:
        return target
    if not session_ids.valid_session_id(target) or not agents_db.exists():
        raise runner_client.unknown(target)
    pattern = target + "*" if len(suffix) >= 8 else target
    with agents_db.connect() as connection:
        matches = [row["id"] for row in connection.execute("SELECT id FROM agents WHERE id GLOB ? ORDER BY id", (pattern,))]
    if not matches:
        raise runner_client.unknown(target)
    if len(matches) == 1 or matches[0] == target:
        return matches[0]
    raise ActionableError(
        Check.MISTAKE.explain(f"{target}に複数の担当が一致した: {', '.join(matches)}"),
        next_action="候補から対象を選び、完全なsession_idを指定する",
    )


def dispatch(args: argparse.Namespace, environment: Mapping[str, str]) -> int:
    tool = TOOLS[args.agents_subcommand]
    arguments = _load_arguments(args, tool)
    launch = arguments.get("arguments") if tool == "start_submit" else arguments
    try:
        if isinstance(launch, dict) and isinstance(source := launch.get("handoff_from"), str):
            launch["handoff_from"] = expand_agent_id(source)
        if isinstance(target := arguments.get("session_id"), str):
            target = expand_agent_id(target)
            arguments["session_id"] = target if tool == "transfer_ownership" else agents_db.seat(target) or target
    except ActionableError as error:
        print(agent_operations.refused(tool, delivery_class.mark(error, delivery_class.REJECTED)).text, file=sys.stderr)
        return 1
    conversation = delegated_session.current_conversation_session_id(environment)
    if tool == "send_message" and not arguments.get("delivery_id"):
        reserved = send_delivery_ids.reserve(conversation, arguments, "cli") if conversation else None
        arguments = reserved or {**arguments, "delivery_id": f"cli-{uuid.uuid4().hex}"}
    logging_config.configure_command_logging()
    call = tool_call_metrics.Call.start(None, tool)
    outcome: tool_call_metrics.Result = "unexpected_error"
    try:
        with launch_refresh.waiting("leave"):
            result = asyncio.run(_until_terminated(_perform(operation_results.OperationRequest(tool, arguments), environment)))
        outcome = result.result
    except asyncio.CancelledError:
        outcome = "cancelled"
        return 128 + signal.SIGTERM
    finally:
        call.finish(outcome)
        logging_config.close_logging()
    print(result.text, file=sys.stderr if result.is_error else sys.stdout)
    if tool == "send_message" and not result.is_error and conversation:
        send_delivery_ids.release(conversation, "cli", arguments)
    return 1 if result.is_error else 0


def send_message(**arguments: Any) -> dict[str, Any]:
    return asyncio.run(_until_terminated(agent_operations.send_message(**arguments)))


async def _until_terminated[T](operation: Coroutine[Any, Any, T]) -> T:
    """途中で止められた起動と追送を取りやめるよう、SIGTERMをSIGINTと同じく取り消しとして渡す。
    Windowsでは、外から止められたプロセスは後始末をできない。 pyfltr: allow-comment(外部制約)
    """
    task = asyncio.current_task()
    assert task is not None
    if sys.platform != "win32" and threading.current_thread() is threading.main_thread():
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    return await operation


async def _perform(
    request: operation_results.OperationRequest, environment: Mapping[str, str]
) -> operation_results.OperationResult:
    # 担当のIDだけで行える操作は、頼んだ会話を決められない端末やスーパーバイザーからも実行する。
    # pyfltr: allow-comment(判断の理由)
    if request.name in {"send_message", "kill", "stop"} and agents_db.is_agent_id(request.arguments.get("session_id")):
        return await agent_operations.perform(request.name, request.arguments)
    return await direct.Operations(_caller(environment)).call(request)


def _load_arguments(args: argparse.Namespace, tool: str) -> dict[str, Any]:
    given = tool_arguments.given(args, tool_arguments.OPERATIONS[tool])
    if tool in _BODY_TOOLS and (source := args.prompt_file or ("-" if given.get("prompt") == "-" else None)) is not None:
        try:
            given["prompt"] = sys.stdin.read() if source == "-" else pathlib.Path(source).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            args.error_parser.error(
                with_next_action(f"--prompt-fileをUTF-8で読めません: {error}", "UTF-8で保存した本文のファイルを指定する")
            )
    written = _json_arguments(args)
    if (broken := tool_arguments.check_text({**written, **given}, tool_arguments.OPERATIONS[tool])) is not None:
        args.error_parser.error(broken)
    if tool == "start_submit":
        identifier = given.pop("request_id", None)
        given = {**({"request_id": identifier} if identifier else {}), **({"arguments": given} if given else {})}
    if not (merged := {**written, **given}):
        args.error_parser.error(with_next_action("引数がない", "`--help`で引数を確かめて指定する"))
    return merged


def _json_arguments(args: argparse.Namespace) -> dict[str, Any]:
    text = args.arguments
    if args.arguments_file is not None:
        try:
            text = args.arguments_file.read_text(encoding="utf-8-sig")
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
