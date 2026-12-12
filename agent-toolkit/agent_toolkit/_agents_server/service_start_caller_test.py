"""`atk agents start`の依頼元が応答の前に去った時、起動の許可を待つ起動だけを取り消すことを確かめる。  pyfltr: allow-comment"""

# 管理サービスのRPC受付を、実際の接続の組で直接呼ぶ。  pyfltr: allow-comment
# pylint: disable=protected-access

from __future__ import annotations

import asyncio
import pathlib
from collections.abc import Awaitable, Callable
from multiprocessing import connection
from types import SimpleNamespace
from typing import Any, cast

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import admission, service, service_transport, service_wire
from agent_toolkit._common import delegated_session, runtime_environment, service_distribution

_LIMIT = admission.Limit(1, "test")


def _poll(_seconds: float) -> Awaitable[None]:
    return asyncio.sleep(0.01)


async def _until(condition: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("状態が上限時間内に成立しない")
        await asyncio.sleep(0.01)


def _request(tmp_path: pathlib.Path) -> tuple[pathlib.Path, service_wire.RpcRequest]:
    home = tmp_path / "home"
    env = {"HOME": str(home), "USERPROFILE": str(home), "XDG_STATE_HOME": str(home), "LOCALAPPDATA": str(home)}
    distribution = tmp_path / "distribution"
    distribution.mkdir()
    env[delegated_session.CALLER_PLUGIN_ROOT_ENV] = str(distribution)
    normal = service_transport.namespace(
        runtime_environment.CallerContext({**env, service_distribution.UPDATE_ENV: "1"}, tmp_path)
    )
    normal.mkdir(parents=True)
    service_distribution.publish(normal, service_distribution.identity(distribution))
    caller = runtime_environment.CallerContext(env, tmp_path)
    request = service_wire.rpc_request(
        "public_call",
        {
            "caller": {"environment": dict(caller.environment), "cwd": str(caller.cwd), "connection_id": None},
            "params": {"name": "start", "arguments": {"cwd": str(tmp_path)}},
        },
    )
    return normal, request


async def _serve(
    tmp_path: pathlib.Path,
    call_tool: Callable[[Any, CallToolRequestParams], Awaitable[CallToolResult]],
) -> tuple[connection.Connection, asyncio.Task[None], service_transport.AsyncPeer]:
    directory, request = _request(tmp_path)
    client, server_end = connection.Pipe()
    peer = service_transport.AsyncPeer(server_end)
    cleanup = SimpleNamespace(call=None, transfer=None, events=None, acknowledge=None, release=None, discard=None)
    coordinator = SimpleNamespace(directory=directory, call_tool=call_tool)
    task = asyncio.create_task(
        service._rpc(peer, request, cast(Any, cleanup), cast(Any, None), cast(Any, None), cast(Any, coordinator))
    )
    return client, task, peer


@pytest.mark.asyncio
async def test_start_waiting_for_admission_is_dropped_when_the_caller_leaves(tmp_path: pathlib.Path) -> None:
    """依頼元が打ち切った起動は、枠が空いた後も担当を起動せず、待ちの記録も残さない。  pyfltr: allow-comment"""
    state = tmp_path / "state"
    holder = await admission.acquire(None, limit=_LIMIT, state_root=state, sleep=_poll)
    started: list[str] = []

    async def call_tool(_context: Any, params: CallToolRequestParams) -> CallToolResult:
        ticket = await admission.acquire(None, limit=_LIMIT, state_root=state, sleep=_poll)
        started.append(params.name)
        ticket.release()
        return CallToolResult(content=[])

    client, task, peer = await _serve(tmp_path, call_tool)
    try:
        await _until(lambda: admission.observe(state).waiting == 1)
        client.close()
        await asyncio.wait_for(task, timeout=10)
        holder.release()
        await asyncio.sleep(0.05)
        assert started == []
        observation = admission.observe(state)
        assert (observation.waiting, observation.admitted) == (0, 0)
    finally:
        holder.release()
        await peer.close()


@pytest.mark.asyncio
async def test_start_already_admitted_continues_when_the_caller_leaves(tmp_path: pathlib.Path) -> None:
    """許可の後に依頼元が去っても、始めた起動は最後まで続ける。  pyfltr: allow-comment"""
    state = tmp_path / "state"
    admitted = asyncio.Event()
    proceed = asyncio.Event()
    started: list[str] = []

    async def call_tool(_context: Any, params: CallToolRequestParams) -> CallToolResult:
        ticket = await admission.acquire(None, limit=_LIMIT, state_root=state, sleep=_poll)
        admitted.set()
        await proceed.wait()
        started.append(params.name)
        ticket.release()
        return CallToolResult(content=[])

    client, task, peer = await _serve(tmp_path, call_tool)
    try:
        await asyncio.wait_for(admitted.wait(), timeout=10)
        client.close()
        await asyncio.sleep(0.05)
        proceed.set()
        await asyncio.wait_for(task, timeout=10)
        assert started == ["start"]
    finally:
        await peer.close()


@pytest.mark.asyncio
async def test_start_response_reaches_a_caller_that_keeps_waiting(tmp_path: pathlib.Path) -> None:
    """待ち続けた依頼元には、見張りの後始末の前に起動の応答が届く。  pyfltr: allow-comment"""
    state = tmp_path / "state"

    async def call_tool(_context: Any, _params: CallToolRequestParams) -> CallToolResult:
        ticket = await admission.acquire(None, limit=_LIMIT, state_root=state, sleep=_poll)
        ticket.release()
        return CallToolResult(content=[])

    client, task, peer = await _serve(tmp_path, call_tool)
    try:
        await asyncio.wait_for(task, timeout=10)
        reply = await asyncio.to_thread(service_transport.receive, client)
        assert "error" not in reply
        assert reply["result"]["isError"] is False
    finally:
        client.close()
        await peer.close()
