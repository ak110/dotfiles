from __future__ import annotations

import contextlib
import dataclasses
import pathlib
import time
import uuid
from collections.abc import Generator, Iterable
from typing import Any

from agent_toolkit._agents_server import service_transport
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import delegated_session, process_loop_migration, runtime_environment, service_distribution
from agent_toolkit._common.next_action import with_next_action

# pyfltr: allow-comment 転送側は依存の無いPythonで動くため、MCP SDKの値を写して持つ。
PROTOCOL_VERSION = "2026-07-28"
PROTOCOL_VERSION_META_KEY = "io.modelcontextprotocol/protocolVersion"
_SETUP_SECONDS = 30
_RESPONSE_SECONDS = 300


class NotSent(RuntimeError):
    pass


class OutcomeUnknown(RuntimeError):
    pass


def _receive(peer: Any, identifier: str | int, *, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while peer.poll(max(0.0, deadline - time.monotonic())):
        packet = service_transport.receive(peer)
        if packet.get("kind") == "redirect":
            raise ConnectionError("旧領域のMCP受付が切り替わった")
        if packet.get("id") == identifier and "method" not in packet:
            return packet
        if deadline <= time.monotonic():
            break
    raise TimeoutError("旧領域のMCPが応答しない")


@contextlib.contextmanager
def _connection(caller: runtime_environment.CallerContext, *, handshake: bool = True) -> Generator[Any]:
    namespace = service_distribution.normal_namespace(caller)
    if caller.environment.get(service_distribution.SCOPE_ENV):
        raise PermissionError("隔離領域からは旧レーンに接続できない")
    target = GenerationRegistry(namespace).current()
    if target is None:
        raise FileNotFoundError("旧領域に稼働中の通常MCP受付がない")
    root = pathlib.Path(target["root"])
    environment = {**caller.environment, delegated_session.CALLER_PLUGIN_ROOT_ENV: str(root)}
    environment.pop(service_distribution.UPDATE_ENV, None)
    legacy = dataclasses.replace(caller, environment=environment, connection_id="migration-" + uuid.uuid4().hex)
    if service_transport.namespace(legacy).resolve() != namespace.resolve():
        raise PermissionError("旧領域の正規配布物を確かめられない")
    with service_transport.connect(target["endpoint"], target["process"]) as peer:
        service_transport.send(
            peer,
            {
                "environment": dict(legacy.environment),
                "cwd": str(legacy.cwd),
                "connection_id": legacy.connection_id,
                "parent_settings": legacy.parent_settings,
                "forwarder_protocol": 1,
            },
        )
        if not peer.poll(_SETUP_SECONDS) or service_transport.receive(peer) != {"ready": True, "protocol": 1}:
            raise ConnectionError("旧領域の通常MCP接続を確立できない")
        if handshake:
            _initialize(peer)
        yield peer


def _initialize(peer: Any) -> None:
    identifier = "migration-initialize-" + uuid.uuid4().hex
    service_transport.send(
        peer,
        {
            "jsonrpc": "2.0",
            "id": identifier,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "agent-toolkit process-loop", "version": "1"},
            },
        },
    )
    if "result" not in _receive(peer, identifier, timeout=_SETUP_SECONDS):
        raise ConnectionError("旧領域のMCP初期化に失敗した")
    service_transport.send(peer, {"jsonrpc": "2.0", "method": "notifications/initialized"})


def request(caller: runtime_environment.CallerContext, message: dict) -> dict:
    params = message.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    # pyfltr: allow-comment 移転用の制御要求より先にinitializeを送ると、その接続がハンドシェイク方式に固定される。
    handshake = not (isinstance(meta, dict) and PROTOCOL_VERSION_META_KEY in meta)
    sending = False
    try:
        with _connection(caller, handshake=handshake) as peer:
            sending = True
            service_transport.send(peer, message)
            return _receive(peer, message["id"], timeout=_RESPONSE_SECONDS)
    except (EOFError, OSError, ValueError, RuntimeError) as error:
        if sending:
            raise OutcomeUnknown("旧領域での操作の成否を確定できない。再送せず、状態と既存記録を確かめる") from error
        raise NotSent("旧領域の通常MCPへ接続できず、操作は未実行") from error


def not_sent_response(identifier: str | int, reason: str) -> dict:
    return _error(identifier, reason, "旧領域の通常接続と所有を確認し、復旧後に同じ操作を実行する")


def _error(identifier: str | int, reason: str, action: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": identifier,
        "error": {"code": -32000, "message": with_next_action(reason, action), "data": {"next_action": action}},
    }


def reply(caller: runtime_environment.CallerContext, message: dict) -> dict:
    try:
        return request(caller, message)
    except NotSent as error:
        return not_sent_response(message["id"], str(error))
    except OutcomeUnknown as error:
        return _error(message["id"], str(error), "同じ操作を再送せず、対象の状態と旧領域の記録を確認する")


def inspect_lanes(caller: runtime_environment.CallerContext, candidates: Iterable[str]) -> tuple[str, ...]:
    candidates = tuple(candidates)
    if not candidates:
        return ()
    accepted = []
    try:
        with _connection(caller) as peer:
            for lane in candidates:
                identifier = "migration-show-" + uuid.uuid4().hex
                service_transport.send(
                    peer,
                    {
                        "jsonrpc": "2.0",
                        "id": identifier,
                        "method": "tools/call",
                        "params": {"name": "show", "arguments": {"session_id": lane}},
                    },
                )
                response = _receive(peer, identifier, timeout=_SETUP_SECONDS)
                result = response.get("result")
                details = result.get("structuredContent") if isinstance(result, dict) and not result.get("isError") else None
                if isinstance(details, dict) and details.get("session_id") == lane:
                    accepted.append(lane)
    except (EOFError, OSError, ValueError, RuntimeError) as error:
        raise process_loop_migration.LegacyInspectionError("旧領域の通常MCPでレーンの所属を確認できない") from error
    return tuple(accepted)
