from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

type Request = Callable[[str, dict[str, Any]], Awaitable[Any]]

_RELOAD_SETTLE_SECONDS = 5
_STARTUP_STATUS = "mcpServer/startupStatus/updated"
MCP_NOTIFICATIONS = frozenset({_STARTUP_STATUS, "item/completed", "thread/closed"})


def _event(message: dict[str, Any]) -> tuple[str, str, bool] | None:
    params = message.get("params")
    if not isinstance(params, dict) or not isinstance(thread := params.get("threadId"), str) or not thread:
        return None
    if message.get("method") == _STARTUP_STATUS:
        status, server = params.get("status"), params.get("name")
        if params.get("failureReason") is not None:
            return None
    elif message.get("method") == "item/completed":
        item = params.get("item")
        if not isinstance(item, dict) or item.get("type") != "mcpToolCall":
            return None
        status, server = item.get("status"), item.get("server")
    else:
        return None
    if status not in ("failed", "ready", "completed") or not isinstance(server, str) or not server:
        return None
    return thread, server, status == "failed"


async def server_status(request: Request, thread: str, server: str) -> dict[str, Any]:
    """会話とサーバー名を指定して1つのMCPの状態を返す。  pyfltr: allow-comment

    Codex 0.170は`serverName`を省くと設定済みの全MCPを、`threadId`を省くと指定したMCPを新しく起動して破棄する。
    省いていた間は会話の開始・resume・daemon復旧のたびに全MCPが余分に起動した（2026-11-19、sthenoのCodexのログで観測）。
    """
    response = await request("mcpServerStatus/list", {"threadId": thread, "serverName": server})
    data = response.get("data") if isinstance(response, dict) else None
    if not isinstance(data, list):
        return {}
    matches = [entry for entry in data if isinstance(entry, dict) and entry.get("name") == server]
    return matches[0] if len(matches) == 1 else {}


class McpRecovery:
    def __init__(self) -> None:
        self._pending: set[tuple[str, str]] = set()
        self._attempted: set[tuple[str, str]] = set()
        self._reload_lock = asyncio.Lock()
        self._reload_until = 0.0

    def observe(self, message: dict[str, Any]) -> tuple[str, str] | None:
        if message.get("method") == "thread/closed":
            params = message.get("params")
            if isinstance(params, dict):
                thread = params.get("threadId")
                self._attempted.difference_update({key for key in self._attempted if key[0] == thread})
        if (event := _event(message)) is None:
            return None
        thread, server, failed = event
        key = thread, server
        if not failed:
            self._attempted.discard(key)
            return None
        return key if key not in self._attempted and key not in self._pending else None

    async def queue_reload(self, request: Request, thread: str, server: str) -> dict[str, Any] | None:
        key = thread, server
        if key in self._pending or key in self._attempted:
            return None
        self._pending.add(key)
        try:
            async with asyncio.timeout(_RELOAD_SETTLE_SECONDS), self._reload_lock:
                status = await server_status(request, thread, server)
                if status.get("runtimeStatus") != "failed" or status.get("authStatus") == "notLoggedIn":
                    return None
                now = asyncio.get_running_loop().time()
                if now < self._reload_until:
                    return status
                self._attempted.add(key)
                # App Serverは全体の更新を予約する。未反映の間に届いた別対象の失敗で重ねて予約しない。 pyfltr: allow-comment
                self._reload_until = now + _RELOAD_SETTLE_SECONDS
                await request("config/mcpServer/reload", {})
                return await server_status(request, thread, server)
        finally:
            self._pending.discard(key)
