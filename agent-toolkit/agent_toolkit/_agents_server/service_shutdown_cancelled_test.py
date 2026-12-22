import asyncio
import os
import pathlib
from typing import Any

import anyio
import pytest
from mcp.types import CallToolResult, TextContent

from agent_toolkit._agents_server import service, service_transport
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_shutdown_order_test import _initialize_mcp
from agent_toolkit._testing import service_ready


@pytest.mark.asyncio
async def test_shutdown_waits_for_cleanup_and_other_answers_but_not_for_cancelled_request(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """接続を開いたまま取り消した要求は、後始末が終われば終了を待たせず、別の要求の応答は待つ。  pyfltr: allow-comment

    SDKは取り消された要求に応答を送らないため、応答の送信だけで応答待ちを外すと、終了のたびに猶予が過ぎるまで待つ。
    """
    monkeypatch.setattr(service, "_SHUTDOWN_GRACE_SECONDS", 3600.0)
    entered, cleanup, answer = asyncio.Queue[str](), asyncio.Event(), asyncio.Event()

    async def call_tool(_self: ServiceCoordinator, _context: Any, params: Any) -> CallToolResult:
        entered.put_nowait(params.name)
        try:
            await answer.wait()
        except asyncio.CancelledError:
            entered.put_nowait("取り消し")
            with anyio.CancelScope(shield=True):
                await cleanup.wait()
            raise
        return CallToolResult(content=[TextContent(type="text", text=params.name)])

    monkeypatch.setattr(ServiceCoordinator, "call_tool", call_tool)
    directory = tmp_path / "state" / "services" / "agents-server"
    GenerationRegistry(directory).reserve("G1", tmp_path, "1.0.0")
    shutdown, force_stop = asyncio.Event(), asyncio.Event()
    serving = asyncio.create_task(service.run(directory, "G1", shutdown_requested=shutdown, stop=force_stop))
    environment = {**os.environ, "XDG_STATE_HOME": str(tmp_path / "state"), "LOCALAPPDATA": str(tmp_path / "state")}

    monkeypatch.setattr(service_transport, "namespace", lambda _caller: directory)
    try:
        async with asyncio.timeout(15):
            target = await service_ready.wait(directory, "G1", service_ready.task_ended(serving))
            with service_transport.connect(target["endpoint"], target["process"]) as peer:

                def call(request_id: int, name: str) -> None:
                    params = {"name": name, "arguments": {}}
                    service_transport.send(peer, {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": params})

                service_transport.send(peer, {"environment": environment, "cwd": str(tmp_path), "connection_id": "cancel-test"})
                assert await asyncio.to_thread(service_transport.receive, peer) == {"ready": True, "protocol": 1}
                await asyncio.to_thread(_initialize_mcp, peer, "cancel-test")
                call(2, "取り消す要求")
                assert await entered.get() == "取り消す要求"
                call(3, "別の要求")
                assert await entered.get() == "別の要求"
                service_transport.send(
                    peer, {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}}
                )
                assert await entered.get() == "取り消し"
                answer.set()
                response = await asyncio.to_thread(service_transport.receive, peer)
                assert (response["id"], response["result"]["content"][0]["text"]) == (3, "別の要求")
                shutdown.set()
                await asyncio.sleep(0.8)
                assert not serving.done()
                answer.clear()
                call(4, "後始末の後も残る要求")
                assert await entered.get() == "後始末の後も残る要求"
                cleanup.set()
                await asyncio.sleep(0.8)
                assert not serving.done()
                answer.set()
                assert (await asyncio.to_thread(service_transport.receive, peer))["id"] == 4
                await serving
    finally:
        cleanup.set()
        answer.set()
        force_stop.set()
        await asyncio.gather(serving, return_exceptions=True)
