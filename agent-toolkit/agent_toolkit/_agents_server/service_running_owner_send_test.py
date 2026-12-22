"""実行中の担当へ、同じ所有者の別の会話からの追送が届くことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import service_rpc
from agent_toolkit._agents_server.service_handoff_lineage_test import (
    Call,
    _delegate_caller,
    _join_cli,
    _record_orchestrators,
    _RegisteredBackend,
    _Service,
    _settle,
    _start_settled,
    _supervisor_caller,
    _text,
)
from agent_toolkit._atk import config
from agent_toolkit._common import delivery_class, runtime_environment

pytestmark = [pytest.mark.usefixtures("agents_server_isolation"), pytest.mark.asyncio]

type _Route = tuple[Call, _RegisteredBackend]


@pytest_asyncio.fixture(name="service")
async def _service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[_Service]:
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [("claude", "first", "high")])
    service = _Service(tmp_path, monkeypatch)
    try:
        yield service
    finally:
        await service.close()


async def _start_running(call: Call, service: _Service) -> str:
    started = await call("start", mode="explore", prompt="調査", cwd=str(service.tmp_path))
    assert not started.is_error, started.content
    assert started.structured_content is not None
    session_id = started.structured_content["session_id"]
    for conversation in service.service.managers.conversations.values():
        if (session := conversation.manager.sessions.get(session_id)) is not None:
            with runtime_environment.bind(conversation.caller):
                await session.drain_registration()
    return session_id


def _deliveries(*routes: _Route) -> list[int]:
    return [backend.send_calls + len(backend.resume_calls) for _, backend in routes]


@pytest.mark.parametrize("sender", ["mcp", "cli"])
@pytest.mark.parametrize("launcher", ["previous", "cli"])
async def test_same_owner_reaches_the_running_session_once(service: _Service, launcher: str, sender: str) -> None:
    """CLIが起動した担当と前任が起動した担当へ、後任のMCPとCLIから届き、無関係な担当は断る。  pyfltr: allow-comment

    2026-12-22、実行中のCodexの担当2名へのユーザーの回答の追送が、別の会話のmanagerが持つために
    `turn_unobserved`で断られ、古い前提のまま作業が続いた。
    """
    _record_orchestrators(service, "previous")
    routes = {
        "previous": _join_cli(service, _delegate_caller(service, "previous")),
        "cli": _join_cli(service, _supervisor_caller(service)),
    }
    session_id = await _start_running(routes[launcher][0], service)
    _record_orchestrators(service, "previous", "current")
    routes["mcp"] = _join_cli(service, _delegate_caller(service, "current"))
    lane = _join_cli(service, _delegate_caller(service, "lane"))

    denied = await lane[0]("send_message", session_id=session_id, prompt="所有者でない会話の指示")
    assert denied.is_error and delivery_class.parse(_text(denied)) != delivery_class.UNDETERMINED
    assert _deliveries(*routes.values(), lane) == [0, 0, 0, 0]

    sent = await routes[sender][0]("send_message", session_id=session_id, prompt="ユーザーの回答")
    assert not sent.is_error, sent.content
    assert _deliveries(routes[launcher]) == [1]
    assert sum(_deliveries(*routes.values(), lane)) == 1


async def test_retired_orchestrator_cannot_reach_a_session_of_the_current_one(service: _Service) -> None:
    _record_orchestrators(service, "previous", "current")
    previous = _join_cli(service, _delegate_caller(service, "previous"))
    current = _join_cli(service, _delegate_caller(service, "current"))
    session_id = await _start_running(current[0], service)
    denied = await previous[0]("send_message", session_id=session_id, prompt="交代した会話の指示")
    assert denied.is_error
    assert _deliveries(previous, current) == [0, 0]


async def test_send_after_the_turn_ends_resumes_once(service: _Service) -> None:
    """終了と前後した追送は、実行中の時と同じく1回だけ届く。  pyfltr: allow-comment"""
    _record_orchestrators(service, "current")
    cli = _join_cli(service, _supervisor_caller(service))
    current = _join_cli(service, _delegate_caller(service, "current"))
    session_id = await _start_settled(cli[0], service, "終了した担当")
    sent = await current[0]("send_message", session_id=session_id, prompt="ユーザーの回答")
    assert not sent.is_error, sent.content
    await _settle(service, session_id)
    assert sum(_deliveries(cli, current)) == 1


@pytest.mark.parametrize("launcher", ["previous", "cli"])
async def test_same_owner_reaches_the_session_left_in_the_previous_generation(
    service: _Service, monkeypatch: pytest.MonkeyPatch, launcher: str
) -> None:
    """配布版の更新で旧世代に残った実行中の担当へも1回だけ届き、無関係な会話は断る。  pyfltr: allow-comment"""
    _record_orchestrators(service, "previous")
    context = _delegate_caller(service, "previous") if launcher == "previous" else _supervisor_caller(service)
    holder = _join_cli(service, context)
    session_id = await _start_running(holder[0], service)
    old, old_target = service.service, dict(service.target)
    service.target = {**old_target, "generation": "next", "server_instance": "next-instance"}
    service.service = service._start()

    async def owner(_identifier: str) -> dict[str, Any]:
        return {**old_target, "epoch": 1}

    async def request(_target: object, operation: str, arguments: dict[str, Any], **_kwargs: Any) -> Any:
        if operation == "owns":
            return old.owns(arguments["parent"], arguments["session_id"])
        assert operation == "owned_call"
        params = CallToolRequestParams.model_validate(arguments["params"])
        caller = runtime_environment.current()
        assert caller is not None
        return await old.owned_call(arguments["parent"], caller, params)

    monkeypatch.setattr(service.service, "_owner", owner)
    monkeypatch.setattr(service_rpc, "request", request)
    _record_orchestrators(service, "previous", "current")
    current = _join_cli(service, _delegate_caller(service, "current"))
    lane = _join_cli(service, _delegate_caller(service, "lane"))

    assert (await lane[0]("send_message", session_id=session_id, prompt="所有者でない会話の指示")).is_error
    assert _deliveries(holder, current, lane) == [0, 0, 0]
    sent = await current[0]("send_message", session_id=session_id, prompt="ユーザーの回答")
    assert not sent.is_error, sent.content
    assert _deliveries(holder, current, lane) == [1, 0, 0]
    for item in old.managers.conversations.values():
        await item.manager.close()
