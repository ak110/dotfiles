import asyncio
import json
import pathlib
import sys
import time
from collections.abc import Callable
from typing import Any

import pytest
from mcp.types import Tool

from agent_toolkit._agents_server import mcp_tools, service, service_forward, service_transport
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import runtime_environment, service_distribution

_INITIALIZE = {
    "protocolVersion": "2025-11-25",
    "capabilities": {},
    "clientInfo": {"name": "discovery-test", "version": "1"},
}
_CALL = {"name": "list", "arguments": {}}


@pytest.mark.skipif(sys.platform != "linux", reason="専用XDG_STATE_HOMEで実サービスとのローカルソケット接続を検証する")
@pytest.mark.parametrize(
    ("stall", "outcome"),
    [
        ("publish", "same-generation"),
        ("ready", "same-generation"),
        ("publish", "publish-error"),
        ("ready", "invalid-ready"),
        ("ready", "different-generation"),
    ],
)
@pytest.mark.asyncio
@pytest.mark.timeout(45)
async def test_stdio_discovery_while_preparing(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    host_environ: Callable[[], dict[str, str]],
    stall: str,
    outcome: str,
) -> None:
    plugin = pathlib.Path(service_forward.__file__).resolve().parents[2]
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    environment = {
        **host_environ(),
        "XDG_STATE_HOME": str(state),
        "PYTHONPATH": str(plugin),
        service_distribution.UPDATE_ENV: "1",
    }
    environment.pop(service_distribution.SCOPE_ENV, None)
    environment.pop(service_forward.DEFER_PUBLISH_ENV, None)
    caller = runtime_environment.CallerContext(environment, tmp_path)
    directory = service_transport.namespace(caller)
    generation, version = service_forward.code_identity(plugin, directory)
    registry = GenerationRegistry(directory)
    registry.reserve(generation, plugin, version)
    if outcome == "different-generation":
        generation = "new-generation"
        registry.reserve(generation, plugin, version)
        list_tools = mcp_tools.mcp.list_tools

        async def new_tools() -> list[Tool]:
            return [tool for tool in await list_tools() if tool.name != "start"]

        monkeypatch.setattr(mcp_tools.mcp, "list_tools", new_tools)

    stalled, release, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
    publish = ServiceCoordinator.publish
    call = service_transport.AsyncPeer.call
    forwarded: list[dict] = []
    initialization: list[dict] = []

    async def gate() -> None:
        stalled.set()
        await release.wait()

    async def gated_publish(coordinator: ServiceCoordinator) -> dict:
        if stall == "publish":
            await gate()
        if outcome == "publish-error":
            raise RuntimeError("公開RPCに失敗")
        return await publish(coordinator)

    async def observe_peer(peer: service_transport.AsyncPeer, function: Callable[..., Any], *arguments: Any) -> Any:
        if function is service_transport.send:
            payload = arguments[0]
            if payload == {"ready": True, "protocol": 1} and stall == "ready":
                await gate()
                if outcome == "invalid-ready":
                    arguments = ({"ready": False, "protocol": 1}, *arguments[1:])
            if "protocolVersion" in payload.get("result", {}):
                initialization.append(payload["result"])
        result = await call(peer, function, *arguments)
        if function is service_transport.receive and "method" in result:
            forwarded.append(result)
        return result

    monkeypatch.setattr(ServiceCoordinator, "publish", gated_publish)
    monkeypatch.setattr(service_transport.AsyncPeer, "call", observe_peer)
    serving = asyncio.create_task(service.run(directory, generation, stop=stop))
    try:
        ready = directory / f"{generation}.json"
        async with asyncio.timeout(10):
            while not ready.is_file():
                await asyncio.sleep(0.01)
        if outcome == "different-generation":
            record = json.loads(ready.read_bytes())
            registry.publish(generation, endpoint=record["endpoint"], process=record["process"])
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(plugin / "agent_toolkit" / "agents_server_mcp.py"),
            cwd=tmp_path,
            env=environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            assert process.stdin is not None and process.stdout is not None
            stdin, stdout = process.stdin, process.stdout

            async def send(method: str, identifier: int | None = None, params: dict | None = None) -> None:
                payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
                if identifier is not None:
                    payload["id"] = identifier
                if params is not None:
                    payload["params"] = params
                stdin.write(json.dumps(payload).encode() + b"\n")
                await stdin.drain()

            async def response(seconds: float) -> dict:
                async with asyncio.timeout(seconds):
                    line = await stdout.readline()
                assert line, "JSON-RPC応答の前に転送プロセスが終了した"
                return json.loads(line)

            await asyncio.wait_for(stalled.wait(), 10)
            started = time.monotonic()
            await send("initialize", 1, _INITIALIZE)
            try:
                initialized = await response(5)
            except TimeoutError:
                pytest.fail(f"{stall}: initializeが5秒以内に応答しなかった（{time.monotonic() - started:.2f}秒）")
            print(f"{stall}: initializeが{time.monotonic() - started:.2f}秒で応答")
            assert initialized["id"] == 1
            assert initialized["result"]["serverInfo"]["name"] == "agents_server"
            await send("notifications/initialized")
            await send("tools/call", 2, _CALL)
            await send("tools/call", 3, _CALL)
            await send("tools/list", 4)
            listed = await response(5)
            assert listed["id"] == 4
            assert listed["result"]["tools"]
            assert not forwarded

            release.set()
            if outcome in ("publish-error", "invalid-ready"):
                for identifier in (2, 3):
                    error = await response(5)
                    assert error["id"] == identifier
                    assert "未送信" in error["error"]["message"]
                    assert "実行していません" in error["error"]["message"]
                assert await asyncio.wait_for(stdout.readline(), 5) == b""
                assert await asyncio.wait_for(process.wait(), 5) == 1
                assert not forwarded
                return

            calls = []
            changed = outcome == "different-generation"
            updates = []
            for _ in range(3 if changed else 2):
                reply = await response(5)
                if "id" in reply:
                    calls.append(reply)
                else:
                    updates.append(reply)
            assert {reply["id"] for reply in calls} == {2, 3}
            assert all("result" in reply and not reply["result"].get("isError") for reply in calls)
            assert updates == ([{"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}] if changed else [])
            assert initialized["result"]["capabilities"]["tools"]["listChanged"] is True
            await send("tools/list", 5)
            remote_listed = await response(5)
            local_tools = listed["result"]["tools"]
            if changed:
                assert any(tool["name"] == "start" for tool in local_tools)
                local_tools = [tool for tool in local_tools if tool["name"] != "start"]
            assert remote_listed["id"] == 5
            assert remote_listed["result"]["tools"] == local_tools
            capabilities = {**initialized["result"]["capabilities"], "tools": {"listChanged": False}}
            assert initialization == [{**initialized["result"], "capabilities": capabilities}]
            assert [item["method"] for item in forwarded] == [
                "initialize",
                "notifications/initialized",
                "tools/call",
                "tools/call",
                "tools/list",
                "tools/list",
            ]
            forwarded_ids = [item.get("id") for item in forwarded]
            assert forwarded_ids[:4] == [1, None, 2, 3]
            assert isinstance(forwarded_ids[4], str)
            assert forwarded_ids[5:] == [5]
        finally:
            release.set()
            if process.stdin is not None:
                process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                process.kill()
                await process.wait()
    finally:
        stop.set()
        await serving
