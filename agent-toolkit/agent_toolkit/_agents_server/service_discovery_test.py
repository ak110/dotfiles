import asyncio
import json
import os
import pathlib
import shutil
import sys
from collections.abc import Callable
from typing import Any

import pytest
from mcp.types import Tool

from agent_toolkit._agents_server import mcp_tools, service, service_forward, service_transport, service_types
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import plugin_environment, runtime_environment, service_distribution
from agent_toolkit._testing import service_lifetime

_INITIALIZE = {
    "protocolVersion": "2025-11-25",
    "capabilities": {},
    "clientInfo": {"name": "discovery-test", "version": "1"},
}
_CALL = {"name": "list", "arguments": {}}
_TOOLS_CHANGED = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}

_STALL_LOCAL_LIST = """
import pathlib

from agent_toolkit._agents_server import service_forward, service_forward_link
from agent_toolkit.agents_server_mcp import main

exchange = service_forward_link.StartupDiscovery.exchange

def stall(discovery, message):
    if message.get("id") == 6:
        with discovery._io:
            pathlib.Path("discovery-in-flight").touch()
            discovery._process.stdout.readline()
        return None
    return exchange(discovery, message)

service_forward_link.StartupDiscovery.exchange = stall
raise SystemExit(main())
"""


async def _wait_for_file(path: pathlib.Path) -> None:
    async with asyncio.timeout(10):
        while not path.is_file():
            await asyncio.sleep(0.01)


@pytest.mark.skipif(sys.platform != "linux", reason="専用XDG_STATE_HOMEで実サービスとのローカルソケット接続を検証する")
@pytest.mark.parametrize(
    ("stall", "outcome"),
    [
        ("publish", "same-generation"),
        ("ready", "same-generation"),
        ("publish", "publish-error"),
        ("ready", "invalid-ready"),
        ("ready", "different-generation"),
        ("ready", "switch-after-ready"),
        ("ready", "retire-before-reconnect"),
    ],
)
@pytest.mark.asyncio
@pytest.mark.timeout(75)
async def test_stdio_discovery_while_preparing(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    stall: str,
    outcome: str,
) -> None:
    plugin = pathlib.Path(service_forward.__file__).resolve().parents[2]
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    environment = {
        **os.environ,
        "XDG_STATE_HOME": str(state),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "PYTHONPATH": str(plugin),
        plugin_environment.RUNTIME_DATA_ENV: str(tmp_path / "runtime"),
        service_distribution.UPDATE_ENV: "1",
    }
    environment.pop(service_distribution.SCOPE_ENV, None)
    environment.pop(service_forward.DEFER_PUBLISH_ENV, None)
    caller = runtime_environment.CallerContext(environment, tmp_path)
    directory = service_transport.namespace(caller)
    generation, version = service_forward.code_identity(plugin, directory)
    registry = GenerationRegistry(directory)
    registry.reserve(generation, plugin, version)
    changed = outcome == "different-generation"
    retire_first = outcome == "retire-before-reconnect"
    switching = retire_first or outcome == "switch-after-ready"
    failing = outcome in ("publish-error", "invalid-ready")
    if changed:
        generation = "new-generation"
        registry.reserve(generation, plugin, version)
    list_tools = mcp_tools.mcp.list_tools
    release_tools, acknowledged = asyncio.Event(), asyncio.Event()

    async def service_tools() -> list[Tool]:
        if switching:
            await release_tools.wait()
        return [tool for tool in await list_tools() if not changed or tool.name != "start"]

    monkeypatch.setattr(mcp_tools.mcp, "list_tools", service_tools)

    stalled, release, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
    publish = ServiceCoordinator.publish
    call = service_transport.AsyncPeer.call
    forwarded: list[dict] = []
    initialization: list[dict] = []

    async def gate() -> None:
        stalled.set()
        await release.wait()

    async def gated_publish(coordinator: ServiceCoordinator) -> service_types.PublishedGeneration:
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
            result = payload.get("result")
            if isinstance(result, dict):
                if "protocolVersion" in result:
                    initialization.append(result)
                if changed and payload.get("id") != 5 and "tools" in result:
                    arguments = ({"jsonrpc": "2.0", "id": payload["id"], "error": {"code": -32603, "message": "test error"}},)
        result = await call(peer, function, *arguments)
        if function is service_transport.receive:
            if "method" in result:
                forwarded.append(result)
            if switching and result.get("kind") == "redirect_ack":
                if retire_first:
                    registry.retire(generation, service_transport.process_identity(os.getpid()))
                    assert generation not in registry.generations()
                acknowledged.set()
        return result

    monkeypatch.setattr(ServiceCoordinator, "publish", gated_publish)
    monkeypatch.setattr(service_transport.AsyncPeer, "call", observe_peer)
    # pyfltr: allow-comment 試験が失敗・中断しても、起動した次世代と転送側を別プロセスで回収する。
    with service_lifetime.guard(state):
        serving = asyncio.create_task(service.run(directory, generation, stop=stop))
        next_process = None
        try:
            ready = directory / f"{generation}.json"
            await _wait_for_file(ready)
            if changed:
                record = json.loads(ready.read_bytes())
                registry.publish(generation, endpoint=record["endpoint"], process=record["process"])
            command = ("-c", _STALL_LOCAL_LIST) if failing else (str(plugin / "agent_toolkit" / "agents_server_mcp.py"),)
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                *command,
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

                async def response() -> dict:
                    line = await stdout.readline()
                    assert line, "JSON-RPC応答の前に転送プロセスが終了した"
                    return json.loads(line)

                await stalled.wait()
                await send("initialize", 1, _INITIALIZE)
                # pyfltr: allow-comment 管理サービスの準備は応答を検証するまで解放しない。
                initialized = await response()
                assert initialized["id"] == 1
                assert initialized["result"]["serverInfo"]["name"] == "agents_server"
                await send("notifications/initialized")
                if switching:
                    await send("ping", 2)
                    await send("ping", 3)
                else:
                    await send("tools/call", 2, _CALL)
                    await send("tools/call", 3, _CALL)
                await send("tools/list", 4)
                listed = await response()
                assert listed["id"] == 4
                assert listed["result"]["tools"]
                assert not forwarded

                if failing:
                    await send("tools/list", 6)
                    await _wait_for_file(tmp_path / "discovery-in-flight")
                release.set()
                if failing:
                    for identifier in (2, 3, 6):
                        error = await response()
                        assert error["id"] == identifier
                        assert "未送信" in error["error"]["message"]
                        assert "実行していません" in error["error"]["message"]
                    assert await stdout.readline() == b""
                    assert await process.wait() == 1
                    assert not forwarded
                    return

                calls: list[dict] = []
                updates: list[dict] = []
                while len(calls) < 2:
                    reply = await response()
                    if "id" in reply:
                        calls.append(reply)
                    else:
                        updates.append(reply)
                assert {reply["id"] for reply in calls} == {2, 3}
                assert all("result" in reply and not reply["result"].get("isError") for reply in calls)
                assert initialized["result"]["capabilities"]["tools"]["listChanged"] is True
                if switching:
                    next_plugin = tmp_path / "next-plugin"
                    shutil.copytree(plugin / ".claude-plugin", next_plugin / ".claude-plugin")
                    next_package = next_plugin / "agent_toolkit"
                    shutil.copytree(
                        plugin / "agent_toolkit", next_package, ignore=shutil.ignore_patterns("__pycache__", "*_test.py")
                    )
                    # pyfltr: allow-comment 再接続時に公開先の配布ルートから計算する世代と一致させる。
                    (next_package / "_next_generation.py").touch()
                    next_generation, next_version = service_forward.code_identity(next_plugin, directory)
                    assert next_generation != generation
                    next_root = plugin if retire_first else next_plugin
                    registry.reserve(next_generation, next_root, next_version)
                    next_process = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-m",
                        "agent_toolkit._agents_server.service",
                        str(directory),
                        next_generation,
                        cwd=tmp_path,
                        env={**environment, "PYTHONPATH": str(next_plugin)},
                    )
                    next_ready = directory / f"{next_generation}.json"
                    # pyfltr: allow-comment 新しいプロセスの起動はコンパイルを含み、CIでは10秒を超えた。
                    async with asyncio.timeout(40):
                        while not next_ready.is_file():
                            code = next_process.returncode
                            assert code is None, f"次世代の管理サービスが公開記録の前に終了した（終了コード {code}）"
                            await asyncio.sleep(0.01)
                    record = json.loads(next_ready.read_bytes())
                    assert pathlib.Path(record["root"]) == next_plugin
                    registry.publish(next_generation, endpoint=record["endpoint"], process=record["process"])
                    await acknowledged.wait()
                    await send("ping", 7)
                    reply = await response()
                    while "id" not in reply:
                        updates.append(reply)
                        reply = await response()
                    assert reply == {"jsonrpc": "2.0", "id": 7, "result": {}}
                    assert (current := registry.current()) is not None and current["process"] == record["process"]
                    if retire_first:
                        assert generation not in registry.generations()
                    assert updates == [_TOOLS_CHANGED, _TOOLS_CHANGED]
                    assert [item["method"] for item in forwarded] == [
                        "initialize",
                        "notifications/initialized",
                        "ping",
                        "ping",
                    ]
                    return
                if not updates:
                    updates.append(await response())
                assert updates == [_TOOLS_CHANGED]
                await send("tools/list", 5)
                remote_listed = await response()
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
                ]
                assert [item.get("id") for item in forwarded] == [1, None, 2, 3, 5]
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
            release_tools.set()
            stop.set()
            if next_process is not None and next_process.returncode is None:
                next_process.terminate()
                try:
                    await asyncio.wait_for(next_process.wait(), 5)
                except TimeoutError:
                    next_process.kill()
                    await next_process.wait()
            await serving
