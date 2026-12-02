from __future__ import annotations

import asyncio
import json
import os
import uuid
from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import (
    agents_wait,
    mcp_tools,
    service_transport,
    shared_layout,
    shared_roots,
    state,
    status_file,
)
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.service_context import Conversation
from agent_toolkit._agents_server.service_publication_test import _coordinator
from agent_toolkit._common import delegated_session, runtime_environment, session_registry
from agent_toolkit._testing.agents_server_support import _complete


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("handoff", [False, True])
async def test_an_outer_handoff_does_not_change_the_lane_that_collects_two_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], handoff: bool
) -> None:
    target = {
        "generation": "current",
        "server_instance": "isolated",
        "process": service_transport.process_identity(os.getpid()),
    }
    state_root = tmp_path / "agent-toolkit"
    service = _coordinator(state_root / "services" / "agents-server", target)
    monkeypatch.setattr(service, "_current", lambda: target)
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", service.managers)
    monkeypatch.setattr(session_registry, "owner_server_instance", lambda: target["server_instance"])
    monkeypatch.setattr(agents_wait, "is_agent_environment", lambda: False)
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 0.0)

    def make_session() -> state.SessionState:
        return state.SessionState(str(uuid.uuid4()), str(tmp_path), turn_seq=1, announced=True)

    predecessor, successor, lane, first, second = (make_session() for _ in range(5))
    creator = str(uuid.uuid4())
    resolve = session_registry.resolve

    def registry_record(identifier: str, **arguments: Any) -> session_registry.SessionResolution:
        if identifier == lane.session_id:
            return session_registry.SessionResolution(
                session_registry.Resolution.RUNNING, server_instance=target["server_instance"]
            )
        return resolve(identifier, **arguments)

    monkeypatch.setattr(session_registry, "resolve", registry_record)

    def conversation(identifier: str) -> tuple[Conversation, status_file.StatusFileWriter]:
        identity = (
            shared_roots.StatusFileIdentity(identifier, "root.json", None)
            if identifier == lane.session_id
            else shared_roots.StatusFileIdentity(creator, f"{identifier}.json", identifier)
        )
        writer = status_file.StatusFileWriter({}, identity, state_root=state_root)
        environment = {
            "CODEX_THREAD_ID": identifier,
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "XDG_STATE_HOME": str(tmp_path),
            "LOCALAPPDATA": str(tmp_path),
        }
        if identifier == lane.session_id:
            environment["AGENT_TOOLKIT_OWNER_SESSION"] = predecessor.session_id
        item = Conversation(
            AgentsServerManager(writer, launcher_environment=environment),
            runtime_environment.CallerContext(environment, tmp_path),
        )
        service.managers.conversations[identifier] = item
        return item, writer

    outer, _ = conversation(creator)
    source, _ = conversation(predecessor.session_id)
    following, _ = conversation(successor.session_id)
    inner, writer = conversation(lane.session_id)
    launches = {"統括": (outer, predecessor), "レーン": (source, lane), "最初": (inner, first), "二番目": (inner, second)}

    async def start_explore(manager, prompt, cwd, *, label=None, model_type=None):
        body, _notice = delegated_session.split_own_contract_notice(prompt)
        owner, session = launches[body]
        assert manager is owner.manager and cwd == str(tmp_path)
        manager.sessions[session.session_id] = session
        return {"session_id": session.session_id, "status": "running", "label": ""}

    async def start_handoff(manager, identifier, *, model_type=None):
        assert manager is outer.manager and identifier == predecessor.session_id
        manager.sessions[successor.session_id] = successor
        return {
            "session_id": successor.session_id,
            "status": "running",
            "label": "",
            "cwd": str(tmp_path),
            "model_type": model_type,
        }

    monkeypatch.setattr(AgentsServerManager, "start_explore", start_explore)
    monkeypatch.setattr(AgentsServerManager, "start_handoff", start_handoff)

    async def call(item: Conversation, name: str, **arguments: Any) -> dict[str, Any]:
        with runtime_environment.bind(item.caller):
            result = await service.call_tool(None, CallToolRequestParams(name=name, arguments=arguments))
        assert isinstance(result, CallToolResult) and not result.is_error, result
        assert result.structured_content is not None
        return result.structured_content

    async def collect(session: state.SessionState) -> None:
        _complete(session, message="隔離した終了結果")
        await writer.activate_async()
        await writer.flush_async()
        await writer.retain_result_async(session)
        listed = await call(inner, "list")
        assert listed["root_session_id"] == lane.session_id
        assert session.session_id in {item["session_id"] for item in listed["sessions"]}
        capsys.readouterr()
        result = await asyncio.to_thread(
            agents_wait.wait_for_result, environment=inner.caller.environment, state_root=state_root
        )
        assert result == 0
        rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert [row["session_id"] for row in rows if row.get("status") == "completed"] == [session.session_id]

    async def run() -> None:
        for prompt, (item, session) in launches.items():
            result = await call(item, "start", mode="explore", prompt=prompt, cwd=str(tmp_path))
            assert result["session_id"] == session.session_id
        shared_layout.status_directory(creator, state_root).mkdir(parents=True, exist_ok=True)
        denied = await asyncio.to_thread(
            agents_wait.wait_for_result,
            environment=inner.caller.environment,
            state_root=state_root,
            root_session_id=creator,
        )
        assert denied == 4
        assert "確認済みのルートsessionと指定したroot_session_idが一致しません" in capsys.readouterr().err
        await collect(first)
        if handoff:
            _complete(predecessor)
            actual = await call(outer, "start", handoff_from=predecessor.session_id)
            assert actual["session_id"] == successor.session_id
            assert (await call(following, "show", session_id=lane.session_id))["cwd"] == str(tmp_path)
        await collect(second)
        result = await asyncio.to_thread(
            agents_wait.wait_for_result, environment=inner.caller.environment, state_root=state_root
        )
        assert result in (3, 10)
        assert not any(json.loads(line).get("status") == "completed" for line in capsys.readouterr().out.splitlines())

    try:
        with runtime_environment.bind(inner.caller):
            async with mcp_tools._manager_lifespan(inner.manager, ready_for_requests=True, shared_monitor=True):
                await run()
    finally:
        for item in service.managers.conversations.values():
            item.manager.sessions.clear()
            await item.manager.close()
