"""認証済みの世代間接続で、1回の内部操作とその確定結果を交換する。"""

from __future__ import annotations

import contextlib
import json
import pathlib
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from agent_toolkit._agents_server import service_transport, service_types, service_wire
from agent_toolkit._common import delivery_class
from agent_toolkit._common.next_action import ActionableError
lazy from agent_toolkit._agents_server.session_errors import DelegateBackendError

if TYPE_CHECKING:
    from mcp.types import CallToolRequestParams


class RequestNotSentError(OSError):
    def __init__(self, reason: str, *, next_action: str | None = None) -> None:
        super().__init__(reason)
        self.next_action = next_action


class HandoverDeferred(RuntimeError):
    """旧世代の引き継ぎ準備が成立せず、受付を移さないまま公開を見送ったことを示す。  pyfltr: allow-comment

    旧世代は受付と書き込みの所有を保つ。呼出元は現行の受付先へ接続を続け、後で公開を再試行できる。
    """

    def __init__(
        self, reason: str, *, next_action: str | None = None, abort_acknowledged_for: tuple[str, str] | None = None
    ) -> None:
        super().__init__(reason)
        self.next_action = next_action
        self.abort_acknowledged_for = abort_acknowledged_for

    @property
    def abort_acknowledged(self) -> bool:
        return self.abort_acknowledged_for is not None


def scope_mismatch(caller_directory: pathlib.Path, owner_directory: pathlib.Path) -> RequestNotSentError:
    return RequestNotSentError(
        f"異なる管理領域への転送はできません。呼出元の管理領域: {caller_directory}。所有側の管理領域: {owner_directory}。",
        next_action=(
            "宛先を起動したオーケストレーターの配布物と管理領域を確認し、同じ領域へ再接続する。"
            "Claude Codeでは対話版のmodツール `mcp__agent-toolkit__reconnect_mcp` があれば自分でagents_serverのMCPを再接続し、"
            "なければユーザーに `/mcp` を案内する。Codexでは会話を終了して`codex resume`で再開する。"
            "Windowsでは通常起動と昇格起動をそろえる"
        ),
    )


def unsent_call(tool: str, error: RequestNotSentError) -> ActionableError:
    prefix = {"send_message": "追送は未配送です: ", "kill": "停止は未実行です: ", "stop": "破棄は未実行です: "}.get(tool, "")
    reason = f"{prefix}{error}"
    unsent = ActionableError(
        reason, next_action=error.next_action or "接続先の状態を確認し、通信が復旧してから同じ操作を実行する"
    )
    # pyfltr: allow-comment CLIはこの拒否文をそのまま出すため、区分の行もここで載せる。
    return delivery_class.annotate(delivery_class.mark(unsent, delivery_class.RESENDABLE)) if tool == "send_message" else unsent


def _result(response: service_wire.RpcReply) -> Any:
    if "error" in response:
        if response.get("category") == "not_sent":
            raise RequestNotSentError(response["error"], next_action=response.get("next_action"))
        if response.get("category") == "handover_deferred":
            identity = response.get("abort_acknowledged_for")
            acknowledged_for = (
                (identity[0], identity[1])
                if response.get("abort_acknowledged") is True
                and isinstance(identity, list)
                and len(identity) == 2
                and all(isinstance(value, str) and value for value in identity)
                else None
            )
            raise HandoverDeferred(
                response["error"],
                next_action=response.get("next_action"),
                abort_acknowledged_for=acknowledged_for,
            )
        kind = DelegateBackendError if response.get("category") == "backend" else RuntimeError
        raise kind(response["error"])
    return response["result"]


def request_sync(
    target: Mapping[str, Any], operation: str, arguments: dict[str, Any], *, timeout: float = 270, mark_unsent: bool = False
) -> Any:
    """同期の登録処理を現行writerへ渡し、応答喪失後の変更を再送しない。"""
    with contextlib.ExitStack() as stack:
        peer = _connected(stack, target, mark_unsent)
        service_transport.send(peer, service_wire.rpc_request(operation, arguments))
        if not peer.poll(timeout):
            raise TimeoutError(f"管理サービスの内部操作が未確定: {operation}")
        response = cast("service_wire.RpcReply", service_transport.receive(peer))
    return _result(response)


def _connected(stack: contextlib.ExitStack[Any], target: Mapping[str, Any], mark_unsent: bool) -> Any:
    """接続する。`mark_unsent`なら、接続できず要求を送っていないことを例外の型で示す。  pyfltr: allow-comment"""
    try:
        return stack.enter_context(service_transport.connect(target["endpoint"], target["process"]))
    except (OSError, EOFError, RuntimeError) as error:
        if not mark_unsent:
            raise
        raise RequestNotSentError(f"{type(error).__name__}: {error}") from error


async def request(
    target: Mapping[str, Any], operation: str, arguments: dict[str, Any], *, timeout: float = 270, mark_unsent: bool = False
) -> Any:
    with contextlib.ExitStack() as stack:
        peer = _connected(stack, target, mark_unsent)
        async with service_transport.AsyncPeer(peer) as owned:
            await owned.call(service_transport.send, service_wire.rpc_request(operation, arguments))

            def receive(connection) -> service_wire.RpcReply:
                if not connection.poll(timeout):
                    raise TimeoutError(f"管理サービスの内部操作が未確定: {operation}")
                return cast("service_wire.RpcReply", service_transport.receive(connection))

            response = await owned.call(receive)
    return _result(response)


async def forward_tool_call(target: Mapping[str, Any], operation: str, params: CallToolRequestParams, arguments: dict) -> Any:
    mutation = params.name in {"send_message", "kill"} or operation == "recover_owner"
    try:
        return await request(
            target,
            operation,
            {**arguments, "params": params.model_dump(by_alias=True, exclude_none=True)},
            mark_unsent=mutation,
        )
    except RequestNotSentError as error:
        if not mutation and error.next_action is None:
            raise
        raise unsent_call(params.name, error) from error
    except (OSError, EOFError, RuntimeError) as error:
        if not mutation:
            raise
        recovering_owner = operation == "recover_owner"
        sending = not recovering_owner and params.name == "send_message"
        status = "所有元での操作の成否" if recovering_owner else "追送の配送成否" if sending else "停止の成否"
        raise ActionableError(
            f"{status}は未確定です: {type(error).__name__}: {error}",
            next_action=delivery_class.UNCONFIRMED_REPLY_NEXT_ACTION
            if sending
            else "同じ操作を再送せず、`show`で成否を確かめる",
        ) from error


def discovery(directory: pathlib.Path, generation: str) -> service_types.ReadyTarget:
    """元世代の接続記録を読む。requestの認証で、実際の相手が記録の世代と一致するか確かめる。"""
    return json.loads((directory / f"{generation}.json").read_text(encoding="utf-8"))
