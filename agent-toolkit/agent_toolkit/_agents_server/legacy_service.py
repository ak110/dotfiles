"""更新の前から動いている管理サービスへ、1回の操作を渡す。  pyfltr: allow-comment

この版は管理サービスを起動しない。古い版の管理サービスは、持っている担当が終わるまで残り、その担当の操作だけを受ける。
"""

from __future__ import annotations

import dataclasses
import pathlib
from collections.abc import Mapping, Sequence
from typing import Any

from agent_toolkit._agents_server import service_owner_lookup, service_rpc, service_transport
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_types import GenerationTarget
from agent_toolkit._common import renamed_fields, runtime_environment, service_distribution, session_launchers, session_registry
from agent_toolkit._common.next_action import ActionableError

RESPONSE_SECONDS = 900.0
"""古い側での担当の起動は、終わるまで応答しない。  pyfltr: allow-comment"""


def _caller(caller: runtime_environment.CallerContext) -> runtime_environment.CallerContext:
    # 値がないと、受け取った古い版が配布物を照合して隔離した領域を選ぶため、通常の領域を明示する。  # pyfltr: allow-comment
    environment = dict(caller.environment)
    environment.setdefault(service_distribution.SCOPE_ENV, service_distribution.NORMAL_SCOPE)
    return dataclasses.replace(caller, environment=environment)


def directory(caller: runtime_environment.CallerContext) -> pathlib.Path:
    return service_transport.namespace(_caller(caller))


def targets(caller: runtime_environment.CallerContext, session_id: object) -> list[GenerationTarget]:
    """操作を渡す古い管理サービスを、担当を持つもの、受付先の順に返す。動いているものがなければ空。  pyfltr: allow-comment

    更新の直後は世代が2つ残ることがあり、受付先は、ほかの世代が状態を書いている会話の操作を断る。
    """
    found: list[GenerationTarget] = []
    area = directory(caller)
    if session_launchers.valid_launcher(session_id):
        instance = session_registry.resolve(str(session_id)).server_instance
        if instance is not None and (owner := service_owner_lookup.lookup(area, instance)) is not None:
            found.append(owner)
    try:
        if (current := GenerationRegistry(area).current()) is not None:
            found.append(current)
    except OSError, ValueError, ActionableError:
        pass
    unique = {target["process"]: target for target in reversed(found)}
    return [target for target in reversed(unique.values()) if service_transport.process_alive(target["process"])]


def _with_former_input_names(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
    """入力の項目を改名前の名前へ戻す。ここで渡す相手は必ず改名の前の版で、新しい名前を拒否する。  pyfltr: allow-comment"""
    if not isinstance(params := arguments.get("extra_params"), Mapping):
        return arguments
    former = renamed_fields.with_accepted_names(params, renamed_fields.CURRENT_NAMES)
    return {**arguments, "extra_params": former}


def call(
    caller: runtime_environment.CallerContext,
    found: Sequence[GenerationTarget],
    tool: str,
    arguments: Mapping[str, Any],
) -> dict[str, Any]:
    """ツールの応答をそのまま返す。どこへも送れなかった時と、成否が分からない時は例外を送出する。  pyfltr: allow-comment"""
    selected = _caller(caller)
    arguments = _with_former_input_names(arguments)
    requested = arguments.get("timeout")
    numeric = isinstance(requested, (int, float)) and not isinstance(requested, bool)
    timeout = max(RESPONSE_SECONDS, float(requested) + 60) if numeric else RESPONSE_SECONDS
    payload = {
        "caller": {
            "environment": dict(selected.environment),
            "cwd": str(selected.cwd),
            "connection_id": None,
            "parent_settings": selected.parent_settings,
            "host_process": selected.host_process,
        },
        "params": {"name": tool, "arguments": dict(arguments)},
    }
    for target in found[:-1]:
        try:
            return service_rpc.request_sync(target, "public_call", payload, timeout=timeout)
        except service_rpc.RequestNotSentError:
            continue
    return service_rpc.request_sync(found[-1], "public_call", payload, timeout=timeout)
