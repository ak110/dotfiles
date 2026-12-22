"""Codexのnotificationsを検証する。"""

from __future__ import annotations

import asyncio
import json
import pathlib
import shlex
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import codex as subject
from agent_toolkit._agents_server import (
    codex_notifications,
    codex_providers,
    codex_quota,
    codex_rpc,
    responses,
    service_io,
    service_start_requests,
    service_types,
    state,
    turn_state,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import plugin_root as plugin_roots
from agent_toolkit._agents_server.codex_manager_contract import CodexManager
from agent_toolkit._agents_server.service_resources import ResourceBroker
from agent_toolkit._common import session_registry, usage_observation, usage_settings
from agent_toolkit._testing.agents_server_support import FakeCodexClient, ServerRequestClient, install_backend
from agent_toolkit._testing.codex_backend_support import _completed_turn, _InspectableAppServerManager, _item_started

if TYPE_CHECKING:
    from agent_toolkit._agents_server.codex_types import ReplyStart, SendResult

    async def _check_resume(manager: CodexManager) -> None:
        await manager._request_thread_resume(None, {"threadId": "thread-1"})
        await manager._request_thread_resume(None, {})  # ty: ignore[invalid-argument-type, missing-typed-dict-key]

    started: ReplyStart = ("reply_started", {"status": "running"}, None)
    unknown: ReplyStart = ("unknown", {"status": "running"}, None)  # ty: ignore[invalid-assignment]
    invalid_status: ReplyStart = ("reply_failed", {"status": "unknown"}, None)  # ty: ignore[invalid-assignment]
    failed: ReplyStart = ("reply_failed", {"status": "failed"}, RuntimeError())
    incompatible: ReplyStart = ("reply_started", {"status": "running"}, RuntimeError())  # ty: ignore[invalid-assignment]
    steered: SendResult = {"delivery": "steered", "status": "running"}
    incomplete: SendResult = {"delivery": "reply_ambiguous", "status": "running"}  # ty: ignore[invalid-assignment]


# backendの内部境界を直接検証する。

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "codex_stable_plugin_roots")


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_registration_publishes_turn_identity_even_when_turn_sequence_and_status_are_unchanged(
    tmp_path: pathlib.Path,
) -> None:
    session = state.SessionState("owned", str(tmp_path), engine="codex", status="running", publish_registry=True)
    session.touch()
    await session.drain_registration()
    previous = session_registry.resolve(session.session_id)
    assert previous.resume_info is not None and previous.resume_info.turn_id is None
    session.record_turn_started("current")
    session.touch()
    await session.drain_registration()
    current = session_registry.resolve(session.session_id)
    assert current.recorded_turn_seq == previous.recorded_turn_seq
    assert current.resume_info is not None and current.resume_info.turn_id == "current"


@pytest.mark.parametrize("stamp", [True, float("nan"), float("inf"), 10**400])
def test_quota_notification_wire_rejects_invalid_timestamps(stamp: object) -> None:
    assert codex_quota.Position.from_wire([0, 1, stamp]) is None
    assert codex_quota.Position.from_wire([0, 1, 100.0]) == codex_quota.Position(0, 1, 100.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("adopted", [False, True])
@pytest.mark.parametrize("switched", [False, True])
async def test_quota_read_and_notification_share_origin_order(adopted: bool, switched: bool) -> None:
    sent: asyncio.Queue[dict] = asyncio.Queue()
    observed: asyncio.Queue[tuple[dict, Any, bool | None]] = asyncio.Queue()
    delivering = asyncio.Event()
    release = asyncio.Event()

    async def drain() -> None:
        pass

    class Raw(codex_rpc.JsonRpcProcess):
        async def start(self) -> None:
            self.process = cast(
                "asyncio.subprocess.Process",
                SimpleNamespace(
                    pid=1, stdin=SimpleNamespace(write=lambda data: sent.put_nowait(json.loads(data)), drain=drain)
                ),
            )

        async def close(self) -> list[str]:
            return []

    async def receive(message: dict) -> None:
        if message["method"] == "account/rateLimits/updated" and message["params"]["which"] == "old":
            delivering.set()
            await release.wait()
        position = client.quota_notification_position
        admitted = (
            await client.admit_quota_notification(position.generation)
            if message["method"] == "account/rateLimits/updated" and position is not None
            else None
        )
        observed.put_nowait((message, position, admitted))

    async def unexpected(_value: Any) -> None:
        pytest.fail("合成peerは通知とread応答だけを送る")

    raw: Raw | None = None

    def factory(*callbacks: Any) -> Raw:
        nonlocal raw
        raw = Raw(*callbacks)
        return raw

    broker = ResourceBroker("origin")
    runtime = service_io.Runtime("origin", {"generation": "origin"}, broker)
    client = service_io.CodexResource.create(runtime, factory, receive, unexpected, unexpected)

    async def feed(value: dict) -> None:
        assert raw is not None
        await raw._dispatch_stdout_line(json.dumps(value).encode())

    async def read(method: str, result: dict) -> Any:
        request = asyncio.create_task(client.request_quota(method, {}))
        outgoing = await sent.get()
        assert outgoing["method"] == method
        await feed({"id": outgoing["id"], "result": result})
        return await request

    await client.start()
    if adopted:
        descriptor = await client.detach()
        client = service_io.CodexResource.attach(runtime, descriptor, receive, unexpected, unexpected)
    try:
        auth = await read("account/read", {"account": {"type": "chatgpt", "planType": "pro", "email": "fixture@invalid"}})
        await feed({"method": "account/rateLimits/updated", "params": {"which": "old"}})
        await delivering.wait()
        if switched:
            await feed({"method": "account/updated", "params": {}})
        limits = await read("account/rateLimits/read", {"rateLimits": {"limitId": "codex"}})
        await feed({"method": "account/rateLimits/updated", "params": {"which": "new"}})
        assert observed.empty()
        release.set()
        old_message, old_position, old_admitted = await observed.get()
        assert old_message["params"]["which"] == "old"
        assert old_admitted is not switched
        if switched:
            change, _pos, _admitted = await observed.get()
            assert change["method"] == "account/updated"
        new_message, new_position, new_admitted = await observed.get()
        assert new_message["params"]["which"] == "new"
        assert new_admitted is True
        assert old_position.sequence < limits.completed.sequence < new_position.sequence
        binding = codex_providers.binding_from_reads(auth, limits)
        if switched:
            assert binding is None
        else:
            assert binding is not None and binding.accepts(new_position)
            assert not binding.accepts(old_position)
    finally:
        release.set()
        await client.close()


@pytest.mark.asyncio
async def test_quota_reconfirmation_is_coalesced_and_preserves_failed_inventory(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(codex_notifications, "QUOTA_RETRY_INTERVAL", 0.02)
    usage_settings.record_metadata(
        "codex",
        {"account": "fixture", "contract": "pro", "reset_available_count": 1},
    )
    before = usage_settings.read_metadata("codex")
    failed = asyncio.Event()
    permit = asyncio.Event()
    calls: list[str] = []

    class Peer:
        quota_generation = 1
        quota_pending: list[codex_quota.Notification] = []
        quota_notification_position = codex_quota.Position(1, 1, before["observed_at"])
        quota_binding = None
        quota_retry_task: asyncio.Task[None] | None = None
        closed = False

        async def request_quota(self, method, _params):
            calls.append(method)
            if not permit.is_set():
                failed.set()
                raise OSError("合成readの失敗")
            index = len(calls)
            result = (
                {"account": {"type": "chatgpt", "planType": "pro"}, "workspaceRouting": {"chatgptAccountId": "fixture"}}
                if method == "account/read"
                else {"rateLimits": {"limitId": "codex"}, "rateLimitResetCredits": {"availableCount": 1}}
            )
            return codex_quota.Read(
                result,
                codex_quota.Position(1, index - 1, before["observed_at"] + 1),
                codex_quota.Position(1, index, before["observed_at"] + 1),
            )

    class Receiver(codex_notifications.CodexNotificationsMixin):
        _background_tasks: set[asyncio.Task[None]] = set()

        def _client_sessions(self, client):
            del client  # noqa
            return [state.SessionState("fixture", str(tmp_path), engine="codex")]

    client, receiver = Peer(), cast(CodexManager, Receiver())
    message = {"method": "account/rateLimits/updated", "params": {"rateLimits": {"primary": {"usedPercent": 42}}}}
    for _ in range(12):
        await receiver._handle_notification(message, client=client)
    assert not calls and len(receiver._background_tasks) == 1
    await failed.wait()
    assert usage_settings.read_metadata("codex") == before
    permit.set()
    task = client.quota_retry_task
    assert task is not None
    await task
    assert calls == ["account/read", "account/read", "account/rateLimits/read"]
    assert client.quota_binding is not None
    client.quota_notification_position = codex_quota.Position(1, 4, before["observed_at"] + 2)
    await receiver._handle_notification(message, client=client)
    assert usage_observation.snapshot()["windows"][0]["used_percent"] == 42
    assert usage_settings.read_metadata("codex")["reset_available_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("output_type", ["reasoning", "agentMessage", "commandExecution", "mcpToolCall", "fileChange"])
async def test_model_output_is_observed_only_after_non_input_item(tmp_path: pathlib.Path, output_type: str) -> None:
    session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
    async with _InspectableAppServerManager({session.session_id: session}) as manager:
        await manager.handle_notification(_item_started(session, "userMessage"))
        after_input = session.model_output_observed
        await manager.handle_notification(_item_started(session, output_type))

        assert not after_input
        assert session.model_output_observed


@pytest.mark.asyncio
async def test_completed_turn_with_live_child_holds_result_for_auto_resume(tmp_path: pathlib.Path) -> None:
    """未観測の子sessionが残るturnは、待機表明を完了報告として公開せず、自動再開まで結果を保留する。"""
    session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
    session.live_child_session_ids.add("child-1")
    session.agent_message = "待機中: child-1"
    async with _InspectableAppServerManager({session.session_id: session}) as manager:
        await manager.handle_notification(_completed_turn(session))

        assert session.result_available is False
        assert session.awaiting_auto_resume is True
        assert session.status == "running"
        assert session.pending_result == {"status": "completed", "agent_message": "待機中: child-1", "error": None}
        assert session.error is None
        assert session.live_child_session_ids == {"child-1"}
        await manager.close()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("turn_status", "release"),
    [("completed", False), ("failed", False), ("interrupted", False), ("completed", True)],
)
async def test_send_message_child_reactivation_holds_parent_until_child_terminates(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, turn_status: str, release: bool
) -> None:
    """再開した子が残る親の完了・失敗・中断をshowで保留し、子の終了後の再開結果をwaitへ公開する。"""
    async with (
        server_manager.AgentsServerManager(None) as manager,
        subject.AppServerManager(manager.sessions, manager._condition) as backend,
    ):
        install_backend(manager, "codex", backend)
        client = FakeCodexClient()
        monkeypatch.setattr(backend, "_ensure_client", AsyncMock(return_value=client))
        session = await backend.start("親の作業", str(tmp_path))
        session.terminal_child_session_ids.add("child")
        session_registry.publish("child", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(tmp_path))
        item = {
            "type": "mcpToolCall",
            "id": "reply-child",
            "server": "agents_server",
            "tool": "send_message",
            "arguments": {"session_id": "child", "prompt": "残作業を続ける"},
            "result": {
                "structuredContent": responses.public_send_message_response({"delivery": "reply_started", "label": "子の担当"})
            },
        }
        try:
            await backend._handle_notification(
                {"method": "item/completed", "params": {"threadId": session.session_id, "item": item}}
            )

            if release:
                stop_result: dict[str, Any] = {"structuredContent": {}}
                stopped: dict[str, Any] = {
                    "type": "mcpToolCall",
                    "id": "stop-child",
                    "server": "agents_server",
                    "tool": "stop",
                    "arguments": {"session_id": "child"},
                    "result": stop_result,
                }
                # stopの失敗は空の構造化結果が付いていても解放の観測に使わない。
                stop_result["isError"] = True
                await backend._handle_notification(
                    {"method": "item/completed", "params": {"threadId": session.session_id, "item": stopped}}
                )
                assert session.live_child_session_ids == {"child"}
                session_registry.publish("child", state=session_registry.PublicationState.RESULT_COMPLETED, cwd=str(tmp_path))
                stop_result.pop("isError")
                await backend._handle_notification(
                    {"method": "item/completed", "params": {"threadId": session.session_id, "item": stopped}}
                )

                session_registry.release("child", reason="stopped")
                final_item = {"type": "agentMessage", "id": "parent-final", "text": "状態: completed\n結果: 親の最終結果"}
                await backend._handle_notification(
                    {"method": "item/completed", "params": {"threadId": session.session_id, "item": final_item}}
                )
                completion = _completed_turn(session)
                completion["params"]["turn"]["items"] = [item, stopped, final_item]
                await backend._handle_notification(completion)
                result = await manager.wait()
                assert result["status"] == "completed"
                assert result["agent_message"] == "状態: completed\n結果: 親の最終結果"
                assert (await manager.wait())["status"] == "expired"
                assert not session.live_child_session_ids and not session.terminal_child_session_ids
                return
            session.agent_message = "待機中: child"
            completion = _completed_turn(session)
            completion["params"]["turn"].update(
                {
                    "status": turn_status,
                    "error": {"codexErrorInfo": "usageLimitExceeded"} if turn_status == "failed" else None,
                    "items": [item],
                }
            )
            await backend._handle_notification(completion)
            assert not backend._archive_tasks
            shown = await manager.show_session(session.session_id)
            assert shown["status"] == "running" and shown["result_held"]
            assert shown["live_child_sessions"] == [{"session_id": "child", "cwd": str(tmp_path)}]
            assert not session.result_available
            session_registry.publish("child", state=session_registry.PublicationState.RESULT_COMPLETED, cwd=str(tmp_path))
            pending = await manager.wait()
            assert pending["status"] in {"starting", "running"}
            await backend._handle_notification(_completed_turn(session))
            result = await manager.wait()
            assert result["status"] == "completed"
            assert not session.awaiting_auto_resume
        finally:
            await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_first", ["child-a", "child-b"])
async def test_async_start_results_hold_parent_until_both_children_finish(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, finish_first: str
) -> None:
    monkeypatch.setattr(service_start_requests, "process_alive", lambda _identity: True)
    async with (
        server_manager.AgentsServerManager(None) as manager,
        subject.AppServerManager(manager.sessions, manager._condition) as backend,
    ):
        install_backend(manager, "codex", backend)
        client = FakeCodexClient()
        monkeypatch.setattr(backend, "_ensure_client", AsyncMock(return_value=client))
        parent = await backend.start("2件の子の後で結果を返す", str(tmp_path))

        async def observe(operation: str, child: str, request_status: str) -> None:
            identity: service_types.StartIdentity = {
                "process": "live",
                "cwd": str(tmp_path),
                "owner": "parent",
                "digest": "digest",
            }
            record: service_types.StartRecord
            if request_status == "failed":
                record = service_types.failed(identity, ["起動できない"])
            elif request_status == "started":
                record = service_types.started(identity, {"session_id": child, "status": "running"})
            else:
                assert request_status == "pending"
                record = {**identity, "state": "pending"}
            response = service_start_requests._response(f"request-{child}", record)
            await backend._handle_notification(
                {
                    "method": "item/completed",
                    "params": {
                        "threadId": parent.session_id,
                        "item": {
                            "type": "mcpToolCall",
                            "id": f"{operation}-{child}",
                            "server": "agents_server",
                            "tool": operation,
                            "arguments": {"request_id": f"request-{child}"},
                            "result": response.model_dump(by_alias=True, exclude_none=True),
                        },
                    },
                }
            )

        await observe("start_submit", "not-yet-started", "pending")
        await observe("start_status", "failed-start", "failed")
        assert not parent.live_child_session_ids
        for child, operation in (("child-a", "start_status"), ("child-b", "start_submit")):
            session_registry.publish(child, state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(tmp_path))
            await observe(operation, child, "started")
        assert parent.live_child_session_ids == {"child-a", "child-b"}

        parent.agent_message = "待機中: child-a child-b"
        await backend._handle_notification(_completed_turn(parent))
        original_turns = sum(method == "turn/start" for method, _ in client.requests)

        session_registry.publish(finish_first, state=session_registry.PublicationState.RESULT_COMPLETED, cwd=str(tmp_path))
        await manager._process_auto_resume(process_controls=False)
        assert parent.awaiting_auto_resume and not parent.result_available
        assert sum(method == "turn/start" for method, _ in client.requests) == original_turns

        await observe("start_submit" if finish_first == "child-a" else "start_status", finish_first, "started")
        finish_last = "child-b" if finish_first == "child-a" else "child-a"
        session_registry.publish(finish_last, state=session_registry.PublicationState.RESULT_COMPLETED, cwd=str(tmp_path))
        await manager._process_auto_resume(process_controls=False)
        await manager._process_auto_resume(process_controls=False)
        assert sum(method == "turn/start" for method, _ in client.requests) == original_turns + 1

        parent.agent_message = "状態: completed\n結果: 子2件を確認した"
        await backend._handle_notification(_completed_turn(parent))
        result = await manager.wait()
        assert result["status"] == "completed"
        assert result["agent_message"] == "状態: completed\n結果: 子2件を確認した"
        assert not parent.awaiting_auto_resume


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delivery",
    (
        "stdout",
        "output-file",
        "shell-stdout",
        "shell-output-file",
        "absolute-stdout",
        "absolute-shell",
        "shell-unrelated",
        "failure",
        "unrelated",
        "quoted-data",
        "chained",
    ),
)
async def test_cli_wait_updates_observed_child_sessions(tmp_path: pathlib.Path, delivery: str) -> None:
    """CLI待機が回収した子だけを観測済みにし、失敗時は未観測として残す。"""
    session = state.SessionState("thread-1", str(tmp_path), engine="codex", turn_id="turn-1")
    session.live_child_session_ids.add("child-1")
    async with _InspectableAppServerManager({session.session_id: session}) as manager:
        result = json.dumps({"session_id": "child-1", "status": "completed"}) + "\n"
        if delivery in {"output-file", "shell-output-file"}:
            output_path = tmp_path / "wait-results.jsonl"
            output_path.write_text(result, encoding="utf-8")
            output = f"保存先: {output_path}\n"
        else:
            output = result
        command = "atk agents wait"
        if delivery in {"output-file", "shell-output-file"}:
            command = "timeout 300 atk agents wait"
        if delivery == "unrelated":
            command = "printf 'unrelated command'"
        if delivery == "shell-stdout":
            command = '/bin/bash -lc "atk agents wait"'
        if delivery == "shell-output-file":
            command = '/bin/sh -c "timeout 300 atk agents wait"'
        if delivery == "shell-unrelated":
            command = '/bin/bash -lc "printf unrelated"'
        # 引用した待機コマンドは出力するデータであり、実際の連結の後ろにある待機だけを回収する。
        if delivery == "quoted-data":
            command = "printf '%s' 'atk agents wait'"
        if delivery == "chained":
            command = "true && atk agents wait"
        if delivery in {"absolute-stdout", "absolute-shell"}:
            command = shlex.quote(str(plugin_roots.SERVER_PLUGIN_ROOT / "scripts" / "atk")) + " agents wait"
            if delivery == "absolute-shell":
                command = "/bin/sh -c " + shlex.quote(command)
        item = {
            "type": "commandExecution",
            "id": "wait-command",
            "command": command,
            "aggregatedOutput": output,
            "exitCode": 1 if delivery == "failure" else 0,
        }

        await manager.handle_notification(
            {"method": "item/completed", "params": {"threadId": session.session_id, "turnId": session.turn_id, "item": item}}
        )
        await manager.handle_notification(_completed_turn(session))

        unobserved = delivery in {"failure", "unrelated", "shell-unrelated", "quoted-data"}
        assert session.awaiting_auto_resume is unobserved
        assert session.result_available is not unobserved
        assert session.live_child_session_ids == ({"child-1"} if unobserved else set())
        assert session.error is None
        await manager.close()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_codex_server_request_marks_target_failed_and_replies(tmp_path: pathlib.Path) -> None:
    async with subject.AppServerManager() as manager:
        client = ServerRequestClient()
        session = state.SessionState("thread-1", str(tmp_path), engine="codex")
        manager.sessions[session.session_id] = session
        manager._clients[session.session_id] = cast(Any, client)

        await manager._handle_server_request(
            {"id": 7, "method": "item/tool/requestUserInput", "params": {"threadId": session.session_id}}, client
        )

        assert session.status == "failed"
        assert session.result_available is True
        assert client.sent[-1]["id"] == 7
        assert client.sent[-1]["error"]["code"] == -32601


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["reader", "unknown-request"])
async def test_codex_connection_failure_preserves_other_engines(tmp_path: pathlib.Path, failure: str) -> None:
    """共有一覧に他engineと保留中Claudeがあっても、Codex接続の失敗はCodexだけを変更する。"""
    async with subject.AppServerManager() as manager:
        active = state.SessionState("codex-active", str(tmp_path), engine="codex")
        completed = state.SessionState(
            "codex-done", str(tmp_path), engine="codex", status="completed", turn_end=turn_state.TurnEnd.COMPLETED
        )
        others = [
            state.SessionState("claude-active", str(tmp_path), engine="claude", turn_id="claude-turn"),
            state.SessionState(
                "claude-held",
                str(tmp_path),
                engine="claude",
                hold=turn_state.BackgroundWait({"status": "completed", "agent_message": "待機中"}, None),
            ),
            state.SessionState("agy-active", str(tmp_path), engine="agy", turn_id="agy-turn"),
        ]
        sibling = state.SessionState("codex-sibling", str(tmp_path), engine="codex")
        other_connection = state.SessionState("codex-other-connection", str(tmp_path), engine="codex")
        client = FakeCodexClient()
        for session in (active, completed, sibling, other_connection, *others):
            manager.sessions[session.session_id] = session
        for session in (active, completed, sibling):
            manager._clients[session.session_id] = cast(Any, client)
        manager._clients[other_connection.session_id] = cast(Any, FakeCodexClient())
        before = [
            (item.status, item.error, item.awaiting_auto_resume, item.result_available, item.pending_result, item.updated_at)
            for item in others
        ]
        if failure == "reader":
            await manager._handle_client_failure(RuntimeError("invalid JSON line"), client)
        else:
            await manager._fail_for_request({}, "item/tool/requestUserInput", client)
        assert active.status == "failed" and active.result_available
        assert sibling.status == "failed" and sibling.result_available and sibling.retention_deadline is not None
        assert other_connection.status != "failed" and not other_connection.result_available
        assert completed.status == "completed"
        assert [
            (item.status, item.error, item.awaiting_auto_resume, item.result_available, item.pending_result, item.updated_at)
            for item in others
        ] == before
        for item in others:
            assert manager._find_session({"threadId": item.session_id}) is None
            if item.turn_id:
                assert manager._find_session({"turnId": item.turn_id}) is None
        assert manager._find_session({"threadId": active.session_id}) is active


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_codex_progress_notification_is_shared(tmp_path: pathlib.Path) -> None:
    """Codexのdelta通知を共有SessionStateのprogressへ反映する。"""
    async with subject.AppServerManager() as manager:
        session = state.SessionState("thread-codex", str(tmp_path), engine="codex")
        session.turn_id = "turn-1"
        manager.sessions[session.session_id] = session
        await manager._handle_notification(
            {
                "method": "item/agentMessage/delta",
                "params": {"threadId": "thread-codex", "turnId": "turn-1", "itemId": "item-1", "delta": "進捗\n"},
            }
        )
        assert session.progress == "進捗 "

        await manager._handle_notification(
            {
                "method": "item/agentMessage/delta",
                "params": {"threadId": "thread-codex", "turnId": "turn-1", "itemId": "item-1", "delta": "途中"},
            }
        )
        assert session.progress == "進捗 途中"

        await manager._handle_notification(
            {
                "method": "item/completed",
                "params": {
                    "threadId": "thread-codex",
                    "turnId": "turn-1",
                    "item": {"id": "item-1", "type": "agentMessage", "text": "完成した全文"},
                },
            }
        )
        assert session.progress == "完成した全文"

        await manager._handle_notification(
            {
                "method": "item/plan/delta",
                "params": {"threadId": "thread-codex", "turnId": "turn-1", "itemId": "plan-1", "delta": "計画"},
            }
        )
        assert session.progress == "完成した全文"


@pytest.mark.asyncio
async def test_context_usage_notification_is_session_scoped(tmp_path: pathlib.Path) -> None:
    # codex-cli 0.162.1 generate-json-schemaのThreadTokenUsageUpdatedNotification。
    session = state.SessionState("usage-thread", str(tmp_path), engine="codex", turn_id="usage-turn")
    other = state.SessionState("other-thread", str(tmp_path), engine="codex", turn_id="other-turn")
    async with _InspectableAppServerManager({session.session_id: session, other.session_id: other}) as manager:
        initial_activity = session.updated_at

        async def notify(thread: str, turn: str, tokens: Any, window: Any = 1000000) -> None:
            await manager.handle_notification(
                {
                    "method": "thread/tokenUsage/updated",
                    "params": {
                        "threadId": thread,
                        "turnId": turn,
                        "tokenUsage": {
                            "last": {"totalTokens": tokens},
                            "total": {"totalTokens": 999999},
                            "modelContextWindow": window,
                        },
                    },
                }
            )

        await notify(session.session_id, session.turn_id, 53500)
        assert session.context_tokens == 53500 and session.context_window == 1000000
        await notify("missing-thread", session.turn_id, 1)
        await notify(other.session_id, session.turn_id, 2)
        await notify(session.session_id, "old-turn", 3)
        assert session.context_tokens == 53500 and other.context_tokens is None
        await notify(session.session_id, session.turn_id, 1000)
        assert session.context_tokens == 1000
        await notify(session.session_id, session.turn_id, 0, None)
        assert session.context_tokens == 0 and session.context_window is None
        assert session.updated_at == initial_activity
        await notify(session.session_id, session.turn_id, True)
        assert session.context_tokens is None
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_archive", [False, True])
async def test_archive_finishes_before_immediate_reply(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, fail_archive: bool
) -> None:
    client = FakeCodexClient()
    request = client.request
    entered = asyncio.Event()
    release = asyncio.Event()

    async def scripted(method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        if method == "thread/archive":
            entered.set()
            await release.wait()
            if fail_archive:
                raise subject.JsonRpcResponseError(method, -32600, "archive refused")
        return await request(method, params, **kwargs)

    monkeypatch.setattr(client, "request", scripted)
    async with subject.AppServerManager() as backend:
        monkeypatch.setattr(backend, "_ensure_client", AsyncMock(return_value=client))
        session = await backend.start("親の作業", str(tmp_path))
        await backend._handle_notification(_completed_turn(session))
        await asyncio.wait_for(entered.wait(), 2)
        assert session.result_available
        reply = asyncio.create_task(backend.send_message(session, "続ける"))
        try:
            await asyncio.sleep(0)
            assert not reply.done()
            assert not any(method == "thread/resume" for method, _ in client.requests)
            release.set()
            result = await asyncio.wait_for(reply, 2)
            assert result["delivery"] == "reply_started"
            assert result["previous_result"]["status"] == "completed"
            assert result["status"] == "running"
        finally:
            release.set()
            reply.cancel()
            await asyncio.gather(reply, return_exceptions=True)


@pytest.mark.asyncio
async def test_close_right_after_the_turn_keeps_the_archive_request(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeCodexClient()
    request = client.request
    archived: list[str] = []

    async def scripted(method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        if method == "thread/archive":
            await asyncio.sleep(0.05)
            archived.append(method)
        return await request(method, params, **kwargs)

    monkeypatch.setattr(client, "request", scripted)
    async with subject.AppServerManager() as backend:
        monkeypatch.setattr(backend, "_ensure_client", AsyncMock(return_value=client))
        await backend._handle_notification(_completed_turn(await backend.start("親の作業", str(tmp_path))))
    assert archived == ["thread/archive"]


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["result-contract", "interrupted-child"])
async def test_archive_not_requested_when_result_or_child_is_unobserved(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, guard: str
) -> None:
    client = FakeCodexClient()
    async with subject.AppServerManager() as backend:
        monkeypatch.setattr(backend, "_ensure_client", AsyncMock(return_value=client))
        session = await backend.start("親の作業", str(tmp_path), launch_kind="explore")
        if guard == "interrupted-child":
            session.interrupt_requested = True
            session.codex_live_subagent_thread_ids.add("child-1")
        completion = _completed_turn(session)
        if guard == "interrupted-child":
            completion["params"]["turn"]["status"] = "interrupted"
        else:
            completion["params"]["turn"]["items"][0]["text"] = "成功値の書式を欠く応答"
        await backend._handle_notification(completion)

        if guard == "result-contract":
            assert session.result_contract_recovery_pending
        else:
            assert session.result_available
            assert session.error["unobservedSessions"] == ["child-1"]
        assert not backend._archive_tasks
        assert all(method != "thread/archive" for method, _ in client.requests)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [True, False])
async def test_mcp_connection_failure_is_reloaded_once_on_the_owner(tmp_path: pathlib.Path, startup: bool) -> None:
    async with subject.AppServerManager(root_session_id="owner") as manager:
        session = state.SessionState("owned", str(tmp_path), engine="codex", status="running")
        manager.sessions[session.session_id] = session
        client = SimpleNamespace(
            mcp_recovery=codex_rpc.McpRecovery(),
            request=AsyncMock(
                side_effect=[
                    {"data": [{"name": "agents_server", "runtimeStatus": "failed", "tools": {"list": {}}}]},
                    {},
                    {"data": [{"name": "agents_server", "runtimeStatus": "connected"}]},
                ]
            ),
        )
        failure = (
            {
                "method": "mcpServer/startupStatus/updated",
                "params": {"threadId": "owned", "name": "agents_server", "status": "failed"},
            }
            if startup
            else {
                "method": "item/completed",
                "params": {"threadId": "owned", "item": {"type": "mcpToolCall", "server": "agents_server", "status": "failed"}},
            }
        )
        for _ in range(2):
            await manager._handle_notification(failure, client=client)
            await asyncio.gather(*manager._background_tasks)
        assert [(call.args[0], call.args[1]) for call in client.request.await_args_list] == [
            ("mcpServerStatus/list", {"threadId": "owned", "serverName": "agents_server"}),
            ("config/mcpServer/reload", {}),
            ("mcpServerStatus/list", {"threadId": "owned", "serverName": "agents_server"}),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("delayed", [False, True])
async def test_simultaneous_mcp_failures_recheck_after_the_first_global_reload(
    monkeypatch: pytest.MonkeyPatch, delayed: bool
) -> None:
    recovery = codex_rpc.McpRecovery()
    reloaded = False
    calls: list[str] = []

    async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal reloaded
        calls.append(method)
        await asyncio.sleep(0)
        if method == "config/mcpServer/reload":
            reloaded = True
            return {}
        return {
            "data": [{"name": params["serverName"], "runtimeStatus": "connected" if reloaded and not delayed else "failed"}]
        }

    await asyncio.gather(recovery.queue_reload(request, "shared", "first"), recovery.queue_reload(request, "shared", "second"))
    assert calls.count("config/mcpServer/reload") == 1
    if delayed:
        monkeypatch.setattr(recovery, "_reload_until", 0.0)
        await recovery.queue_reload(request, "shared", "second")
        assert calls.count("config/mcpServer/reload") == 2


_STOP_CASES = {
    # 事象: (追送後の通知, turnの状態とerror, 中断要求, 期待する状態・stopReason)  pyfltr: allow-comment
    "steered-then-completed": ([], "completed", None, False, "completed", None),
    "precompact-hook": (["hook-stop"], "interrupted", None, False, "failed", "precompactHook"),
    "during-compaction": (["compaction-started"], "failed", None, False, "failed", "compaction"),
    "after-compaction": (["compaction-started", "compaction-completed"], "failed", None, False, "failed", "unknown"),
    "requested-interrupt": (["hook-stop"], "interrupted", None, True, "interrupted", None),
    "unrequested-interrupt": ([], "interrupted", None, False, "interrupted", None),
    "execution-error": (
        [],
        "failed",
        {"codexErrorInfo": "internalServerError", "message": "内部エラー"},
        False,
        "failed",
        None,
    ),
    "no-reason": ([], "failed", None, False, "failed", "unknown"),
}


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(_STOP_CASES))
async def test_turn_end_after_steer_records_stop_reason_matching_evidence(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """追送の後の同じturnの終了通知を照合し、観測した事実に見合う停止理由だけを`error`へ残す。  pyfltr: allow-comment

    2026-11-29のレーンの失敗は、追送の直後でも圧縮前フックによる交代（撤去済み）が原因だった。
    時間の前後しか分からない終了は理由を不明とし、根拠を残す。
    """
    events, turn_status, turn_error, requested, expected_status, expected_reason = _STOP_CASES[case]
    async with (
        server_manager.AgentsServerManager(None) as manager,
        subject.AppServerManager(manager.sessions, manager._condition) as backend,
    ):
        install_backend(manager, "codex", backend)
        client = FakeCodexClient()
        monkeypatch.setattr(backend, "_ensure_client", AsyncMock(return_value=client))
        monkeypatch.setattr(backend, "_owned_client", lambda _session: client)
        session = await backend.start("作業", str(tmp_path))
        turn_id = session.turn_id
        assert turn_id
        steered = await backend.send_message(session, "追加の指示")
        assert steered["delivery"] == "steered"
        assert client.requests[-1][0] == "turn/steer"
        notifications = {
            "hook-stop": {
                "method": "hook/completed",
                "params": {
                    "threadId": session.session_id,
                    "turnId": turn_id,
                    "run": {"eventName": "preCompact", "status": "stopped", "entries": [{"kind": "stop", "text": "停止"}]},
                },
            },
            "compaction-started": {
                "method": "item/started",
                "params": {
                    "threadId": session.session_id,
                    "turnId": turn_id,
                    "item": {"type": "contextCompaction", "id": "compact-1"},
                    "startedAtMs": 1,
                },
            },
            "compaction-completed": {
                "method": "item/completed",
                "params": {
                    "threadId": session.session_id,
                    "turnId": turn_id,
                    "item": {"type": "contextCompaction", "id": "compact-1"},
                    "completedAtMs": 2,
                },
            },
        }
        for event in events:
            await backend._handle_notification(notifications[event], client=client)
        session.interrupt_requested = requested
        await backend._handle_notification(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": session.session_id,
                    "turn": {
                        "id": turn_id,
                        "status": turn_status,
                        "error": turn_error,
                        "items": [{"type": "agentMessage", "id": "answer", "text": "状態: completed\n結果: 追送を反映した"}],
                    },
                },
            },
            client=client,
        )

        assert session.status == expected_status
        if case == "steered-then-completed":
            assert session.agent_message.endswith("追送を反映した")
        error = session.error
        reason = error.get(codex_notifications.STOP_REASON_KEY) if isinstance(error, dict) else None
        assert reason == expected_reason
        if expected_reason is not None:
            assert error[codex_notifications.STOP_EVIDENCE_KEY]
        if case == "after-compaction":
            assert "時間の前後" in error[codex_notifications.STOP_EVIDENCE_KEY]
        if case == "execution-error":
            assert error == turn_error
        assert not codex_notifications._TURN_COMPACTION_EVIDENCE
        await manager.close()
