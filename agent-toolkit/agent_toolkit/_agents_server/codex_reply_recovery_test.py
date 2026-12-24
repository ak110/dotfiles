import asyncio
import contextlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import codex, codex_replies, codex_rpc, codex_turns, mcp_tools, state
from agent_toolkit._agents_server.codex_rpc import JsonRpcProcess
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.codex_app_server_support import FakeAppServer
from agent_toolkit._testing.codex_backend_support import _fake_app_server_manager, _wait_terminal

pytestmark = [
    pytest.mark.usefixtures("agents_server_isolation", "codex_stable_plugin_roots", "own_process_tree"),
    pytest.mark.asyncio,
]


@pytest.mark.parametrize(
    ("scenario", "delivery", "mark"),
    [
        ("direct_unsent", "reply_failed", "not_delivered"),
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
    capsys: pytest.CaptureFixture[str],
) -> None:
    if scenario == "silent":
        monkeypatch.setattr(codex_replies, "REPLY_START_RESPONSE_TIMEOUT", 0.2)
    async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, backend, fake):
        manager_conversation.use(monkeypatch, manager)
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
            assert (await mcp_tools.show_session(session_id))["status"] == "running"
            assert session.codex_turn_start_fields() == {"turn_start": "ambiguous", "turn_id_known": False}
            with pytest.raises(ActionableError, match="session is running"):
                await mcp_tools.stop_session(session_id)
            assert (await mcp_tools.send_message(session_id, **body))["delivery"] == "reply_ambiguous"
            other = {**body, "delivery_id": "different-id"}
            assert (await mcp_tools.send_message(session_id, **other))["delivery"] == "reply_ambiguous"
            assert "書き込みの解放" in response["next_action"] and "本文が見つからないだけ" in response["next_action"]
        assert len(fake.events("turn/start")) == original_count + 1


@pytest.mark.parametrize("stage", ["before_write", "after_write", "during_read"])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_caller_cancelled_in_each_delivery_stage(stage: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, backend, fake):
        manager_conversation.use(monkeypatch, manager)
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
        while not session.result_available:
            await asyncio.sleep(0.01)
        assert session.status == "completed" and session.turn_id == turn_id


def _lose_turn_start_response(monkeypatch: pytest.MonkeyPatch, fake: FakeAppServer, *, by_caller: bool) -> None:
    original = JsonRpcProcess.request

    async def request(self: JsonRpcProcess, method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        if method != "turn/start":
            return await original(self, method, params, **kwargs)
        monkeypatch.setattr(JsonRpcProcess, "request", original)
        if not by_caller:
            with monkeypatch.context() as limited:
                limited.setattr(codex_rpc, "RESPONSE_TIMEOUT", 0.1)
                return await original(self, method, params, **kwargs)
        sent = len(fake.events("turn/start"))
        waiting = asyncio.create_task(original(self, method, params, **kwargs))
        while len(fake.events("turn/start")) == sent:
            await asyncio.sleep(0.01)
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        raise TimeoutError

    monkeypatch.setattr(JsonRpcProcess, "request", request)


@pytest.mark.parametrize("failure", ["exit", "hang", "hang_after_caller_gave_up"])
@pytest.mark.parametrize("caller", ["initial", "cold_resume", "reply"])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_turn_ends_when_its_app_server_never_responds(
    caller: str, failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, _backend, fake):
        monkeypatch.setattr(codex_turns, "SILENT_START_LIMIT", 0.1)
        case = fake.log_path.with_suffix(".reply-scenario")

        def break_server() -> None:
            case.write_text(failure.partition("_")[0], encoding="utf-8")
            if failure != "exit":
                _lose_turn_start_response(monkeypatch, fake, by_caller=failure != "hang")

        if caller == "initial":
            break_server()
            session_id = (await manager.start("plan", "初回の要求", str(tmp_path)))["session_id"]
        else:
            session_id = (await manager.start("plan", "初回の要求", str(tmp_path)))["session_id"]
            await _wait_terminal(manager, session_id, fake)
            if caller == "cold_resume":
                assert await manager.stop(session_id) == {}
            break_server()
            assert (await manager.send_message(session_id, "追送"))["delivery"] == "reply_ambiguous"
        session = manager.sessions[session_id]
        async with asyncio.timeout(30):
            while not session.result_available:
                await asyncio.sleep(0.01)
        assert session.status == "failed" and "App Server" in str(session.error)
        case.unlink()
        assert (await manager.send_message(session_id, "続き"))["delivery"] == "reply_started"
        await _wait_terminal(manager, session_id, fake)
        assert session_id in manager.sessions and manager.sessions[session_id].status == "completed"


@pytest.mark.parametrize("interruption", ["lookup_failed", "caller_cancelled"])
@pytest.mark.parametrize("server", ["silent", "ends_during_lookup", "early_completed", "hang"])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_reply_settles_after_its_first_lookup_is_lost(
    server: str, interruption: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, backend, fake):
        monkeypatch.setattr(codex_turns, "SILENT_START_LIMIT", 0.1)
        session_id = (await manager.start("plan", "初回", str(tmp_path)))["session_id"]
        await _wait_terminal(manager, session_id, fake)
        fake.log_path.with_suffix(".reply-scenario").write_text(
            "silent" if server == "ends_during_lookup" else server, encoding="utf-8"
        )
        _lose_turn_start_response(monkeypatch, fake, by_caller=True)
        looking_up = asyncio.Event()
        client = backend._clients[session_id]
        request = client.request

        async def end_during_lookup(method, params=None, **kwargs):
            response = await request(method, params, **kwargs)
            turn = {"id": fake.events("turn/start")[-1]["turn"], "status": "completed", "error": None, "items": []}
            await backend._handle_notification({"method": "turn/completed", "params": {"threadId": session_id, "turn": turn}})
            return response

        async def lose_lookup(method, params=None, **kwargs):
            if method != "thread/read":
                return await JsonRpcProcess.request(client, method, params, **kwargs)
            monkeypatch.setattr(client, "request", end_during_lookup if server == "ends_during_lookup" else request)
            looking_up.set()
            if interruption == "lookup_failed":
                raise TimeoutError
            return await asyncio.Future()

        monkeypatch.setattr(client, "request", lose_lookup)
        reply = asyncio.create_task(manager.send_message(session_id, "追送"))
        await looking_up.wait()
        if interruption == "caller_cancelled":
            reply.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reply
        else:
            assert (await reply)["delivery"] == "reply_ambiguous"
        session = manager.sessions[session_id]
        if server != "hang":
            async with asyncio.timeout(30):
                while not (session.turn_id if server == "silent" else session.result_available):
                    await asyncio.sleep(0.01)
            assert session.turn_id == fake.events("turn/start")[-1]["turn"]
            if server == "silent":
                await _wait_terminal(manager, session_id, fake)
            assert session.status == "completed"
        else:
            async with asyncio.timeout(30):
                while not session.result_available:
                    await asyncio.sleep(0.01)
            assert session.status == "failed" and "App Server" in str(session.error)


@pytest.mark.parametrize("observed", ["active", "completed", "slow_setup"])
@pytest.mark.parametrize("disconnect", ["before_lookup", "after_lookup"])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_evidence_with_disconnected_reader(
    observed: str, disconnect: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_replies, "REPLY_COMPLETION_READ_INTERVAL", 0.01)
    async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, backend, fake):
        session_id = (await manager.start("plan", "先のturn", str(tmp_path)))["session_id"]
        session = await _wait_terminal(manager, session_id, fake)
        client = backend._clients[session_id]
        request = client.request
        reader_error = OSError("切断の対照")
        scenario = "active" if observed == "slow_setup" else observed
        fake.log_path.with_suffix(".reply-scenario").write_text(f"reader_failed_{scenario}", encoding="utf-8")
        ready = asyncio.Event()
        finished = asyncio.Event()
        recover = backend._recover_reply_completion
        ensure = backend._ensure_client
        readers = []
        deadlines = []

        def timeout(seconds):
            deadlines.append(seconds)
            return asyncio.timeout(seconds)

        async def connect():
            if not session.codex_reply_completion_scheduled:
                return await ensure()
            if observed == "slow_setup" and deadlines[-1] < 5.2:
                raise TimeoutError
            reader = await ensure()
            readers.append(reader)
            ready.set()
            return reader

        async def recovery(*args):
            try:
                await recover(*args)
            finally:
                finished.set()
                ready.set()

        monkeypatch.setattr(codex_replies, "asyncio", SimpleNamespace(**(vars(asyncio) | {"timeout": timeout})))
        monkeypatch.setattr(backend, "_ensure_client", connect)
        monkeypatch.setattr(backend, "_recover_reply_completion", recovery)

        async def stop_reader():
            reader_task = client._reader_task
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
        turn_id = session.turn_id
        expected_lookup_deadlines = [state.SESSION_INITIALIZATION_TIMEOUT, 5] if disconnect == "before_lookup" else [5]
        recovery_start = 1 + len(expected_lookup_deadlines)
        assert deadlines[1:recovery_start] == expected_lookup_deadlines
        assert session.status == ("running" if scenario == "active" else "completed")
        assert session.turn_completed == (observed == "completed")
        assert (await manager.send_message(session_id, prompt, delivery_id=delivery_id))["delivery"] == "reply_duplicate"
        if scenario == "active":
            await asyncio.wait_for(ready.wait(), state.SESSION_INITIALIZATION_TIMEOUT + 5)
            assert readers and not finished.is_set()
            await fake.complete_turn(session_id, turn_id)
            await asyncio.wait_for(finished.wait(), 15)
            assert session.result_available and session.turn_id == turn_id
            assert (await manager_conversation.wait(manager))["status"] == "completed"
            assert deadlines[recovery_start] == state.SESSION_INITIALIZATION_TIMEOUT
            assert deadlines[recovery_start + 1 :] and set(deadlines[recovery_start + 1 :]) == {5}
            assert all(id(reader) not in backend._unassigned_clients for reader in readers)
        assert session.status == "completed" and len(fake.events("turn/start")) == 2


@pytest.mark.parametrize("case", ["slow_setup", "read_timeout"])
@pytest.mark.usefixtures("subscription_only_backend")
async def test_disconnected_started_reply_separates_setup_read_and_cleanup_timeouts(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _fake_app_server_manager(tmp_path, monkeypatch) as (manager, backend, fake):
        session_id = (await manager.start("plan", "先のturn", str(tmp_path)))["session_id"]
        session = await _wait_terminal(manager, session_id, fake)
        client = backend._clients[session_id]
        request = client.request
        reader_error = OSError("切断の対照")
        fake.log_path.with_suffix(".reply-scenario").write_text("reader_failed_completed", encoding="utf-8")
        ensure = backend._ensure_client
        discard = backend._discard_client
        deadlines: list[float] = []
        active_limits: list[float] = []
        cleanup_limits: list[list[float]] = []

        @contextlib.asynccontextmanager
        async def timeout(seconds: float):
            deadlines.append(seconds)
            active_limits.append(seconds)
            expire = case == "read_timeout" and len(deadlines) == 3
            try:
                async with asyncio.timeout(0 if expire else seconds):
                    yield
            finally:
                active_limits.pop()

        async def connect():
            # 接続準備が5秒超・初期化上限未満である状況を実時間待ちなしで再現する。  pyfltr: allow-comment
            if case == "slow_setup" and min(active_limits, default=0) <= codex_replies.REPLY_EVIDENCE_TIMEOUT:
                raise TimeoutError
            return await ensure()

        async def cleanup(reader):
            cleanup_limits.append(list(active_limits))
            return await discard(reader)

        async def lose_reader(method, params=None, **kwargs):
            result = await request(method, params, **kwargs)
            if method == "turn/start":
                reader_task = client._reader_task
                assert reader_task is not None
                reader_task.cancel()
                await asyncio.gather(reader_task, return_exceptions=True)
                monkeypatch.setattr(client, "_reader_failure", reader_error)
            return result

        monkeypatch.setattr(codex_replies, "asyncio", SimpleNamespace(**(vars(asyncio) | {"timeout": timeout})))
        monkeypatch.setattr(backend, "_ensure_client", connect)
        monkeypatch.setattr(backend, "_discard_client", cleanup)
        monkeypatch.setattr(client, "request", lose_reader)

        result = await manager.send_message(session_id, "切断後の追送", delivery_id=f"disconnected-{case}")
        assert deadlines[:3] == [
            codex_replies.REPLY_START_RESPONSE_TIMEOUT,
            state.SESSION_INITIALIZATION_TIMEOUT,
            codex_replies.REPLY_EVIDENCE_TIMEOUT,
        ]
        assert cleanup_limits == [[]]
        if case == "slow_setup":
            assert result["delivery"] == "reply_started"
            assert session.status == "completed"
        else:
            assert result["delivery"] == "reply_ambiguous"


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


@pytest.mark.parametrize("case", ["setup_timeout", "read_timeout", "new_client", "new_turn", "missing"])
async def test_reply_recovery_without_completion(case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = state.SessionState("test-session", str(tmp_path))
    session.record_turn_started("verified-turn")
    backend = codex.AppServerManager({session.session_id: session})
    client = SimpleNamespace(reader_failure=ConnectionError("通知の切断"))
    backend._clients[session.session_id] = cast(JsonRpcProcess, client)
    monkeypatch.setattr(codex_replies, "REPLY_COMPLETION_READ_INTERVAL", 0)
    deadlines = []
    closes_at_launch = []

    def timeout(seconds):
        deadlines.append(seconds)
        expire = (case == "setup_timeout" and len(deadlines) == 1) or (case == "read_timeout" and len(deadlines) == 2)
        return asyncio.timeout(0 if expire else seconds)

    async def read(method, params):
        await asyncio.sleep(0)
        if case == "new_client":
            backend._clients.pop(session.session_id)
        elif case == "new_turn":
            session.record_turn_started("other-turn")
        elif case == "missing":
            if reader.request.await_count == 1:
                return {}
            backend._clients.pop(session.session_id)
        turn = {"id": "verified-turn", "status": "completed", "items": []}
        return {"thread": {"id": session.session_id, "turns": [turn]}}

    reader = SimpleNamespace(request=AsyncMock(side_effect=read), close=AsyncMock(return_value=[]))

    async def connect():
        closes_at_launch.append(reader.close.await_count)
        await asyncio.sleep(0)
        if len(closes_at_launch) > 1:
            raise TimeoutError
        return reader

    notify = AsyncMock()
    monkeypatch.setattr(codex_replies, "asyncio", SimpleNamespace(**(vars(asyncio) | {"timeout": timeout})))
    monkeypatch.setattr(backend, "_handle_notification", notify)
    monkeypatch.setattr(backend, "_ensure_client", connect)
    await backend._recover_reply_completion(session, client, session.turn_id)
    notify.assert_not_awaited()
    assert not session.turn_completed and not session.result_available
    assert closes_at_launch == ([0, 1] if case == "read_timeout" else [0])
    assert deadlines[0] == state.SESSION_INITIALIZATION_TIMEOUT
    if case == "setup_timeout":
        reader.request.assert_not_awaited()
        reader.close.assert_not_awaited()
    else:
        assert deadlines[1] == 5
        reader.request.assert_awaited_with("thread/read", {"threadId": session.session_id, "includeTurns": True})
        assert reader.request.await_count == (2 if case == "missing" else 1)
        reader.close.assert_awaited_once()
