"""認証済みの世代間接続で、1回の内部操作とその確定結果を交換する。"""

from __future__ import annotations

import contextlib
import json
import pathlib
from collections.abc import Mapping
from typing import Any, Literal, TypedDict, cast

from agent_toolkit._agents_server import service_transport, service_types
from agent_toolkit._common import delivery_class
from agent_toolkit._common.next_action import ActionableError
lazy from agent_toolkit._agents_server.session_errors import DelegateBackendError


class RpcReply(TypedDict, total=False):
    result: Any
    error: str
    category: Literal["not_sent", "backend"]
    next_action: str | None


class RequestNotSentError(OSError):
    def __init__(self, reason: str, *, next_action: str | None = None) -> None:
        super().__init__(reason)
        self.next_action = next_action


def unsent_call(tool: str, error: RequestNotSentError) -> ActionableError:
    prefix = {"send_message": "追送は未配送です: ", "kill": "停止は未実行です: ", "stop": "破棄は未実行です: "}.get(tool, "")
    reason = f"{prefix}{error}"
    unsent = ActionableError(
        reason, next_action=error.next_action or "接続先の状態を確認し、通信が復旧してから同じ操作を実行する"
    )
    # pyfltr: allow-comment CLIはこの拒否文をそのまま出すため、区分の行もここで載せる。
    return delivery_class.annotate(delivery_class.mark(unsent, delivery_class.RESENDABLE)) if tool == "send_message" else unsent


def _result(response: RpcReply) -> Any:
    if "error" in response:
        if response.get("category") == "not_sent":
            raise RequestNotSentError(response["error"], next_action=response.get("next_action"))
        kind = DelegateBackendError if response.get("category") == "backend" else RuntimeError
        raise kind(response["error"])
    return response["result"]


def request_sync(target: Mapping[str, Any], operation: str, arguments: dict[str, Any], *, timeout: float = 270) -> Any:
    """同期の登録処理を現行writerへ渡し、応答喪失後の変更を再送しない。"""
    with service_transport.connect(target["endpoint"], target["process"]) as peer:
        service_transport.send(peer, {"kind": "rpc", "operation": operation, "arguments": arguments})
        if not peer.poll(timeout):
            raise TimeoutError(f"管理サービスの内部操作が未確定: {operation}")
        response = cast("RpcReply", service_transport.receive(peer))
    return _result(response)


async def request(
    target: Mapping[str, Any], operation: str, arguments: dict[str, Any], *, timeout: float = 270, mark_unsent: bool = False
) -> Any:
    with contextlib.ExitStack() as stack:
        try:
            peer = stack.enter_context(service_transport.connect(target["endpoint"], target["process"]))
        except (OSError, EOFError, RuntimeError) as error:
            if not mark_unsent:
                raise
            raise RequestNotSentError(f"{type(error).__name__}: {error}") from error
        async with service_transport.AsyncPeer(peer) as owned:
            await owned.call(service_transport.send, {"kind": "rpc", "operation": operation, "arguments": arguments})

            def receive(connection) -> RpcReply:
                if not connection.poll(timeout):
                    raise TimeoutError(f"管理サービスの内部操作が未確定: {operation}")
                return cast("RpcReply", service_transport.receive(connection))

            response = await owned.call(receive)
    return _result(response)


def discovery(directory: pathlib.Path, generation: str) -> service_types.ReadyTarget:
    """元世代の接続記録を読む。requestの認証で、実際の相手が記録の世代と一致するか確かめる。"""
    return json.loads((directory / f"{generation}.json").read_text(encoding="utf-8"))
