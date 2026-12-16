"""管理サービスと転送・接続プロセスの間、および資源のイベント列で交わすメッセージの種類と形を定義する。  pyfltr: allow-comment

発行側と消費側はこのモジュールの定数・型・生成関数を参照し、種類名の文字列を直接書かない。
このモジュールの名前で検索すれば、各種類の発行箇所と消費箇所を列挙できる。
形は既存の世代と互換に保つ（旧世代の転送・管理サービスと同じ形式で通信するため）。
形を変えるときは、世代交代の手順（`service-update-interleavings`）と合わせて判断する。

制御メッセージ（`service_transport.send`）の分類:

- 接続の申込み（依頼、転送→管理サービス）: `hello`が作る`Hello`。管理サービスは受領した形を`Hello`として読む。応答は`READY`。
- 内部操作（依頼、`kind="rpc"`）: `rpc_request`。応答は`RpcReply`（`result`か`error`）。1接続に1往復。
- 接続切替（依頼、`kind="redirect"`、管理サービス→転送）: `redirect`。応答は`REDIRECT_ACK`（`kind="redirect_ack"`）。
- MCPのJSON-RPCメッセージは`mcp.types.JSONRPCMessage`が定義し、本モジュールの対象外とする。

資源のイベント列（`ResourceBroker.emit`）の分類。いずれも発生通知で、発行者は消費者を知らない:

- Codex App Server（`CodexEvent`、`kind`で分岐）: `notification`（App Serverの通知）、
  `server_request`（App Serverからの依頼が届いた事実）、`failure`（読取の失敗）。
  `server_request`は依頼を中身に運ぶが、依頼と応答の組はApp ServerのJSON-RPCが持ち、応答は資源の操作で返すため、
  この経路では到着の通知として扱い、種類を分けない。
  `sent`（要求の送出）は2026-11-22の変更より前の世代だけが発行し、現行の消費側は受理だけを残す。
- Claude SDK（`ClaudeEvent`、鍵で分岐）: `message`（受信したメッセージ）、`end`（受信の終了）、
  `error`（受信の失敗）。Codexと形が違うのは既存の形式を保つためで、資源ごとに消費者が分かれるため混ざらない。
"""

from __future__ import annotations

from typing import Any, Final, Literal, NotRequired, TypedDict

RPC: Final = "rpc"
REDIRECT: Final = "redirect"
REDIRECT_ACK_KIND: Final = "redirect_ack"
FORWARDER_PROTOCOL: Final = 1


class Hello(TypedDict):
    environment: dict[str, str]
    cwd: str
    connection_id: str | None
    parent_settings: str | None
    forwarder_protocol: int


READY: dict[str, Any] = {"ready": True, "protocol": 1}


class RpcRequest(TypedDict):
    kind: Literal["rpc"]
    operation: str
    arguments: dict[str, Any]


class RpcReply(TypedDict, total=False):
    result: Any
    error: str
    category: Literal["not_sent", "handover_deferred", "backend"]
    next_action: str | None
    abort_acknowledged: bool
    abort_acknowledged_for: list[str]


class Redirect(TypedDict):
    kind: Literal["redirect"]
    target: dict[str, Any]


REDIRECT_ACK: dict[str, Any] = {"kind": REDIRECT_ACK_KIND}


def hello(environment: dict[str, str], cwd: str, connection_id: str | None, parent_settings: str | None) -> Hello:
    return {
        "environment": environment,
        "cwd": cwd,
        "connection_id": connection_id,
        "parent_settings": parent_settings,
        "forwarder_protocol": FORWARDER_PROTOCOL,
    }


def rpc_request(operation: str, arguments: dict[str, Any]) -> RpcRequest:
    return {"kind": RPC, "operation": operation, "arguments": arguments}


def redirect(target: dict[str, Any]) -> Redirect:
    return {"kind": REDIRECT, "target": target}


def kind(message: dict[str, Any]) -> str | None:
    value = message.get("kind")
    return value if isinstance(value, str) else None


CODEX_NOTIFICATION: Final = "notification"
CODEX_SERVER_REQUEST: Final = "server_request"
CODEX_FAILURE: Final = "failure"
CODEX_SENT: Final = "sent"


type CodexKind = Literal["notification", "server_request", "failure", "sent"]


class CodexEvent(TypedDict):
    kind: CodexKind
    value: Any
    quota_position: NotRequired[Any]


def codex_event(event_kind: CodexKind, value: Any, quota_position: Any = None) -> CodexEvent:
    event: CodexEvent = {"kind": event_kind, "value": value}
    if quota_position is not None:
        event["quota_position"] = quota_position
    return event


class ClaudeEvent(TypedDict, total=False):
    message: Any
    end: Literal[True]
    error: str
    backend_error: bool


def claude_message(message: Any) -> ClaudeEvent:
    return {"message": message}


CLAUDE_END: ClaudeEvent = {"end": True}


def claude_error(error: str, *, backend_error: bool) -> ClaudeEvent:
    return {"error": error, "backend_error": backend_error}
