"""実readerとメモリー内のApp Serverで、Codexのturnを管理サービスの受信処理ごと駆動する組み立て。

RPC標本はhttps://learn.chatgpt.com/docs/app-server（2026-11-05取得）による。 pyfltr: allow-comment
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from asyncio.subprocess import Process
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path
from types import FunctionType, SimpleNamespace
from typing import Any, cast

import pytest

from agent_toolkit._agents_server import codex, codex_clients, manager, service_io
from agent_toolkit._agents_server.service_resources import ResourceBroker
from agent_toolkit._common import codex_fast_mode
from agent_toolkit._testing.agents_server_support import install_backend

# pylint: disable=protected-access


class MemoryAppServer(codex.JsonRpcProcess):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.stream = asyncio.StreamReader()
        self.turn_count = 0
        self.weekly_usage: Any = 10
        self.weekly_resets_at = 1900000000
        # Noneは在庫を応答に含めない。数値は在庫数で、消費はbackendと同じ結果を返す。 pyfltr: allow-comment
        self.reset_credits: int | None = None
        self.redeemed: set[str] = set()
        self.plan_type = "promax"
        self.silent: set[str] = set()
        self.thread_id = "memory-thread"
        self.close_release: asyncio.Event | None = None
        self.stopped = False

    async def start(self) -> None:
        self.process = cast(Process, SimpleNamespace(stdin=object(), stdout=self.stream, pid=None))
        self._reader_task = asyncio.create_task(self._read_stdout())

    async def _send(
        self, message: dict[str, Any], *, before_send: Callable[[], contextlib.AbstractContextManager[None]] | None = None
    ) -> None:
        method = message.get("method")
        if not isinstance(method, str):
            return
        params = message.get("params", {})
        with before_send() if before_send is not None else contextlib.nullcontext():
            self.requests.append((method, params))
        if method in self.silent:
            return
        if method in {"thread/start", "thread/resume"}:
            result: dict[str, Any] = {"thread": {"id": self.thread_id}, "modelProvider": "openai"}
        elif method == "config/read":
            result = {"config": {"model_provider": "openai"}}
        elif method == "turn/start":
            self.turn_count += 1
            result = {"turn": {"id": f"turn-{self.turn_count}"}}
        elif method == "turn/steer":
            result = {"turnId": params["expectedTurnId"]}
        elif method == "account/read":
            result = {"account": {"type": "chatgpt", "email": "example@example.invalid", "planType": self.plan_type}}
        elif method == "account/rateLimits/read":
            result = {
                "rateLimits": {
                    "limitId": "codex",
                    "planType": self.plan_type,
                    "primary": {"usedPercent": 1, "windowDurationMins": 300, "resetsAt": 1899990000},
                    "secondary": {
                        "usedPercent": self.weekly_usage,
                        "windowDurationMins": 10080,
                        "resetsAt": self.weekly_resets_at,
                    },
                }
            }
            if self.reset_credits is not None:
                result["rateLimitResetCredits"] = {"availableCount": self.reset_credits}
        elif method == "account/rateLimitResetCredit/consume":
            result = {"outcome": self.consume_reset(params["idempotencyKey"])}
        elif method == "thread/unsubscribe":
            result = {"status": "notLoaded"}
        else:
            result = {}
        self.stream.feed_data((json.dumps({"id": message["id"], "result": result}) + "\n").encode())
        if method == "turn/start":
            self.emit("turn/started", {"threadId": self.thread_id, "turn": {"id": f"turn-{self.turn_count}"}})
        elif method == "turn/interrupt":
            turn = {"id": params["turnId"], "status": "interrupted", "error": None, "items": []}
            self.emit("turn/completed", {"threadId": params["threadId"], "turn": turn})

    def consume_reset(self, key: str) -> str:
        if key in self.redeemed:
            return "alreadyRedeemed"
        if self.weekly_usage < 100:
            return "nothingToReset"
        if not self.reset_credits:
            return "noCredit"
        self.reset_credits -= 1
        self.redeemed.add(key)
        self.weekly_usage = 0
        self.weekly_resets_at += 7 * 86400
        return "reset"

    def emit(self, method: str, params: dict[str, Any]) -> None:
        self.stream.feed_data((json.dumps({"method": method, "params": params}) + "\n").encode())

    async def close(self) -> list[str]:
        self._closed = True
        if self.close_release is not None:
            await self.close_release.wait()
        if self._reader_task is not None and self._reader_task is not asyncio.current_task():
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
        self.process = None
        self.stopped = True
        return []


@contextlib.asynccontextmanager
async def environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[tuple[manager.AgentsServerManager, codex.AppServerManager, list[MemoryAppServer]]]:
    monkeypatch.setattr(codex_fast_mode, "_FREE_FAST_MODE_PERIODS", ())
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_CODEX_USAGE_LIMIT_WAIT", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    clients: list[MemoryAppServer] = []

    def client_factory(*args: Any, **kwargs: Any) -> MemoryAppServer:
        client = MemoryAppServer(*args, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(codex_clients, "JsonRpcProcess", client_factory)
    async with manager.AgentsServerManager(None) as owner, codex.AppServerManager(owner.sessions, owner._condition) as backend:
        install_backend(owner, "codex", backend)
        yield owner, backend, clients


async def no_save() -> None:
    pass


@contextlib.asynccontextmanager
async def service_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, save: Callable[[], Awaitable[None]]
) -> AsyncGenerator[tuple[manager.AgentsServerManager, codex.AppServerManager, list[MemoryAppServer]]]:
    runtime = service_io.Runtime("G1", {"generation": "G1", "process": "local"}, ResourceBroker("G1"), save)
    with service_io.bind(runtime):
        async with environment(tmp_path, monkeypatch) as bound:
            yield bound


async def until(backend: codex.AppServerManager, predicate: Callable[[], bool]) -> None:
    try:
        async with backend._condition:
            await asyncio.wait_for(backend._condition.wait_for(predicate), timeout=5)
    except TimeoutError as error:
        observed = []
        for session in backend.sessions.values():
            client = backend._owned_client(session)
            observed.append(
                {
                    "status": session.status,
                    "awaiting_auto_resume": session.awaiting_auto_resume,
                    "turn_completed": session.turn_completed,
                    "result_available": session.result_available,
                    "requests": [name for name, _ in client.requests] if isinstance(client, MemoryAppServer) else [],
                }
            )
        expected = predicate.__code__.co_names if isinstance(predicate, FunctionType) else type(predicate).__name__
        raise AssertionError(f"待機条件 {expected} に未到達。観測: {observed}") from error
