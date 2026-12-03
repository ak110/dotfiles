from __future__ import annotations

import asyncio
import contextlib
import multiprocessing
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from mcp_types import CLIENT_CAPABILITIES_META_KEY, CLIENT_INFO_META_KEY, PROTOCOL_VERSION_META_KEY

from agent_toolkit._agents_server import service, service_forward, service_migration, service_rpc, service_transport, state
from agent_toolkit._agents_server.mcp_transport_test import _PLUGIN_ROOT, _mcp_at, _publish_test_distribution
from agent_toolkit._agents_server.service_context import ServiceManagers
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._atk import config
from agent_toolkit._atk.wi import process_loop_control, process_loop_state_migration
from agent_toolkit._common import (
    delegated_session,
    process_loop_migration,
    process_loop_session,
    runtime_environment,
    service_distribution,
)
from agent_toolkit._testing import service_lifetime
from agent_toolkit._testing.agents_server_support_common import FakeBackend, _complete, _install_backend
from agent_toolkit._testing.plugin_environment_support import prepare_plugin_environment


@pytest.mark.parametrize("phase", ["before-dispatch", "after-dispatch"])
def test_legacy_mutation_never_resends_after_an_unknown_outcome(tmp_path, monkeypatch, phase):
    reader, writer = multiprocessing.Pipe()
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "kill", "arguments": {"session_id": "old-lane"}},
    }
    opened = []

    @contextlib.contextmanager
    def connect(_caller, *, handshake):
        assert handshake
        opened.append(phase)
        if phase == "before-dispatch":
            raise ConnectionRefusedError
        yield writer

    monkeypatch.setattr(service_migration, "_connection", connect)
    monkeypatch.setattr(service_migration, "_RESPONSE_SECONDS", 0.01)
    with reader, writer:
        output = service_migration.reply(runtime_environment.CallerContext({}, tmp_path), request)
        assert opened == [phase]
        assert output["id"] == request["id"]
        if phase == "before-dispatch":
            assert not reader.poll()
            assert "未実行" in output["error"]["message"]
        else:
            assert service_transport.receive(reader) == request
            assert not reader.poll()
            assert "成否を確定できない" in output["error"]["message"]
            assert "再送せず" in output["error"]["data"]["next_action"]


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.cpu_limit(5.0, reason="移転元の実リスナと共有領域の公開MCPを起動して2会話を対照する")
@pytest.mark.timeout(40)
async def test_migrated_forwarder_controls_only_the_legacy_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_environ: Callable[[], dict[str, str]]
) -> None:
    old_home = tmp_path / "old"
    new_home = tmp_path / "new"
    parent = "609066e3-b28d-4020-bb9a-836fa2e71dbb"
    foreign = "5bdb3844-7c55-4ed6-876e-270fdc8f1bec"
    environment = {
        **host_environ(),
        "CLAUDE_CODE_SESSION_ID": parent,
        "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1",
        "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID": parent,
        process_loop_session.CLAIM_ENV: "a" * 32,
        process_loop_migration.state_home_key(): str(old_home),
    }
    for name in ("CODEX_THREAD_ID", delegated_session.OWNER_SESSION_ENV, delegated_session.DELEGATED_SESSION_ENV):
        environment.pop(name, None)
    prepare_plugin_environment(_PLUGIN_ROOT, environment)
    directory = _publish_test_distribution(environment, tmp_path, _PLUGIN_ROOT)
    generation, version = service_forward.code_identity(_PLUGIN_ROOT, directory)
    GenerationRegistry(directory).reserve(generation, _PLUGIN_ROOT, version)
    real_create = ServiceManagers._create_conversation
    backends: dict[str, FakeBackend] = {}
    interrupt_started = asyncio.Event()
    allow_interrupt = asyncio.Event()

    class InterruptibleBackend(FakeBackend):
        async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
            result = await super().start(*args, **kwargs)
            result.publish_registry = True
            return result

        async def interrupt(self, session: state.SessionState) -> None:
            interrupt_started.set()
            await allow_interrupt.wait()
            await super().interrupt(session)
            _complete(session)
            session.status = "interrupted"

    async def create(managers, owner, caller, env, native_codex, **options):
        conversation = await real_create(managers, owner, caller, env, native_codex, **options)
        backend = InterruptibleBackend(conversation.manager.sessions, "claude", delivery="steered")
        if owner == foreign:
            backend.start_calls.extend([(None, None, "explore")] * 2)
        backend.publish_registry = True
        backends[owner] = backend
        _install_backend(conversation.manager, "claude", backend)
        return conversation

    monkeypatch.setattr(ServiceManagers, "_create_conversation", create)
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "sonnet", "high")])

    def packet(operation: str, ident: int, arguments: dict) -> dict:
        return {"jsonrpc": "2.0", "id": ident, "method": "tools/call", "params": {"name": operation, "arguments": arguments}}

    legacy = runtime_environment.CallerContext(environment, tmp_path)
    unrelated = runtime_environment.CallerContext({**environment, "CLAUDE_CODE_SESSION_ID": foreign}, tmp_path)
    stop = asyncio.Event()
    with service_lifetime.guard(old_home):
        old_service = asyncio.create_task(service.run(directory, generation, stop=stop))
        try:
            async with asyncio.timeout(30):
                while not (directory / f"{generation}.json").is_file():
                    if old_service.done():
                        await old_service
                    await asyncio.sleep(0.025)
            target = service_rpc.discovery(directory, generation)
            await service_rpc.request(target, "publish", {})
            arguments = {"cwd": str(tmp_path), "mode": "explore", "prompt": "旧領域の担当", "model_type": "chores"}
            response = await asyncio.to_thread(service_migration.request, legacy, packet("start", 1, arguments))
            lane = response["result"]["structuredContent"]["session_id"]
            response = await asyncio.to_thread(service_migration.request, legacy, packet("start", 3, arguments))
            sibling = response["result"]["structuredContent"]["session_id"]
            response = await asyncio.to_thread(service_migration.request, unrelated, packet("start", 2, arguments))
            other = response["result"]["structuredContent"]["session_id"]
            modern = packet("show", 4, {"session_id": lane})
            modern["params"]["_meta"] = {
                PROTOCOL_VERSION_META_KEY: "2026-07-28",
                CLIENT_INFO_META_KEY: {"name": "fixture", "version": "1"},
                CLIENT_CAPABILITIES_META_KEY: {},
            }
            response = await asyncio.to_thread(service_migration.request, legacy, modern)
            assert response.get("result", {}).get("structuredContent", {}).get("status") == "running", response
            _publish_test_distribution(
                {**environment, process_loop_migration.state_home_key(): str(new_home)}, tmp_path, _PLUGIN_ROOT
            )

            def restart() -> dict[str, str]:
                with runtime_environment.bind(legacy):
                    process_loop_control.cmd_process_loop_resume(parent, migration_home=str(new_home))
                    request = process_loop_control.read_resume_request()
                    assert request is not None
                    with (
                        process_loop_state_migration.bind_lane_inspector(service_migration.inspect_lanes),
                        process_loop_control.resume_launch(request.request_id) as confirmed,
                    ):
                        launch, home = process_loop_state_migration.prepare_launch(confirmed, environment, tmp_path, "claude")
                    assert home == str(new_home)
                    assert process_loop_control.read_resume_request() is None
                    return launch

            migrated_env = await asyncio.to_thread(restart)
            migration = process_loop_migration.from_caller(runtime_environment.CallerContext(migrated_env, tmp_path))
            assert migration is not None and set(migration.lanes) == {lane, sibling}
            with service_lifetime.guard(new_home):
                async with _mcp_at(_PLUGIN_ROOT, tmp_path, migrated_env) as client:
                    shown = await client.call_tool("show", {"session_id": lane})
                    assert not shown.is_error and shown.structured_content is not None, shown.content
                    assert shown.structured_content["status"] == "running"
                    sent = await client.call_tool("send_message", {"session_id": lane, "prompt": "旧領域への指示"})
                    assert not sent.is_error and sent.structured_content is not None, sent.content
                    assert sent.structured_content["delivery"] == "steered"
                    for operation, payload in (
                        ("show", {}),
                        ("send_message", {"prompt": "別会話への指示"}),
                        ("kill", {"timeout": 5}),
                    ):
                        refused = await client.call_tool(operation, {"session_id": other, **payload})
                        assert refused.is_error, refused.content
                    stopping = asyncio.create_task(client.call_tool("kill", {"session_id": lane, "timeout": 10}))
                    await asyncio.wait_for(interrupt_started.wait(), timeout=5)
                    try:
                        untouched = await asyncio.wait_for(client.call_tool("show", {"session_id": sibling}), timeout=5)
                        assert not untouched.is_error and untouched.structured_content["status"] == "running"
                    finally:
                        allow_interrupt.set()
                    killed = await stopping
                    assert not killed.is_error and killed.structured_content is not None, killed.content
                    assert killed.structured_content["status"] == "interrupted"
            assert sum(text.splitlines().count("旧領域への指示") for text in backends[parent].prompts) == 1
            assert (backends[parent].send_calls, backends[parent].interrupt_calls) == (1, 1)
            assert (backends[foreign].send_calls, backends[foreign].interrupt_calls) == (0, 0)
            with pytest.raises(service_migration.NotSent):
                isolated = runtime_environment.CallerContext({**environment, service_distribution.SCOPE_ENV: "test"}, tmp_path)
                await asyncio.to_thread(service_migration.request, isolated, packet("kill", 7, {"session_id": lane}))
        finally:
            allow_interrupt.set()
            stop.set()
            await asyncio.wait_for(old_service, timeout=10)
