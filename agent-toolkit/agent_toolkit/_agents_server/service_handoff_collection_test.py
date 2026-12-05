from __future__ import annotations

# pylint: disable=protected-access
import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import (
    mcp_tools,
    notice_inbox,
    retained_results,
    service_context,
    service_transport,
    shared_layout,
    shared_roots,
    state,
    status_file,
)
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.service_context import Conversation
from agent_toolkit._agents_server.service_publication_test import _coordinator
from agent_toolkit._common import runtime_environment
from agent_toolkit._testing.agents_server_support import _complete, _write_notice

_CHILD = "18f5c370-d7bc-46dc-a057-310aebb09fa5"


@pytest_asyncio.fixture
async def collection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = {
        "generation": "current",
        "server_instance": "same-instance",
        "process": service_transport.process_identity(os.getpid()),
    }
    service = _coordinator(tmp_path / "services" / "agents-server", target)
    monkeypatch.setattr(service, "_current", lambda: target)
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", service.managers)

    def conversation(identifier: str) -> Conversation:
        writer = status_file.StatusFileWriter(
            {}, shared_roots.StatusFileIdentity("shared-root", f"{identifier}.json", identifier), state_root=tmp_path
        )
        caller = runtime_environment.CallerContext(
            {"CODEX_THREAD_ID": identifier, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}, tmp_path
        )
        item = Conversation(AgentsServerManager(writer), caller)
        service.managers.conversations[identifier] = item
        return item

    source, successor, other = (conversation(name) for name in ("predecessor", "successor", "other"))
    child = state.SessionState(_CHILD, str(tmp_path), engine="codex", turn_seq=1, announced=True)
    source.manager.sessions[_CHILD] = child
    source.started_children.add(_CHILD)
    service.managers.publish_handoff_children(other, "predecessor", "successor", (source, frozenset({_CHILD})))
    writer = source.manager._status_writer
    assert writer is not None
    await writer.activate_async()
    await writer.flush_async()

    async def call(seq: int | None, *, caller: Conversation = successor, timeout: float = 0) -> dict[str, Any]:
        arguments: dict[str, Any] = {"timeout": timeout}
        if seq is not None:
            arguments["collection_seq"] = seq
        with runtime_environment.bind(caller.caller):
            result = await service.call_tool(None, CallToolRequestParams(name="collect_handoff", arguments=arguments))
        assert isinstance(result, CallToolResult) and not result.is_error, result
        assert result.structured_content is not None
        return result.structured_content

    try:
        yield service.managers, source, successor, other, child, call
    finally:
        for item in service.managers.conversations.values():
            item.manager.sessions.clear()
            await item.manager.close()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("result", [False, True], ids=["notice", "result"])
async def test_successor_replays_the_exact_public_output_after_response_loss(tmp_path: Path, collection, result: bool) -> None:
    _, _, _, other, child, call = collection
    notices = shared_layout.notices_directory("shared-root", tmp_path)
    if result:
        _complete(child, message="子の結果")
    else:
        _write_notice(notices, _CHILD, 1, "2026-12-04T00:00:00+09:00", "子の通知")
    first = await call(1)
    assert first["session_id"] == _CHILD
    if result:
        assert first["agent_message"] == "子の結果"
    else:
        assert first["notices"] == [{"body": "子の通知"}]
        _write_notice(notices, _CHILD, 2, "2026-12-04T00:01:00+09:00", "次の通知")
    assert await call(1, caller=other) == {"status": "expired"}
    assert await call(1) == first
    following = await call(2)
    if result:
        assert following == {"session_id": _CHILD, "status": "expired"}
    else:
        assert following["notices"] == [{"body": "次の通知"}]
        assert await call(1) == {"status": "expired"}


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_successor_replays_after_the_mcp_request_is_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collection
) -> None:
    _, source, _, _, _, call = collection
    notices = shared_layout.notices_directory("shared-root", tmp_path)
    _write_notice(notices, _CHILD, 1, "2026-12-04T00:00:00+09:00", "中断された照会の通知")
    finished = asyncio.Event()
    release = asyncio.Event()
    wait = source.manager.wait

    async def delayed_delivery(**options):
        result = await wait(**options)
        finished.set()
        await release.wait()
        return result

    monkeypatch.setattr(source.manager, "wait", delayed_delivery)
    first = asyncio.create_task(call(1))
    try:
        await asyncio.wait_for(finished.wait(), timeout=5)
        first.cancel()
        replay = asyncio.create_task(call(1))
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert (await replay)["notices"] == [{"body": "中断された照会の通知"}]
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_replay_expires_at_the_original_result_deadline_without_reopening_the_result(collection) -> None:
    managers, _, _, _, child, call = collection
    _complete(child, message="期限ありの結果")
    now = asyncio.get_running_loop().time()
    child.retention_deadline = now + 30
    first = await call(1)
    assert first["agent_message"] == "期限ありの結果"
    grant = managers._handoff_children["successor"]
    assert grant.expires_at == now + 30
    grant.expires_at = now
    assert await call(1) == {"status": "expired"}
    assert grant.response is None
    assert await call(2) == {"session_id": _CHILD, "status": "expired"}


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_result_collected_after_resource_release_can_be_replayed(tmp_path: Path, collection) -> None:
    managers, source, _, _, child, call = collection
    _complete(child, message="実行資源の解放後に回収した結果")
    child.retention_deadline = asyncio.get_running_loop().time() - 1
    first = await call(1)
    assert _CHILD in source.manager.expired_sessions
    assert first["session_id"] == _CHILD
    assert first["agent_message"] == "実行資源の解放後に回収した結果"
    assert await call(1) == first
    assert retained_results.take_result(
        "shared-root", _CHILD, "predecessor.json", collector="cli-wait", state_root=tmp_path
    ) == (None, None)
    grant = managers._handoff_children["successor"]
    grant.expires_at = asyncio.get_running_loop().time()
    assert await call(1) == {"status": "expired"}
    following = await call(2)
    assert following["status"] == "expired" and "agent_message" not in following


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("seq", [1, None], ids=["numbered", "legacy"])
async def test_zero_timeout_does_not_wait_for_preceding_idle_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collection, seq: int | None
) -> None:
    _, source, _, _, _, call = collection
    wait = source.manager.wait
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold_first_poll(**options):
        if not entered.is_set():
            entered.set()
            await release.wait()
            options["inherited_deadline"] = asyncio.get_running_loop().time()
        return await wait(**options)

    monkeypatch.setattr(source.manager, "wait", hold_first_poll)
    first = asyncio.create_task(call(1, timeout=30))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        response = await asyncio.wait_for(call(seq), timeout=1)
        assert response["status"] == "running"
        assert "notices" not in response
        assert not first.done()
        _write_notice(
            shared_layout.notices_directory("shared-root", tmp_path), _CHILD, 1, "2026-12-04T00:00:00+09:00", "待機後の通知"
        )
    finally:
        release.set()
        collected = await first
    assert collected["notices"] == [{"body": "待機後の通知"}]
    assert await call(1) == collected
    assert "notices" not in await call(2)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_numbered_collection_shares_exclusion_with_cli(tmp_path: Path, collection) -> None:
    _, _, _, _, child, call = collection
    notices = shared_layout.notices_directory("shared-root", tmp_path)
    _write_notice(notices, _CHILD, 1, "2026-12-04T00:00:00+09:00", "CLIが先に回収")
    assert notice_inbox.take_notices(
        "shared-root", _CHILD, tmp_path, recipient_session_id="predecessor", owner_status_file="predecessor.json"
    ) == [{"body": "CLIが先に回収"}]
    assert "notices" not in await call(1)
    _write_notice(notices, _CHILD, 2, "2026-12-04T00:01:00+09:00", "後任の回収")
    notification, replay = await asyncio.gather(call(1, timeout=5), call(1, timeout=5))
    assert notification["notices"] == [{"body": "後任の回収"}]
    assert replay == notification
    assert not notice_inbox.take_notices(
        "shared-root", _CHILD, tmp_path, recipient_session_id="predecessor", owner_status_file="predecessor.json"
    )
    _complete(child, message="子の結果")
    first = await call(2)
    assert first["agent_message"] == "子の結果"
    assert retained_results.take_result(
        "shared-root", _CHILD, "predecessor.json", collector="cli-wait", state_root=tmp_path
    ) == (None, None)
    assert await call(2) == first


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_successor_with_only_expired_sessions_keeps_uncollected_handoff_after_reconnect_grace(collection) -> None:
    managers, _, successor, _, child, call = collection
    successor.manager.expired_sessions["own-child"] = state.SessionResumeState(
        "own-child", str(successor.caller.cwd), None, None, "codex", status="completed"
    )
    _complete(child, message="引き継いだ子の結果")
    successor.idle_since -= service_context._EXPIRED_ONLY_RECONNECT_GRACE_SECONDS
    await managers._collect_disconnected_conversations()
    collected = await call(1)
    assert collected["session_id"] == _CHILD
    assert collected["agent_message"] == "引き継いだ子の結果"


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_successor_collects_grandchild_after_parent_reconnects_past_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = {
        "generation": "current",
        "server_instance": "same-instance",
        "process": service_transport.process_identity(os.getpid()),
    }
    service = _coordinator(tmp_path / "services" / "agents-server", target)
    monkeypatch.setattr(service, "_current", lambda: target)
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", service.managers)

    def conversation(identifier: str) -> Conversation:
        writer = status_file.StatusFileWriter(
            {}, shared_roots.StatusFileIdentity("shared-root", f"{identifier}.json", identifier), state_root=tmp_path
        )
        caller = runtime_environment.CallerContext(
            {"CODEX_THREAD_ID": identifier, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}, tmp_path
        )
        item = Conversation(AgentsServerManager(writer), caller)
        service.managers.conversations[identifier] = item
        return item

    parent, predecessor, successor = (conversation(name) for name in ("parent", "predecessor", "successor"))
    grandchild = state.SessionState(_CHILD, str(tmp_path), engine="codex", turn_seq=1, announced=True)
    predecessor.manager.sessions[_CHILD] = grandchild
    predecessor.started_children.add(_CHILD)
    _complete(grandchild, message="孫の結果")
    writer = predecessor.manager._status_writer
    assert writer is not None
    await writer.activate_async()
    await writer.flush_async()
    parent.manager.expired_sessions["predecessor"] = state.SessionResumeState(
        "predecessor", str(tmp_path), None, None, "codex", status="completed", result_delivered=True
    )
    parent.started_children.add("predecessor")
    try:
        parent.idle_since -= service_context._EXPIRED_ONLY_RECONNECT_GRACE_SECONDS
        await service.managers._collect_disconnected_conversations()
        reconnected = service.managers.conversations.get("parent") or conversation("parent")
        prepared = await service.managers.prepare_handoff_children(reconnected, "predecessor")
        service.managers.publish_handoff_children(reconnected, "predecessor", "successor", prepared)
        with runtime_environment.bind(successor.caller):
            result = await service.call_tool(
                None, CallToolRequestParams(name="collect_handoff", arguments={"timeout": 0, "collection_seq": 1})
            )
        assert isinstance(result, CallToolResult) and not result.is_error, result
        assert result.structured_content is not None
        assert result.structured_content.get("session_id") == _CHILD
        assert result.structured_content["agent_message"] == "孫の結果"
    finally:
        for item in service.managers.conversations.values():
            item.manager.sessions.clear()
            await item.manager.close()
