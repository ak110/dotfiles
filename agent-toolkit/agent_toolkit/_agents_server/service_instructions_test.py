from __future__ import annotations

import asyncio
import os
import pathlib
import uuid
from typing import Any

import pytest

from agent_toolkit._agents_server import service_transport, service_wire
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_publication_test import _isolated_directory, _start_generation
from agent_toolkit._common import delegated_session


@pytest.mark.usefixtures("recovered_previous_generations")
@pytest.mark.asyncio
async def test_shared_service_describes_itself_for_each_connecting_conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同じ管理サービスへ、委譲先と委譲元の会話が続けて接続する。  pyfltr: allow-comment"""
    directory = _isolated_directory(tmp_path, monkeypatch)
    GenerationRegistry(directory).reserve("only", tmp_path / "only", "1.0.0")
    stop = asyncio.Event()
    serving, target = await _start_generation(directory, "only", stop)

    def instructions(environment: dict[str, str]) -> str:
        with service_transport.connect(target["endpoint"], target["process"]) as peer:
            service_transport.send(peer, service_wire.hello(environment, str(tmp_path), uuid.uuid4().hex, None))
            assert service_transport.receive(peer) == service_wire.READY
            parameters: dict[str, Any] = {"protocolVersion": "2025-11-25", "capabilities": {}}
            parameters["clientInfo"] = {"name": "test", "version": "1"}
            service_transport.send(peer, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": parameters})
            return service_transport.receive(peer)["result"]["instructions"]

    main = {
        name: value
        for name, value in os.environ.items()
        if name not in (delegated_session.DELEGATED_SESSION_ENV, delegated_session.OWNER_SESSION_ENV)
    }
    try:
        delegated = await asyncio.to_thread(instructions, main | {delegated_session.DELEGATED_SESSION_ENV: "1"})
        assert "start(handoff_from=" in await asyncio.to_thread(instructions, main)
        assert "atk agents wait" in delegated and "start(handoff_from=" not in delegated
    finally:
        stop.set()
        await asyncio.gather(serving, return_exceptions=True)
