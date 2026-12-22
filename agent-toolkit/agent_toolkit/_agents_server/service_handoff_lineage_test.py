from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from mcp.types import CallToolRequestParams, CallToolResult, TextContent

from agent_toolkit._agents_server import mcp_tools, service_transport, state
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.service_context import Conversation
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_publication_test import _coordinator
from agent_toolkit._atk import config
from agent_toolkit._atk.loop import orchestrator_identity
from agent_toolkit._common import delivery_class, runtime_environment, session_activity, state_paths
from agent_toolkit._testing.agents_server_support import FakeBackend, _complete, install_backend

_REJECTED = "前任を起動した会話と一致せず"

Call = Callable[..., Awaitable[CallToolResult]]


class _RegisteredBackend(FakeBackend):
    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        session = await super().start(*args, **kwargs)
        del self.sessions[session.session_id]
        session.session_id = str(uuid.uuid4())
        session.publish_registry = True
        self.sessions[session.session_id] = session
        return session


class _Service:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.target = {
            "generation": "current",
            "server_instance": "isolated",
            "process": service_transport.process_identity(os.getpid()),
        }
        with runtime_environment.bind(self.caller("probe")):
            self.directory = state_paths.state_dir() / "services" / "agents-server"
        self.backends: dict[str, _RegisteredBackend] = {}
        self.calls: dict[str, Call] = {}
        self.service = self._start()

    def caller(self, identifier: str) -> runtime_environment.CallerContext:
        return runtime_environment.CallerContext(
            {"CODEX_THREAD_ID": identifier, "HOME": str(self.tmp_path), "USERPROFILE": str(self.tmp_path)}, self.tmp_path
        )

    def _start(self) -> ServiceCoordinator:
        service = _coordinator(self.directory, self.target)
        self.monkeypatch.setattr(service, "_current", lambda: self.target)
        self.monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", service.managers)
        return service

    def restart(self) -> None:
        managers = {key: item.manager for key, item in self.service.managers.conversations.items()}
        self.service = self._start()
        for key, manager in managers.items():
            self.service.managers.conversations[key] = Conversation(manager, self.caller(key))

    def join(self, identifier: str) -> Call:
        with runtime_environment.bind(self.caller(identifier)):
            manager = AgentsServerManager()
        backend = _RegisteredBackend(manager.sessions, "claude", "reply_started")
        install_backend(manager, "claude", backend)
        self.backends[identifier] = backend
        self.service.managers.conversations[identifier] = Conversation(manager, self.caller(identifier))

        async def call(name: str, **arguments: Any) -> CallToolResult:
            with runtime_environment.bind(self.caller(identifier)):
                result = await self.service.call_tool(None, CallToolRequestParams(name=name, arguments=arguments))
            assert isinstance(result, CallToolResult)
            return result

        self.calls[identifier] = call
        return call

    def manager(self, identifier: str) -> AgentsServerManager:
        return self.service.managers.conversations[identifier].manager

    async def close(self) -> None:
        for item in self.service.managers.conversations.values():
            await item.manager.close()


@pytest_asyncio.fixture(name="service")
async def _service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[_Service]:
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [("claude", "first", "high")])
    service = _Service(tmp_path, monkeypatch)
    try:
        yield service
    finally:
        await service.close()


async def _start(call: Call, service: _Service, owner: str, prompt: str) -> str:
    record = service.tmp_path / f"handoff-{prompt}.md"
    record.write_text("検証済みの成果と残る作業", encoding="utf-8")
    started = await call("start", mode="explore", prompt=f"{prompt}\n引き継ぎ記録先: {record}", cwd=str(service.tmp_path))
    assert not started.is_error, started.content
    session_id = started.structured_content["session_id"]
    session = service.manager(owner).sessions[session_id]
    with runtime_environment.bind(service.caller(owner)):
        _complete(session)
        await session.drain_registration()
    return session_id


async def _launch_lineage(service: _Service, *, retried: bool) -> tuple[str, str, str]:
    root = service.join("root")
    parent = await _start(root, service, "root", "親")
    parent_call = service.join(parent)
    child = await _start(parent_call, service, parent, "子")
    handoff = {"handoff_from": parent, "handoff_record_only": True}
    if retried:
        manager = service.manager("root")
        resolve = manager._resolve_start_candidates

        async def exclude_all(*args: Any, **kwargs: Any) -> Any:
            candidates, _, preferred = await resolve(*args, **kwargs)
            return candidates, dict.fromkeys(candidates, "利用不可"), preferred

        with pytest.MonkeyPatch.context() as unavailable:
            unavailable.setattr(manager, "_resolve_start_candidates", exclude_all)
            assert (await root("start", **handoff)).is_error
        request_id = (await root("show", session_id=parent)).structured_content["handoff_request_id"]
        assert (await root("start_status", request_id=request_id)).structured_content["request_status"] == "failed"
        handoff["handoff_retry_failed"] = request_id
    started = await root("start", **handoff)
    assert not started.is_error, started.content
    successor = started.structured_content["session_id"]
    service.join(successor)
    return successor, parent, child


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("retried", [False, True], ids=["first-attempt", "retried"])
@pytest.mark.parametrize("restarted", [False, True], ids=["same-service", "restarted"])
async def test_successor_of_handed_off_parent_takes_over_its_child(service: _Service, retried: bool, restarted: bool) -> None:
    successor, _parent, child = await _launch_lineage(service, retried=retried)
    unrelated = service.join("unrelated")
    if restarted:
        service.restart()
    refused = await unrelated("start", handoff_from=child, handoff_record_only=True)
    assert refused.is_error and _REJECTED in str(refused.content)
    assert not service.backends["unrelated"].start_calls
    accepted = await service.calls[successor]("start", handoff_from=child, handoff_record_only=True)
    assert not accepted.is_error, accepted.content
    assert accepted.structured_content["session_id"] in service.manager(successor).sessions
    assert len(service.backends[successor].start_calls) == 1


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["[", "[]"], ids=["invalid-json", "not-object"])
async def test_broken_handoff_record_rejects_without_leaking(service: _Service, content: str) -> None:
    successor, parent, child = await _launch_lineage(service, retried=False)
    record = service.service.start_requests.directory / service.service.start_requests.handoff_id(parent)
    record.write_text(content, encoding="utf-8")
    refused = await service.calls[successor]("start", handoff_from=child, handoff_record_only=True)
    assert refused.is_error and _REJECTED in str(refused.content)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_only_current_transferred_conversation_can_reserve_handoff(
    service: _Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = service.join("first")
    second = service.join("second")
    third = service.join("third")
    unrelated = service.join("unrelated")
    child = await _start(first, service, "first", "移譲対象")

    monkeypatch.setattr(session_activity, "root_activity", lambda _name, **_kwargs: {"status": "終了"})
    for caller, prior in [(second, "first"), (third, "second")]:
        taken = await caller("transfer_ownership", predecessor_session_id=prior, session_id=child)
        assert not taken.is_error, taken.content
        assert taken.structured_content["sessions"][0]["session_id"] == child

    prompt = {"handoff_from": child, "handoff_record_only": True}
    for caller in (first, second, unrelated):
        denied = await caller("start", **prompt)
        assert denied.is_error and "現在の所有者と一致せず" in str(denied.content)
    accepted = await third("start", **prompt)
    assert not accepted.is_error, accepted.content
    successor = accepted.structured_content["session_id"]
    repeated = await third("start", **prompt)
    assert repeated.is_error and successor in str(repeated.content)
    assert len(service.backends["third"].start_calls) == 1
    assert not service.backends["second"].start_calls
    assert not service.backends["unrelated"].start_calls


def _cli_caller(service: _Service, conversation: str, owner: str) -> runtime_environment.CallerContext:
    return runtime_environment.CallerContext(
        {
            "CLAUDE_CODE_SESSION_ID": conversation,
            "AGENT_TOOLKIT_STATUS_HOST_SESSION": owner,
            "AGENT_TOOLKIT_OWNER_SESSION": owner,
            "HOME": str(service.tmp_path),
            "USERPROFILE": str(service.tmp_path),
        },
        service.tmp_path,
    )


def _join_cli(service: _Service, caller: runtime_environment.CallerContext) -> tuple[Call, _RegisteredBackend]:
    with runtime_environment.bind(caller):
        manager = AgentsServerManager()
    backend = _RegisteredBackend(manager.sessions, "claude", "reply_started")
    install_backend(manager, "claude", backend)
    identifier = caller.environment["CLAUDE_CODE_SESSION_ID"]
    service.service.managers.conversations[identifier] = Conversation(manager, caller)

    async def call(name: str, **arguments: Any) -> CallToolResult:
        with runtime_environment.bind(caller):
            result = await service.service.call_tool(None, CallToolRequestParams(name=name, arguments=arguments))
        assert isinstance(result, CallToolResult)
        return result

    return call, backend


def _text(result: CallToolResult) -> str:
    return "\n".join(item.text for item in result.content if isinstance(item, TextContent))


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_physical_conversation_of_owner_sends_to_handoff_successor(service: _Service) -> None:
    owner = service.join("supervisor")
    predecessor = await _start(owner, service, "supervisor", "前任")
    started = await owner("start", handoff_from=predecessor, handoff_record_only=True)
    assert not started.is_error, started.content
    successor = started.structured_content["session_id"]
    session = service.manager("supervisor").sessions[successor]
    with runtime_environment.bind(service.caller("supervisor")):
        _complete(session)
        await session.drain_registration()

    physical, delivered = _join_cli(service, _cli_caller(service, "orchestrator", "supervisor"))
    sent = await physical("send_message", session_id=successor, prompt="新しい指示")
    assert not sent.is_error, sent.content
    assert delivered.resume_calls == [successor]

    stranger, refused = _join_cli(service, _cli_caller(service, "stranger", "stranger"))
    denied = await stranger("send_message", session_id=successor, prompt="新しい指示")
    assert denied.is_error and "引き継ぎ起動が確定していないため、追送は未配送です" in str(denied.content)
    assert delivery_class.parse(_text(denied)) == delivery_class.RESENDABLE
    assert not refused.resume_calls and refused.send_calls == 0
    assert delivered.resume_calls == [successor]


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_transferred_predecessor_rejects_send_after_handoff(service: _Service, monkeypatch: pytest.MonkeyPatch) -> None:
    first = service.join("first")
    second = service.join("second")
    predecessor = await _start(first, service, "first", "移譲対象")
    monkeypatch.setattr(session_activity, "root_activity", lambda _name, **_kwargs: {"status": "終了"})
    taken = await second("transfer_ownership", predecessor_session_id="first", session_id=predecessor)
    assert not taken.is_error, taken.content
    started = await second("start", handoff_from=predecessor, handoff_record_only=True)
    assert not started.is_error, started.content

    denied = await second("send_message", session_id=predecessor, prompt="前任への指示")
    assert denied.is_error and f"前任 {predecessor} への追送は未配送です" in str(denied.content)
    assert delivery_class.parse(_text(denied)) == delivery_class.REJECTED
    assert service.backends["first"].send_calls == 0


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_released_successor_is_named_without_its_launch_status(service: _Service) -> None:
    """終わって解放された後任を、追送の拒否と起動の照会のどちらも動いているように示さない。  pyfltr: allow-comment"""
    owner = service.join("owner")
    predecessor = await _start(owner, service, "owner", "前任")
    started = await owner("start", handoff_from=predecessor, handoff_record_only=True)
    assert not started.is_error and started.structured_content is not None, started.content
    successor = started.structured_content["session_id"]
    session = service.manager("owner").sessions[successor]
    with runtime_environment.bind(service.caller("owner")):
        _complete(session)
        await session.drain_registration()
    session.retention_deadline = asyncio.get_running_loop().time() - 1
    assert not (await owner("list")).is_error
    assert successor in service.manager("owner").expired_sessions

    denied = await owner("send_message", session_id=predecessor, prompt="前任への指示")
    text = str(denied.content)
    assert denied.is_error and "未配送" in text and successor in text
    assert delivery_class.parse(_text(denied)) == delivery_class.REJECTED
    assert "`show`" in text and "`send_message`" in text and "start_status" not in text
    status = (await owner("start_status", request_id=f"handoff-{predecessor}")).structured_content
    assert status is not None and (status["request_status"], status["session_id"]) == ("started", successor)
    assert "status" not in status and "`show`" in status["next_action"]
    assert service.backends["owner"].send_calls == 0


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_physical_conversation_reads_handoff_start_status(service: _Service) -> None:
    """委譲元が起動した引き継ぎを実際の会話からstart_statusで照会でき、無関係な会話はnot_foundになる。  pyfltr: allow-comment"""
    owner = service.join("supervisor")
    predecessor = await _start(owner, service, "supervisor", "前任")
    started = await owner("start", handoff_from=predecessor, handoff_record_only=True)
    assert not started.is_error, started.content
    request_id = f"handoff-{predecessor}"

    owner_status = await owner("start_status", request_id=request_id)
    assert not owner_status.is_error
    assert owner_status.structured_content is not None
    assert owner_status.structured_content["request_status"] == "started"

    physical, _ = _join_cli(service, _cli_caller(service, "orchestrator", "supervisor"))
    physical_status = await physical("start_status", request_id=request_id)
    assert not physical_status.is_error
    assert physical_status.structured_content == owner_status.structured_content

    unregistered_caller = _cli_caller(service, "orchestrator-cli", "supervisor")
    with runtime_environment.bind(unregistered_caller):
        cli_status = await service.service.call_tool(
            None, CallToolRequestParams(name="start_status", arguments={"request_id": request_id})
        )
    assert isinstance(cli_status, CallToolResult) and not cli_status.is_error
    assert cli_status.structured_content == owner_status.structured_content

    stranger, _ = _join_cli(service, _cli_caller(service, "stranger", "stranger"))
    denied = await stranger("start_status", request_id=request_id)
    assert not denied.is_error
    assert denied.structured_content == {"request_id": request_id, "request_status": "not_found"}


_SUPERVISOR = "supervisor"


def _delegate_caller(service: _Service, conversation: str) -> runtime_environment.CallerContext:
    """スーパーバイザーが起動した委譲先（オーケストレーターやレーン担当）のMCP接続の環境。  pyfltr: allow-comment"""
    caller = _cli_caller(service, conversation, _SUPERVISOR)
    environment = dict(caller.environment)
    del environment["AGENT_TOOLKIT_STATUS_HOST_SESSION"]
    return dataclasses.replace(caller, environment={**environment, "AGENT_TOOLKIT_DELEGATED_SESSION": "1"})


def _supervisor_caller(service: _Service) -> runtime_environment.CallerContext:
    """atkの入口がスーパーバイザーの会話IDで実行し直した後の環境。  pyfltr: allow-comment"""
    environment = {
        "CLAUDE_CODE_SESSION_ID": _SUPERVISOR,
        "HOME": str(service.tmp_path),
        "USERPROFILE": str(service.tmp_path),
    }
    return runtime_environment.CallerContext(environment, service.tmp_path)


def _record_orchestrators(service: _Service, *identifiers: str) -> None:
    directory = orchestrator_identity.supervisor_directory(service.directory.parent.parent)
    directory.mkdir(parents=True, exist_ok=True)
    state_value = {
        "supervisor_id": _SUPERVISOR,
        "orchestrator": identifiers[-1],
        "orchestrators": [{"session_id": identifier} for identifier in identifiers],
    }
    (directory / "state.json").write_text(json.dumps(state_value), encoding="utf-8")


async def _settle(service: _Service, session_id: str) -> None:
    for conversation in service.service.managers.conversations.values():
        if (session := conversation.manager.sessions.get(session_id)) is not None:
            with runtime_environment.bind(conversation.caller):
                _complete(session)
                await session.drain_registration()


async def _start_settled(call: Call, service: _Service, name: str, **arguments: Any) -> str:
    record = service.tmp_path / f"handoff-{name}.md"
    record.write_text("検証済みの成果と残る作業", encoding="utf-8")
    fresh = {"mode": "explore", "prompt": f"{name}\n引き継ぎ記録先: {record}", "cwd": str(service.tmp_path)}
    started = await call("start", **(arguments or fresh))
    assert not started.is_error, started.content
    assert started.structured_content is not None
    session_id = started.structured_content["session_id"]
    await _settle(service, session_id)
    return session_id


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("restarted", [False, True], ids=["same-service", "restarted"])
@pytest.mark.parametrize("sender", ["mcp", "cli"])
@pytest.mark.parametrize("launcher", ["mcp", "cli"])
@pytest.mark.parametrize("origin", ["mcp", "cli"])
async def test_orchestrator_owns_handoff_from_mcp_and_cli(
    service: _Service, origin: str, launcher: str, sender: str, restarted: bool
) -> None:
    """前任の起動・引き継ぎの起動・追送の経路の全ての組で、同じ所有者として扱う。  pyfltr: allow-comment"""
    _record_orchestrators(service, "orchestrator")
    routes = {
        "mcp": _join_cli(service, _delegate_caller(service, "orchestrator")),
        "cli": _join_cli(service, _supervisor_caller(service)),
    }
    lane, lane_backend = _join_cli(service, _delegate_caller(service, "lane"))
    predecessor = await _start_settled(routes[origin][0], service, "前任")
    if restarted:
        service.restart()
    handoff = {"handoff_from": predecessor, "handoff_record_only": True}
    refused = await lane("start", **handoff)
    assert refused.is_error and _REJECTED in str(refused.content)
    successor = await _start_settled(routes[launcher][0], service, "後任", **handoff)

    call = routes[sender][0]
    request = {"request_id": f"handoff-{predecessor}"}
    status = (await call("start_status", **request)).structured_content
    assert status is not None and (status["request_status"], status["session_id"]) == ("started", successor)
    assert (await lane("start_status", **request)).structured_content == {**request, "request_status": "not_found"}

    denied = await call("send_message", session_id=predecessor, prompt="前任への指示")
    assert denied.is_error and f"前任 {predecessor} への追送は未配送です" in str(denied.content)
    denied = await lane("send_message", session_id=successor, prompt="所有者でない会話の指示")
    assert denied.is_error and "引き継ぎ起動が確定していないため、追送は未配送です" in str(denied.content)
    backends = [routes["mcp"][1], routes["cli"][1], lane_backend]
    assert not any(backend.resume_calls or backend.send_calls for backend in backends)

    sent = await call("send_message", session_id=successor, prompt="新しい指示")
    assert not sent.is_error, sent.content
    assert sum(len(backend.resume_calls) + backend.send_calls for backend in backends) == 1


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_next_orchestrator_inherits_previous_launches(service: _Service) -> None:
    _record_orchestrators(service, "previous")
    previous, _ = _join_cli(service, _delegate_caller(service, "previous"))
    supervisor, _ = _join_cli(service, _supervisor_caller(service))
    handed_off = await _start_settled(previous, service, "引き継ぎ済み")
    successor = await _start_settled(previous, service, "後任", handoff_from=handed_off, handoff_record_only=True)
    waiting = await _start_settled(previous, service, "未引き継ぎ")
    supervised = await _start_settled(supervisor, service, "CLIで起動")

    _record_orchestrators(service, "previous", "current")
    current, delivered = _join_cli(service, _delegate_caller(service, "current"))
    sent = await current("send_message", session_id=successor, prompt="新しい指示")
    assert not sent.is_error, sent.content
    assert delivered.resume_calls == [successor]
    denied = await current("send_message", session_id=handed_off, prompt="前任への指示")
    assert denied.is_error and f"前任 {handed_off} への追送は未配送です" in str(denied.content)
    await _start_settled(current, service, "交代後の後任", handoff_from=waiting, handoff_record_only=True)

    retired = await previous("start", handoff_from=supervised, handoff_record_only=True)
    assert retired.is_error and _REJECTED in str(retired.content)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("taker", ["supervisor", "current"])
async def test_current_orchestrator_directs_children_taken_over_by_the_supervisor(
    service: _Service, monkeypatch: pytest.MonkeyPatch, taker: str
) -> None:
    _record_orchestrators(service, "previous")
    previous, _ = _join_cli(service, _delegate_caller(service, "previous"))
    child = await _start_settled(previous, service, "レーン担当")
    _record_orchestrators(service, "previous", "current")
    current, _ = _join_cli(service, _delegate_caller(service, "current"))
    supervisor, _ = _join_cli(service, _supervisor_caller(service))
    lane, _ = _join_cli(service, _delegate_caller(service, "lane"))
    monkeypatch.setattr(session_activity, "root_activity", lambda _name, **_kwargs: {"status": "終了"})
    call = {"supervisor": supervisor, "current": current}[taker]
    taken = await call("transfer_ownership", predecessor_session_id="previous", session_id=child)
    assert not taken.is_error, taken.content
    assert taken.structured_content is not None
    assert [row["owner"] for row in taken.structured_content["sessions"]] == [_SUPERVISOR]

    denied = await lane("send_message", session_id=child, prompt="所有者でない会話の指示")
    assert denied.is_error, denied.content
    sent = await current("send_message", session_id=child, prompt="新しい指示")
    assert not sent.is_error, sent.content
