import asyncio
import contextlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import codex, codex_replies, mcp_tools, service_io, state
from agent_toolkit._agents_server.codex_rpc import JsonRpcProcess
from agent_toolkit._agents_server.service_resources import ResourceBroker
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.codex_backend_support import _fake_app_server_manager, _wait_terminal

# pylint: disable=protected-access

pytestmark = [
    pytest.mark.usefixtures("agents_server_isolation", "codex_stable_plugin_roots", "own_process_tree"),
    pytest.mark.asyncio,
]


@pytest.mark.parametrize(
    ("scenario", "delivery", "mark"),
    [
        ("direct_unsent", "reply_failed", "not_delivered"),
        ("relay_loss", "reply_ambiguous", "unconfirmed"),
        ("matched", "reply_started", "accepted"),
        ("other_body", "reply_ambiguous", "unconfirmed"),
        ("other_body_before_read", "reply_ambiguous", "unconfirmed"),
        ("other_body_after_read", "reply_ambiguous", "unconfirmed"),
        ("lookup_failure", "reply_ambiguous", "unconfirmed"),
        ("other_id", "reply_ambiguous", "unconfirmed"),
        ("rpc_rejection", "reply_ambiguous", "unconfirmed"),
        ("duplicate", "reply_ambiguous", "unconfirmed"),
        ("early_completed", "reply_started", "accepted"),
        ("silent", "reply_started", "accepted"),
    ],
)
@pytest.mark.usefixtures("subscription_only_backend")
async def test_codex_reply_delivery(
    scenario: str,
    delivery: str,
    mark: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if scenario == "silent":
        monkeypatch.setattr(codex_replies, "REPLY_START_RESPONSE_TIMEOUT", 0.2)
    runtime = service_io.Runtime("G1", {"generation": "G1", "process": "test"}, ResourceBroker("G1"))
    scope = service_io.bind(runtime) if scenario == "relay_loss" else contextlib.nullcontext()
    with scope:
        async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, backend, fake):
            monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
            started = await manager.start("plan", "先の依頼", str(tmp_path))
            session_id = started["session_id"]
            session = await _wait_terminal(manager, session_id, fake)
            original_turn = session.turn_id
            client = backend._clients[session_id]
            original_count = len(fake.events("turn/start"))
            case = fake.log_path.with_suffix(".reply-scenario")
            if scenario == "direct_unsent":
                request = client.request

                async def close_before_request(method, params=None, **kwargs):
                    if method != "turn/start":
                        return await request(method, params, **kwargs)
                    monkeypatch.setattr(client, "request", request)
                    monkeypatch.setattr(client, "_closed", True)
                    try:
                        return await request(method, params, **kwargs)
                    finally:
                        monkeypatch.setattr(client, "_closed", False)

                monkeypatch.setattr(client, "request", close_before_request)
            elif scenario == "relay_loss":
                assert isinstance(client, service_io.CodexResource)
                case.write_text(scenario, encoding="utf-8")
                operation = client.resource.operation
                monkeypatch.setattr(client, "record_sent", lambda *_args: None)

                async def drop_relay_reply(name, **kwargs):
                    result = await operation(name, **kwargs)
                    arguments = kwargs.get("arguments", {})
                    if name == "call" and arguments.get("method") == "turn/start":
                        raise OSError("api_key=secret-value-not-for-diagnostics")
                    return result

                monkeypatch.setattr(client.resource, "operation", drop_relay_reply)
            else:
                case.write_text(scenario, encoding="utf-8")

            body = {"prompt": "同じ指示は2回送らない。", "delivery_id": "recovery-proof"}
            response = await mcp_tools.send_message(session_id, **body)
            assert response["delivery"] == delivery
            assert manager._deliveries().known(session_id, body["delivery_id"]) == mark
            turns = fake.events("turn/start")
            if scenario == "direct_unsent":
                assert response["delivery_evidence"]["stage"] == "before_send"
                assert len(turns) == original_count
                assert session.status == "completed" and session.turn_id == original_turn
                assert (await mcp_tools.send_message(session_id, **body))["delivery"] == "reply_started"
                assert len(fake.events("turn/start")) == original_count + 1
                assert manager._deliveries().known(session_id, body["delivery_id"]) == "accepted"
                assert (await mcp_tools.send_message(session_id, **body))["delivery"] == "reply_duplicate"
                await _wait_terminal(manager, session_id, fake)
            elif delivery == "reply_started":
                assert len(turns) == original_count + 1 and session.turn_id == turns[-1]["turn"]
                assert (await mcp_tools.send_message(session_id, **body))["delivery"] == "reply_duplicate"
                if scenario != "early_completed":
                    await _wait_terminal(manager, session_id, fake)
                assert session.status == "completed"
            else:
                assert len(turns) == original_count + 1
                shown = await mcp_tools.show_session(session_id)
                assert shown["status"] == "running"
                assert shown["turn_start"] == "ambiguous" and not shown["turn_id_known"]
                await manager.save_control_state()
                with pytest.raises(SystemExit, match="0"):
                    atk.main(["agents", "show", session_id])
                cli = json.loads(capsys.readouterr().out)
                assert cli["status"] == "running" and cli["turn_start"] == "ambiguous" and not cli["turn_id_known"]
                with pytest.raises(ActionableError, match="session is running"):
                    await mcp_tools.stop_session(session_id)
                assert (await mcp_tools.send_message(session_id, **body))["delivery"] == "reply_ambiguous"
                other = {**body, "delivery_id": "different-id"}
                assert (await mcp_tools.send_message(session_id, **other))["delivery"] == "reply_ambiguous"
                assert "書き込みの解放" in response["next_action"] and "本文が見つからないだけ" in response["next_action"]
                if scenario == "relay_loss":
                    assert "exception_type=OSError" in caplog.text
                    assert "transport=relay" in caplog.text and "sent_notice=False" in caplog.text
                    assert "secret-value-not-for-diagnostics" not in caplog.text
            assert len(fake.events("turn/start")) == original_count + 1


@pytest.mark.parametrize("stage", ["before_write", "after_write", "during_read"])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_caller_cancelled_in_each_delivery_stage(stage: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, backend, fake):
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        session_id = (await manager.start("plan", "初回", str(tmp_path)))["session_id"]
        await _wait_terminal(manager, session_id, fake)
        case = fake.log_path.with_suffix(".reply-scenario")
        case.write_text("matched" if stage == "during_read" else "silent", encoding="utf-8")
        boundary = asyncio.Event()
        if stage == "before_write":

            async def hold_reset(*_args):
                boundary.set()
                await asyncio.Future()

            monkeypatch.setattr(backend, "_reset_before_reply", hold_reset)
        elif stage == "during_read":
            client = backend._clients[session_id]
            request_rpc = client.request

            async def hold_read(method, params=None, **kwargs):
                if method == "thread/read":
                    boundary.set()
                    await asyncio.Future()
                return await request_rpc(method, params, **kwargs)

            monkeypatch.setattr(client, "request", hold_read)

        body = {"prompt": "完了前に応答を待つのをやめる指示", "delivery_id": "cancel-during-delivery"}
        request = asyncio.create_task(mcp_tools.send_message(session_id, **body))

        async def reached() -> None:
            if stage == "after_write":
                while len(fake.events("turn/start")) < 2:
                    await asyncio.sleep(0.01)
            else:
                await boundary.wait()

        marker = asyncio.create_task(reached())
        try:
            done, _ = await asyncio.wait({request, marker}, timeout=30, return_when=asyncio.FIRST_COMPLETED)
            if request in done:
                pytest.fail(f"{stage}: 取消前に送信が終了: {request.result()!r}")
            assert marker in done, f"{stage}: 境界に未到達、turn/start={len(fake.events('turn/start'))}"
            marker.result()
            shown = await mcp_tools.show_session(session_id)
            assert shown["status"] == ("running" if stage == "during_read" else "starting")
            with pytest.raises(ActionableError, match="session is running"):
                await mcp_tools.stop_session(session_id)
        finally:
            marker.cancel()
            request.cancel()
            await asyncio.gather(marker, request, return_exceptions=True)
        with pytest.raises(asyncio.CancelledError):
            await request
        if stage == "before_write":
            assert manager.sessions[session_id].status == "completed"
            assert len(fake.events("turn/start")) == 1
        else:
            assert manager._deliveries().known(session_id, body["delivery_id"]) == "unconfirmed"
            assert (await mcp_tools.send_message(session_id, **body))["delivery"] == "reply_ambiguous"
            assert (await mcp_tools.send_message(session_id, **{**body, "delivery_id": "other"}))[
                "delivery"
            ] == "reply_ambiguous"
            assert len(fake.events("turn/start")) == 2


@pytest.mark.parametrize("caller", ["initial", "cold_resume"])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_late_lifecycle_recovers_non_reply_turn(caller: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, _backend, fake):
        case = fake.log_path.with_suffix(".reply-scenario")
        if caller == "initial":
            case.write_text("late_lifecycle", encoding="utf-8")
            session_id = (await manager.start("plan", "初回の要求", str(tmp_path)))["session_id"]
        else:
            session_id = (await manager.start("plan", "初回の要求", str(tmp_path)))["session_id"]
            await _wait_terminal(manager, session_id, fake)
            assert await manager.stop(session_id) == {}
            case.write_text("late_lifecycle", encoding="utf-8")
            assert (await manager.send_message(session_id, "保持外から再開"))["delivery"] == "reply_ambiguous"

        session = manager.sessions[session_id]
        assert session.turn_start_ambiguous and not session.turn_id
        turn_id = fake.events("turn/start")[-1]["turn"]
        await fake.complete_turn(session_id, turn_id)
        async with asyncio.timeout(5):
            while not session.result_available:
                await asyncio.sleep(0.01)
        assert session.status == "completed" and session.turn_id == turn_id


@pytest.mark.parametrize("transport", ["direct", "relay"])
@pytest.mark.parametrize("observed", ["active", "completed"])
@pytest.mark.parametrize("disconnect", ["before_lookup", "after_lookup"])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_evidence_with_disconnected_reader(
    transport: str, observed: str, disconnect: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_replies, "REPLY_COMPLETION_READ_INTERVAL", 0.01)
    runtime = service_io.Runtime("G1", {"generation": "G1", "process": "test"}, ResourceBroker("G1"))
    scope = service_io.bind(runtime) if transport == "relay" else contextlib.nullcontext()
    with scope:
        async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, backend, fake):
            session_id = (await manager.start("plan", "先のturn", str(tmp_path)))["session_id"]
            session = await _wait_terminal(manager, session_id, fake)
            client = backend._clients[session_id]
            request = client.request
            reader_error = OSError("切断の対照")
            fake.log_path.with_suffix(".reply-scenario").write_text(f"reader_failed_{observed}", encoding="utf-8")

            async def stop_reader():
                reader_task = client._task if isinstance(client, service_io.CodexResource) else client._reader_task
                assert reader_task is not None
                reader_task.cancel()
                await asyncio.gather(reader_task, return_exceptions=True)
                assert reader_task.done()
                monkeypatch.setattr(client, "_reader_failure", reader_error)

            async def lose_reader(method, params=None, **kwargs):
                result = await request(method, params, **kwargs)
                if method == "turn/start" and disconnect == "before_lookup":
                    await stop_reader()
                return result

            monkeypatch.setattr(client, "request", lose_reader)
            prompt, delivery_id = "応答と元のreaderを失う追送", "lost-reader"
            assert (await manager.send_message(session_id, prompt, delivery_id=delivery_id))["delivery"] == "reply_started"
            assert session.turn_id == fake.events("turn/start")[-1]["turn"]
            assert manager._deliveries().known(session_id, delivery_id) == "accepted"
            if disconnect == "after_lookup":
                await stop_reader()
            await backend._handle_client_failure(reader_error, client)
            assert session.status == ("running" if observed == "active" else "completed")
            assert session.turn_completed == (observed == "completed")
            assert (await manager.send_message(session_id, prompt, delivery_id=delivery_id))["delivery"] == "reply_duplicate"
            if observed == "active":
                await fake.complete_turn(session_id, session.turn_id)
                async with asyncio.timeout(10):
                    while not session.result_available:
                        await asyncio.sleep(0.01)
                assert (await manager.wait())["status"] == "completed"
            assert session.status == "completed" and len(fake.events("turn/start")) == 2


async def test_reply_completion_does_not_replace_unreaped_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = state.SessionState("test-session", str(tmp_path))
    session.record_turn_started("verified-turn")
    session.codex_reply_reconciled = True
    backend = codex.AppServerManager({session.session_id: session})
    client = SimpleNamespace(reader_failure=ConnectionError("通知の切断"))
    backend._clients[session.session_id] = cast(JsonRpcProcess, client)
    reader = SimpleNamespace(
        request=AsyncMock(side_effect=ConnectionError("照会の切断")), close=AsyncMock(return_value=["停止未確認"])
    )
    launched = 0

    async def ensure_reader():
        nonlocal launched
        launched += 1
        assert launched == 1
        backend._unassigned_clients[id(reader)] = cast(JsonRpcProcess, reader)
        return reader

    monkeypatch.setattr(backend, "_ensure_client", ensure_reader)
    try:
        backend._schedule_reply_completion(session, client)
        await asyncio.gather(*backend._background_tasks)
        backend._schedule_reply_completion(session, client)
        await asyncio.gather(*backend._background_tasks)
        assert launched == 1
        assert list(backend._unassigned_clients.values()) == [reader]
        assert session.status == "running" and not session.turn_completed
        reader.close.assert_awaited_once()
    finally:
        reader.close.return_value = []
        await backend._discard_client(reader)
