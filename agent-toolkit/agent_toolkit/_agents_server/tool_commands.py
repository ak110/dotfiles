from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import sys
import uuid
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import (
    host_observation,
    managed_interrupt,
    service_forward_delivery,
    service_rpc,
    service_transport,
    shared_roots,
    state,
)
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_types import GenerationEntry
from agent_toolkit._atk import help_text as _help
from agent_toolkit._common import (
    agents_db,
    delegated_session,
    runtime_environment,
    send_delivery_ids,
    service_distribution,
    session_layout,
    status_reader,
)
from agent_toolkit._common.next_action import ActionableError, recover_from_failure, report_failure, with_next_action

TOOLS = {
    "start": "start",
    "start-submit": "start_submit",
    "start-status": "start_status",
    "send-message": "send_message",
    "kill": "kill",
    "stop": "stop",
    "transfer-ownership": "transfer_ownership",
}
# pyfltr: allow-comment startは担当の起動の完了まで応答しないため、応答を待つ上限を長めにとる。
_TIMEOUT_SECONDS = 900.0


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
    send_delivery_id: str | None = None
    send_session_id: str | None = None
    if tool == "send_message":
        raw_sid = arguments.get("session_id")
        if isinstance(raw_sid, str) and raw_sid:
            send_session_id = raw_sid
        raw_did = arguments.get("delivery_id")
        if isinstance(raw_did, str) and raw_did:
            send_delivery_id = raw_did
        else:
            # 呼出元の会話が分かれば、未確定の後の同じ宛先・本文の出し直しへ同じ配送IDを付ける。  # pyfltr: allow-comment
            conversation = delegated_session.current_conversation_session_id(environment)
            reserved = send_delivery_ids.reserve(conversation, arguments, "cli") if conversation else None
            arguments = reserved or {**arguments, "delivery_id": f"cli-{uuid.uuid4().hex}"}
            send_delivery_id = arguments["delivery_id"]
    conversation = delegated_session.current_conversation_session_id(environment)
    if agents_db.is_agent_id(arguments.get("session_id")) and tool in {"send_message", "kill", "stop"}:
        code = _runner_call(tool, arguments)
        if tool == "send_message" and code == 0 and conversation:
            send_delivery_ids.release(conversation, "cli", arguments)
        return code
    if tool == "kill" and (owner := managed_interrupt.target(arguments, environment)) is not None:
        return _interrupt_managed(owner, arguments)
    caller = _caller(environment)
    registry = GenerationRegistry(service_transport.namespace(caller))
    try:
        current = _conversation_generation(registry, caller.environment) or registry.current()
    except ActionableError as error:
        report_failure(str(error), next_action=error.next_action)
        return 4
    if current is None:
        return _report_absent(tool, registry, caller)
    payload = {
        "caller": {
            "environment": dict(caller.environment),
            "cwd": str(caller.cwd),
            "connection_id": None,
            "parent_settings": caller.parent_settings,
            "host_process": caller.host_process,
        },
        "params": {"name": tool, "arguments": arguments},
    }
    try:
        try:
            result = service_rpc.request_sync(
                current, "public_call", payload, timeout=_response_timeout(arguments), mark_unsent=True
            )
        except service_rpc.RequestNotSentError:
            # pyfltr: allow-comment 会話の状態を持つ世代が接続口を閉じていれば、未送信なので受付中の世代へ送り直せる。
            fallback = registry.current()
            if fallback is None or fallback["generation"] == current["generation"]:
                raise
            result = service_rpc.request_sync(
                fallback, "public_call", payload, timeout=_response_timeout(arguments), mark_unsent=True
            )
    except service_rpc.RequestNotSentError as error:
        published = registry.current()
        if error.next_action is None and (published is None or not service_transport.process_alive(published["process"])):
            return _report_absent(tool, registry, caller)
        print(service_rpc.unsent_call(tool, error).message)
        return 1
    except (OSError, EOFError, RuntimeError, TimeoutError) as error:
        if tool == "send_message":
            detail = f"（delivery_id={send_delivery_id}）" if send_delivery_id else ""
            report_failure(
                f"{tool}の成否を確定できません{detail}: {type(error).__name__}: {error}",
                next_action=service_forward_delivery.send_message_uncertain_action(send_delivery_id, send_session_id),
            )
            return 1
        report_failure(
            f"{tool}の成否を確定できません: {type(error).__name__}: {error}",
            next_action="同じ操作を直ちに再発行せず、`atk agents list`と`atk agents show <session_id>`で状態を確かめる",
        )
        return 1
    _print_result(result)
    if tool == "send_message" and not result.get("isError") and conversation:
        send_delivery_ids.release(conversation, "cli", arguments)
    return 1 if result.get("isError") else 0


def _report_absent(tool: str, registry: GenerationRegistry, caller: runtime_environment.CallerContext) -> int:
    report_failure(
        f"管理サービスが起動していないため、{tool}を実行していません。管理領域: {registry.directory}" + _isolation_note(caller),
        next_action=recover_from_failure(
            component="管理サービス",
            evidence=f"管理領域{registry.directory}のgenerations.jsonと世代ごとの<世代>.stderr.log",
            first_step="generations.jsonで受付中の世代とそのプロセスの生存を確かめてください",
            retry=f"管理サービスが受付を再開したら、同じ{tool}を1回だけ実行してください",
        ),
    )
    return 1


def _runner_call(tool: str, arguments: Mapping[str, Any]) -> int:
    """runnerの担当の操作は、管理サービスが動いていなくても行える。  pyfltr: allow-comment

    引数の検査と誤りの本文は、MCPからの呼び出しと同じにする。
    """
    from agent_toolkit._agents_server.mcp_tools import mcp

    result = asyncio.run(mcp.call_local_tool(tool, arguments))
    if result.is_error:
        print("\n".join(item.text for item in result.content if item.type == "text"), file=sys.stderr)
        return 1
    print(json.dumps(result.structured_content, ensure_ascii=False))
    return 0


def _print_result(result: Mapping[str, Any]) -> None:
    for item in result.get("content", []):
        if item.get("type") == "text":
            print(item["text"])


def _interrupt_managed(owner: Mapping[str, Any], arguments: Mapping[str, Any]) -> int:
    payload = {
        "session_id": arguments["session_id"],
        "timeout": arguments.get("timeout", state.DEFAULT_KILL_TIMEOUT),
    }
    try:
        result = service_rpc.request_sync(
            owner, managed_interrupt.OPERATION, payload, timeout=_response_timeout(arguments), mark_unsent=True
        )
    except service_rpc.RequestNotSentError as error:
        print(service_rpc.unsent_call("kill", error).message)
        return 1
    except (OSError, EOFError, RuntimeError, TimeoutError) as error:
        report_failure(
            f"中断の成否を確定できません: {type(error).__name__}: {error}",
            next_action="同じ操作を直ちに再発行せず、`atk agents show <session_id>`で状態を確かめる",
        )
        return 1
    _print_result(result)
    return 1 if result.get("isError") else 0


def _isolation_note(caller: runtime_environment.CallerContext) -> str:
    scope = caller.environment.get(service_distribution.SCOPE_ENV, "")
    if not scope.startswith(service_distribution.DISTRIBUTION_SCOPE_PREFIX):
        return ""
    try:
        shared = GenerationRegistry(service_distribution.normal_namespace(caller)).current()
    except OSError, ValueError, ActionableError:
        shared = None
    reach = (
        "共有の管理サービスも受付中の世代が見つからない"
        if shared is None
        else f"共有の管理サービスへは`{pathlib.Path(shared['root']) / 'scripts' / 'atk'} agents`か"
        "MCPの`agents_server`ツールで送る"
    )
    return (
        f"\n分離した理由: この起動部分の配布物（{scope.removeprefix(service_distribution.DISTRIBUTION_SCOPE_PREFIX)}）"
        f"が公開済みの配布物と一致しないため、分離された管理領域を選んだ。{reach}。"
    )


def _conversation_generation(registry: GenerationRegistry, environment: Mapping[str, str]) -> GenerationEntry | None:
    """呼出元の会話の状態を書いている生存中の世代を返す。  pyfltr: allow-comment

    世代交代の後も、起動中の会話の状態は旧い世代が書き続け、受付中の世代は同じ会話の操作を拒否する。
    MCPの接続を失った会話がCLIで操作を続けられるよう、会話の状態を持つ世代へ送る。
    """
    identity = shared_roots.resolve_status_owner_identity(environment, registry.directory.parent.parent)
    if identity is None:
        return None
    path = session_layout.status_directory(identity.root_session_id, registry.directory.parent.parent) / identity.file_name
    try:
        payload = status_reader.read_payload(path)
    except OSError, UnicodeError, ValueError:
        return None
    writer = payload.get("writer_process")
    if not isinstance(writer, dict) or not status_reader.heartbeat_is_current(payload, status_reader.heartbeat_cutoff()):
        return None
    pid = writer.get("pid")
    for entry in registry.generations().values():
        process = entry.get("process")
        if isinstance(process, str) and process.split(":", 1)[0] == str(pid) and service_transport.process_alive(process):
            return entry
    return None


def _response_timeout(arguments: Mapping[str, Any]) -> float:
    requested = arguments.get("timeout")
    if isinstance(requested, (int, float)) and not isinstance(requested, bool):
        return max(_TIMEOUT_SECONDS, float(requested) + 60)
    return _TIMEOUT_SECONDS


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
    """MCPの転送プロセスと同じく、実行中の配布物を呼出元の配布物として管理領域を決める。  pyfltr: allow-comment"""
    root = pathlib.Path(__file__).resolve().parents[2]
    host, settings = host_observation.observe_host(os.getpid())
    caller = runtime_environment.CallerContext(
        {**environment, delegated_session.CALLER_PLUGIN_ROOT_ENV: str(root)},
        pathlib.Path.cwd(),
        parent_settings=settings,
        host_process=dict(host) if host is not None else None,
    )
    return service_transport.plugin_caller(caller, root)


def _tool_definition(tool: str) -> dict[str, Any]:
    from agent_toolkit._agents_server.mcp_tools import mcp

    definition = next(item for item in asyncio.run(mcp.list_tools()) if item.name == tool)
    return definition.model_dump(by_alias=True, exclude_none=True)
