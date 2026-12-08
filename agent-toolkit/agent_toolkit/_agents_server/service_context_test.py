# 保存完了と受付予約の内部境界を代用I/Oで検証する。
# pylint: disable=protected-access

import asyncio
import json
import os
import pathlib
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import (
    service_context,
    service_io,
    service_rpc,
    service_state,
    service_transport,
    service_turns,
)
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.state import SessionResumeState, SessionState
from agent_toolkit._common import effort_requests, process_identity, runtime_environment, session_registry, session_release


@pytest.mark.asyncio
async def test_short_lived_host_exit_does_not_close_running_conversation(tmp_path):
    from agent_toolkit._testing.agents_server_support import _manager_with_fake  # pylint: disable=import-outside-toplevel

    async with _manager_with_fake("codex") as (manager, backend):
        session = SessionState("child", str(tmp_path), status="running", engine="codex", turn_id="turn-1")
        manager.sessions[session.session_id] = session
        caller = runtime_environment.CallerContext({"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}, tmp_path)
        pool = service_context.ServiceManagers(state_root=tmp_path)
        host = cast(process_identity.ProcessIdentity, SimpleNamespace(exists=lambda: False))
        conversation = service_context.Conversation(manager, caller, hosts={12: host}, connections={"short-mcp"})
        pool.conversations["parent"] = conversation

        pool.disconnect("short-mcp")
        await pool._collect_disconnected_conversations()
        assert pool.conversations["parent"] is conversation
        assert session.status == "running"

        resumed = runtime_environment.CallerContext(
            {**caller.environment, "CODEX_THREAD_ID": "parent"}, tmp_path, connection_id="replacement-mcp"
        )
        with runtime_environment.bind(resumed):
            async with pool.scope(CallToolRequestParams(name="show")) as same_manager:
                assert same_manager is manager
                shown = await same_manager.show_session(session.session_id)
                assert shown["status"] == "running"
                sent = await same_manager.send_message(session.session_id, "続行")
                assert sent["delivery"] == "steered"
                [prompt] = backend.prompts
                assert "\n続行\n" in prompt
                killed = await same_manager.kill(session.session_id, timeout=0)
                assert killed["kill_requested"] is True
                assert backend.interrupt_calls == 1

        session.status = "completed"
        await pool._collect_disconnected_conversations()
        assert pool.conversations["parent"] is conversation
        pool.disconnect("replacement-mcp")
        await pool._collect_disconnected_conversations()
        assert "parent" not in pool.conversations


@pytest.mark.asyncio
async def test_disconnected_conversation_with_only_expired_sessions_is_closed_after_reconnect_grace(tmp_path):
    from agent_toolkit._testing.agents_server_support import _manager_with_fake  # pylint: disable=import-outside-toplevel

    async with _manager_with_fake("codex") as (manager, _backend):
        manager.expired_sessions["gone"] = SessionResumeState(
            "gone", str(tmp_path), None, None, "codex", status="completed", result_delivered=True
        )
        caller = runtime_environment.CallerContext({"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}, tmp_path)
        pool = service_context.ServiceManagers(state_root=tmp_path)
        host = cast(process_identity.ProcessIdentity, SimpleNamespace(exists=lambda: True))
        pool.conversations["parent"] = service_context.Conversation(manager, caller, hosts={12: host}, connections={"mcp"})

        await pool._collect_disconnected_conversations()
        assert "parent" in pool.conversations
        pool.disconnect("mcp")
        await pool._collect_disconnected_conversations()
        assert "parent" in pool.conversations, "再接続の猶予の間は保持する"
        pool.conversations["parent"].idle_since -= service_context._EXPIRED_ONLY_RECONNECT_GRACE_SECONDS
        await pool._collect_disconnected_conversations()
        assert "parent" not in pool.conversations


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_context_moved_after_its_connection_closed_is_closed(tmp_path):
    from agent_toolkit._agents_server.service_publication_test import _coordinator  # pylint: disable=import-outside-toplevel
    from agent_toolkit._agents_server.service_session_move import _caller_payload  # pylint: disable=import-outside-toplevel

    target = {
        "generation": "current",
        "epoch": 1,
        "server_instance": "isolated",
        "process": service_transport.process_identity(os.getpid()),
    }
    new = _coordinator(tmp_path / "services" / "agents-server", target)
    new._current = lambda: target
    new.projections._codec = service_state._StateCodec()
    caller = runtime_environment.CallerContext(
        {**os.environ, "CODEX_THREAD_ID": "moved-parent"}, tmp_path, connection_id="closed-in-old-generation"
    )
    async with new.managers:
        await new.accept_context(
            {
                "parent": "moved-parent",
                "caller": _caller_payload(caller),
                "source": "previous",
                "expired": {"kind": "dict", "items": {}},
                "stopped": {"kind": "dict", "items": {}},
            }
        )
        assert "moved-parent" in new.managers.conversations
        await new.managers._collect_disconnected_conversations()
        assert "moved-parent" not in new.managers.conversations


@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_child_released_by_retention_is_listed_as_expired_after_reconnect(tmp_path):
    from agent_toolkit._agents_server.service_publication_test import _coordinator  # pylint: disable=import-outside-toplevel

    parent, child = "0b8e4f7a-3c1d-4e2f-9a6b-7c5d4e3f2a10", "5d2c1b0a-9e8f-4a7b-8c6d-5e4f3a2b1c09"
    session_registry.publish(
        child,
        state=session_registry.PublicationState.RESULT_COMPLETED,
        cwd=str(tmp_path),
        turn_seq=1,
        codex_state_provider="state-provider",
        launcher_session_id=parent,
    )
    assert session_registry.release(child, reason="retention_expired")
    target = {
        "generation": "current",
        "epoch": 1,
        "server_instance": "isolated",
        "process": service_transport.process_identity(os.getpid()),
    }
    service = _coordinator(tmp_path / "services" / "agents-server", target)
    service._current = lambda: target
    caller = runtime_environment.CallerContext({**os.environ, "CODEX_THREAD_ID": parent}, tmp_path)
    async with service.managers:
        with runtime_environment.bind(caller):
            result = await service.call_tool(None, CallToolRequestParams(name="list", arguments={"include_terminated": True}))
    assert not result.is_error, result.content
    assert [(item["session_id"], item["status"]) for item in result.structured_content["sessions"]] == [(child, "expired")]


@pytest.mark.asyncio
async def test_effort_request_is_consumed_by_its_conversation_only(monkeypatch, tmp_path):
    first = SessionState(session_id="first", cwd=str(tmp_path), effort="low", model_type="chores")
    second = SessionState(session_id="second", cwd=str(tmp_path), effort="low", model_type="chores")
    first.effort_levels = second.effort_levels = ("low", "medium")
    request = tmp_path / "request.effort-request"
    packet = {"session_id": "second", "actor": "parent-second", "direction": "up", "deadline": time.monotonic() + 30}
    pending = [(request, packet)]
    responses = []
    applied = []
    finished = asyncio.Event()

    def respond(path, value):
        assert path == request
        responses.append(value)
        pending.clear()
        finished.set()

    original_read = pathlib.Path.read_text
    original_exists = pathlib.Path.exists
    record = session_registry.registry_directory(tmp_path) / "second.json"
    monkeypatch.setattr(
        pathlib.Path,
        "read_text",
        lambda path, *args, **kwargs: (
            json.dumps({session_registry.LAUNCHER_KEY: "parent-second"})
            if path == record
            else original_read(path, *args, **kwargs)
        ),
    )
    monkeypatch.setattr(pathlib.Path, "exists", lambda path: path == request or original_exists(path))
    monkeypatch.setattr(effort_requests, "pending", lambda **_kwargs: list(pending))
    monkeypatch.setattr(effort_requests, "respond", respond)
    monkeypatch.setattr(session_release, "process_requests", AsyncMock())

    async def apply(session, value):
        applied.append((session.session_id, value, runtime_environment.environment()["CALLER"]))

    def conversation(session, marker):
        manager = SimpleNamespace(
            sessions={session.session_id: session},
            _effort_catalog=AsyncMock(),
            _apply_effort=apply,
            _process_auto_resume=AsyncMock(return_value=False),
            save_control_state=AsyncMock(),
            refresh_control_heartbeat=AsyncMock(),
            save_session_state=AsyncMock(),
            _service_paused=set(),
        )
        caller = runtime_environment.CallerContext({"HOME": str(tmp_path), "CALLER": marker}, tmp_path)
        return service_context.Conversation(cast(service_context.AgentsServerManager, manager), caller)

    pool = service_context.ServiceManagers(state_root=tmp_path)
    pool.conversations.update(first=conversation(first, "first"), second=conversation(second, "second"))
    async with pool, asyncio.timeout(5):
        await finished.wait()
    assert applied == [("second", "medium", "second")]
    assert first.effort == "low" and second.effort == "medium"
    assert len(responses) == 1 and responses[0]["changed"] is True
    assert "error" not in responses[0]


@pytest.mark.asyncio
async def test_waiting_control_does_not_block_next_session_request(monkeypatch, tmp_path):
    first = SessionState("first", str(tmp_path), status="running", engine="codex")
    second = SessionState("second", str(tmp_path), status="running", engine="codex")
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    seen: list[str] = []
    waiting = [(tmp_path / "first.effort-request", {"session_id": "first"})]

    async def process(*_args, requests, **_kwargs):
        identifier = requests[0][1]["session_id"]
        seen.append(identifier)
        if identifier == "first":
            started.set()
            await release.wait()
        else:
            waiting.pop()
            finished.set()

    manager = SimpleNamespace(
        sessions={item.session_id: item for item in (first, second)},
        _pending_resumes={},
        _recovery_attempts={},
        _service_paused=set(),
        _effort_catalog=AsyncMock(),
        _apply_effort=AsyncMock(),
        save_control_state=AsyncMock(),
        refresh_control_heartbeat=AsyncMock(),
        save_session_state=AsyncMock(),
        _process_auto_resume=AsyncMock(return_value=False),
    )
    pool = service_context.ServiceManagers(state_root=tmp_path)
    pool.conversations["owner"] = service_context.Conversation(
        cast(service_context.AgentsServerManager, manager), runtime_environment.CallerContext({}, tmp_path)
    )
    monkeypatch.setattr(effort_requests, "pending", lambda **_kwargs: list(waiting))
    monkeypatch.setattr(service_context.effort_control, "process_requests", process)
    async with pool, asyncio.timeout(5):
        try:
            await started.wait()
            waiting.append((tmp_path / "second.effort-request", {"session_id": "second"}))
            await finished.wait()
            assert seen == ["first", "second"]
        finally:
            release.set()


@pytest.mark.asyncio
async def test_accepted_effort_is_drained_through_control_save(monkeypatch, tmp_path):
    gate = service_turns.TurnGate("old", {"generation": "old", "epoch": 1})
    saving = asyncio.Event()
    complete_save = asyncio.Event()
    applied = []
    pending = [(tmp_path / "same.effort-request", {"session_id": "child"})]

    async def process(*_args, **_kwargs):
        applied.append("child")
        pending.clear()

    async def save():
        saving.set()
        await complete_save.wait()

    manager = SimpleNamespace(
        sessions={"child": object()},
        _service_paused=set(),
        _effort_catalog=AsyncMock(),
        _apply_effort=AsyncMock(),
        save_control_state=save,
        refresh_control_heartbeat=AsyncMock(),
        save_session_state=AsyncMock(),
        _process_auto_resume=AsyncMock(return_value=False),
    )
    pool = service_context.ServiceManagers(state_root=tmp_path)
    pool.conversations["owner"] = service_context.Conversation(
        cast(service_context.AgentsServerManager, manager),
        runtime_environment.CallerContext({}, tmp_path),
        service_io.Runtime("old", {}, cast(service_io.ResourceBroker, None), gate=gate),
    )
    monkeypatch.setattr(effort_requests, "pending", lambda **_kwargs: list(pending))
    monkeypatch.setattr(service_context.effort_control, "process_requests", process)
    monkeypatch.setattr(session_release, "process_requests", AsyncMock())
    monitor = asyncio.create_task(pool._monitor())
    pause = None
    try:
        async with asyncio.timeout(3):
            await saving.wait()
            pause = asyncio.create_task(gate.pause_session("child"))
            await asyncio.sleep(0)
            assert not pause.done()
            complete_save.set()
            await pause
            assert applied == ["child"]
    finally:
        complete_save.set()
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)
        if pause is not None:
            await pause


@pytest.mark.asyncio
async def test_generations_distinguish_current_queried_and_retired(tmp_path):
    from agent_toolkit._agents_server.service_projection import ProjectionHub  # pylint: disable=import-outside-toplevel

    directory = tmp_path / "services/agents-server"
    hub = ProjectionHub("old", directory)
    registry = hub.registry
    alive = service_transport.process_identity(os.getpid())
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as killed:
        try:
            processes = {"gone": alive, "killed": service_transport.process_identity(killed.pid), "old": alive, "new": alive}
        finally:
            killed.kill()
    # Windowsは子プロセスのhandleを保持する間は終了済みのプロセスも開けるため、handleを閉じる。
    del killed
    for name, version in (("gone", "0.9.0"), ("killed", "0.9.5"), ("old", "1.0.0"), ("new", "1.0.1")):
        registry.reserve(name, tmp_path, version)
        registry.publish(name, endpoint=name, process=processes[name], server_instance=f"instance-{name}")
    registry.retire("gone", processes["gone"])
    managers = service_context.ServiceManagers(state_root=tmp_path, projections=hub)
    assert await managers.generations() == [
        {"generation": "old", "epoch": 3, "server_instance": "instance-old", "current": False, "queried": True},
        {"generation": "new", "epoch": 4, "server_instance": "instance-new", "current": True, "queried": False},
    ]


@pytest.mark.asyncio
async def test_monitor_ticks_do_not_enumerate_host_processes(monkeypatch, tmp_path):
    """常駐する管理サービスの周期処理は、待機中の会話があってもホスト全体のプロセスを列挙しない。

    周期処理の仕事量がホストのプロセス数に比例すると、常駐中のCPU使用が規模とともに増える。
    """
    import psutil  # pylint: disable=import-outside-toplevel

    from agent_toolkit._testing.agents_server_support import _manager_with_fake  # pylint: disable=import-outside-toplevel

    calls: list[str] = []

    def counting(name, original):
        def wrapper(*args, **kwargs):
            calls.append(name)
            return original(*args, **kwargs)

        return wrapper

    for name in ("process_iter", "pids"):
        monkeypatch.setattr(psutil, name, counting(name, getattr(psutil, name)))
    monkeypatch.setattr(psutil.Process, "children", counting("children", psutil.Process.children))
    async with _manager_with_fake("codex") as (manager, _backend):
        waiting = SessionState(session_id="waiting", cwd=str(tmp_path), status="running", engine="codex")
        manager.sessions["waiting"] = waiting
        caller = runtime_environment.CallerContext({"HOME": str(tmp_path)}, tmp_path)
        pool = service_context.ServiceManagers(state_root=tmp_path)
        pool.conversations["parent"] = service_context.Conversation(manager, caller)
        # 実サービスと同じく管理サービスの周期処理（世代移行の確認）を監視の毎巡へ登録する。
        # 周期処理が失敗すると自動再開まで進まないため、下の計数は周期処理の成功も含めて数える。
        target = {"generation": "G1", "epoch": 1, "process": "1:owner"}
        coordinator = ServiceCoordinator(target, tmp_path, pool, AsyncMock(), AsyncMock())
        monkeypatch.setattr(coordinator.registry, "current", lambda: target)
        assert getattr(pool.before_controls, "__self__", None) is coordinator
        ticks = []
        observed_agents = []
        original_resume = manager._process_auto_resume

        async def observe_load(active: int) -> None:
            observed_agents.append(active)

        pool.observe_load = observe_load

        async def counted(**kwargs):
            ticks.append(1)
            return await original_resume(**kwargs)

        monkeypatch.setattr(manager, "_process_auto_resume", counted)
        async with pool:
            async with asyncio.timeout(10):
                while len(ticks) < 3:
                    await asyncio.sleep(0.05)
        manager.sessions.pop("waiting", None)
    assert len(ticks) >= 3
    assert len(observed_agents) >= 3
    assert set(observed_agents) == {1}
    assert not calls


@pytest.mark.asyncio
async def test_monitor_keeps_saving_state_while_migration_check_fails(monkeypatch, tmp_path, caplog):
    """世代移行の確認が毎巡失敗しても状態保存は続け、自動再開だけを見送り、同じ失敗は1回だけ記録する。"""
    from agent_toolkit._testing.agents_server_support import _manager_with_fake  # pylint: disable=import-outside-toplevel

    async with _manager_with_fake("codex") as (manager, _backend):
        # 空の会話は監視の1巡目で閉じられるため、待機中のsessionを持たせる。
        manager.sessions["waiting"] = SessionState(session_id="waiting", cwd=str(tmp_path), status="running", engine="codex")
        caller = runtime_environment.CallerContext({"HOME": str(tmp_path)}, tmp_path)
        pool = service_context.ServiceManagers(state_root=tmp_path)
        pool.conversations["parent"] = service_context.Conversation(manager, caller)
        checks: list[int] = []
        saves: list[int] = []
        resumes: list[int] = []

        async def failing_check() -> bool:
            checks.append(1)
            if len(checks) > 2:
                return True
            raise RuntimeError("移譲先が応答しない")

        async def refresh_control_heartbeat() -> None:
            saves.append(len(checks))

        async def auto_resume(**_kwargs) -> bool:
            resumes.append(len(checks))
            return False

        pool.before_controls = failing_check
        monkeypatch.setattr(manager, "refresh_control_heartbeat", refresh_control_heartbeat)
        monkeypatch.setattr(manager, "_process_auto_resume", auto_resume)
        with caplog.at_level("INFO", logger=service_context._LOG.name):  # pylint: disable=protected-access
            async with pool:
                async with asyncio.timeout(10):
                    while not resumes:
                        await asyncio.sleep(0.05)
        manager.sessions.pop("waiting", None)
    assert saves and saves[0] == 1
    assert resumes and min(resumes) == 3
    failures = [record for record in caplog.records if "世代移行の確認が失敗しました" in record.getMessage()]
    assert len(failures) == 1
    assert "server_generations" in failures[0].getMessage() and "次の巡回" in failures[0].getMessage()
    assert any("連続失敗2回" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_monitor_advances_waits_quickly_but_checks_generation_once_per_second(monkeypatch, tmp_path):
    """自動再開の待ちは0.1秒ごとに進め、世代の確認と心拍は1秒ごとに留める。 pyfltr: allow-comment

    2026-12-08、euryaleで待ちのある間は監視の全体が0.1秒ごとに回り、世代の索引の照会が毎秒約56回になった。
    """
    from agent_toolkit._testing.agents_server_support import _manager_with_fake  # pylint: disable=import-outside-toplevel

    async with _manager_with_fake("codex") as (manager, _backend):
        manager.sessions["waiting"] = SessionState(session_id="waiting", cwd=str(tmp_path), status="running", engine="codex")
        caller = runtime_environment.CallerContext({"HOME": str(tmp_path)}, tmp_path)
        pool = service_context.ServiceManagers(state_root=tmp_path)
        pool.conversations["parent"] = service_context.Conversation(manager, caller)
        checks: list[float] = []
        resumes: list[float] = []
        heartbeats: list[float] = []
        loop = asyncio.get_running_loop()

        async def check() -> bool:
            checks.append(loop.time())
            return True

        async def refresh_control_heartbeat() -> None:
            heartbeats.append(loop.time())

        async def auto_resume(**_kwargs) -> bool:
            resumes.append(loop.time())
            return True

        pool.before_controls = check
        monkeypatch.setattr(manager, "refresh_control_heartbeat", refresh_control_heartbeat)
        monkeypatch.setattr(manager, "_process_auto_resume", auto_resume)
        async with pool:
            async with asyncio.timeout(10):
                while len(checks) < 3:
                    await asyncio.sleep(0.05)
        manager.sessions.pop("waiting", None)
    span = checks[-1] - checks[0]
    assert span >= 0.9 * (len(checks) - 1)
    assert len([moment for moment in resumes if checks[0] <= moment <= checks[-1]]) >= 10
    assert len(heartbeats) <= len(checks)


@pytest.mark.asyncio
async def test_monitor_stops_reading_release_request_past_deadline(monkeypatch, tmp_path):
    """2026-12-01、5〜8日前に期限を過ぎた解放要求8件を、全ての管理サービスが毎秒読み直していた。 pyfltr: allow-comment"""
    from agent_toolkit._common import registry_requests  # pylint: disable=import-outside-toplevel

    directory = session_registry.registry_directory(tmp_path)
    directory.mkdir(parents=True)
    expired = [directory / f"{index:032x}.release-request" for index in range(8)]
    for path in expired:
        registry_requests.write_request(
            path,
            {
                "version": 1,
                "session_id": "expired-child",
                "deadline": time.monotonic() - 3600,
                "owner": {"pid": 1, "create_time": 0.0},
            },
        )
    reads: list[pathlib.Path] = []
    ticks: list[int] = []
    original_payload = registry_requests.pending_payload
    original_pending = session_release.pending

    def counted_payload(path, response):
        reads.append(path)
        return original_payload(path, response)

    def counted_pending(state_root=None):
        ticks.append(1)
        return original_pending(state_root)

    monkeypatch.setattr(registry_requests, "pending_payload", counted_payload)
    monkeypatch.setattr(session_release, "pending", counted_pending)
    async with service_context.ServiceManagers(state_root=tmp_path):
        async with asyncio.timeout(10):
            while len(ticks) < 3:
                await asyncio.sleep(0.05)
    assert sorted(reads) == expired
    assert not any(path.exists() for path in expired)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("alive", "failure", "propagates"),
    [
        (False, FileNotFoundError(2, "受付先の発見記録だけが残る"), False),
        (True, FileNotFoundError(2, "起動途中で一時的に失敗"), True),
        (False, RuntimeError("受付先が拒否した"), True),
    ],
)
async def test_disconnect_forward_to_exited_current_is_not_an_error(monkeypatch, tmp_path, caplog, alive, failure, propagates):
    """終了済みの現行受付先への切断の転送の失敗だけを警告1行に留め、他の失敗は従来どおり伝える。  pyfltr: allow-comment"""
    pool = service_context.ServiceManagers(state_root=tmp_path)
    coordinator = ServiceCoordinator(
        {"generation": "G1", "epoch": 1, "process": "1:own"}, tmp_path, pool, AsyncMock(), AsyncMock()
    )
    current = {"generation": "G2", "epoch": 2, "process": "2:current"}
    monkeypatch.setattr(coordinator.registry, "current", lambda: current)
    requested: list[tuple] = []

    async def failing_request(target, operation, arguments, **_kwargs):
        requested.append((target["generation"], operation, arguments))
        raise failure

    monkeypatch.setattr(service_rpc, "request", failing_request)
    monkeypatch.setattr(service_transport, "process_alive", lambda identity: alive)
    caplog.set_level("DEBUG", logger="agent-toolkit.agents-server.service")
    if propagates:
        with pytest.raises(type(failure)):
            await coordinator.disconnect("conn-1")
        assert not [record for record in caplog.records if "切断の転送を省略" in record.getMessage()]
    else:
        await coordinator.disconnect("conn-1")
        records = [record for record in caplog.records if record.name == "agent-toolkit.agents-server.service"]
        assert len(records) == 1
        assert records[0].levelname == "WARNING"
        assert "G2" in records[0].getMessage()
    assert requested == [("G2", "disconnect", {"connection_id": "conn-1"})]


@pytest.mark.asyncio
async def test_disconnect_forwards_to_live_current_generation(monkeypatch, tmp_path):
    """現行受付が生きている通常の切断は従来どおり転送して成功する。自分が現行なら転送しない。  pyfltr: allow-comment"""
    pool = service_context.ServiceManagers(state_root=tmp_path)
    own = {"generation": "G1", "epoch": 1, "process": "1:own"}
    coordinator = ServiceCoordinator(own, tmp_path, pool, AsyncMock(), AsyncMock())
    current = {"generation": "G2", "epoch": 2, "process": "2:current"}
    monkeypatch.setattr(coordinator.registry, "current", lambda: current)
    requested: list[tuple] = []

    async def request(target, operation, arguments, **_kwargs):
        requested.append((target["generation"], operation, arguments))
        return {}

    monkeypatch.setattr(service_rpc, "request", request)
    await coordinator.disconnect("conn-1")
    current = own
    await coordinator.disconnect("conn-2")
    assert requested == [("G2", "disconnect", {"connection_id": "conn-1"})]


@pytest.mark.asyncio
async def test_late_teardown_of_replaced_connection_keeps_reconnected_registration(monkeypatch, tmp_path):
    """同じ接続識別子で再接続した後に旧接続の終了処理が遅れて実行されても、新しい接続の登録を消さない。  pyfltr: allow-comment

    実行中のツール呼び出しを待つ旧接続は、転送プロセスが再接続した後に終了処理へ進む。
    旧世代からの切断の転送も、受け取った世代に同じ識別子の接続が残る間は登録を消さない。
    """
    pool = service_context.ServiceManagers(state_root=tmp_path)
    own = {"generation": "G1", "epoch": 1, "process": "1:own"}
    coordinator = ServiceCoordinator(own, tmp_path, pool, AsyncMock(), AsyncMock())
    monkeypatch.setattr(coordinator.registry, "current", lambda: own)
    caller = runtime_environment.CallerContext({}, tmp_path)
    conversation = service_context.Conversation(cast(Any, SimpleNamespace()), caller, connections={"conn-1"})
    pool.conversations["parent"] = conversation
    old = coordinator.attach("conn-1")
    new = coordinator.attach("conn-1")

    await coordinator.detach("conn-1", old)
    await coordinator.detach("conn-1", old)
    assert conversation.connections == {"conn-1"}
    await coordinator.disconnect("conn-1")
    assert conversation.connections == {"conn-1"}
    await coordinator.detach("conn-1", new)
    assert not conversation.connections


@pytest.mark.asyncio
async def test_successor_with_running_transferred_child_is_not_collected(tmp_path):
    """稼働中の子を`transfer_ownership`で引き取った会話は、接続を失っても子が終わるまで残る。  pyfltr: allow-comment"""
    from agent_toolkit._agents_server import delegation_ownership, shared_roots, status_file  # pylint: disable=import-outside-toplevel
    from agent_toolkit._agents_server.manager import AgentsServerManager  # pylint: disable=import-outside-toplevel

    pool = service_context.ServiceManagers(state_root=tmp_path)
    for key in ("former", "next"):
        writer = status_file.StatusFileWriter({}, shared_roots.StatusFileIdentity(key, "root.json", None), state_root=tmp_path)
        caller = runtime_environment.CallerContext({"CLAUDE_CODE_SESSION_ID": key, "HOME": str(tmp_path)}, tmp_path)
        pool.conversations[key] = service_context.Conversation(AgentsServerManager(writer), caller, connections={f"mcp-{key}"})
    child = SessionState("child", str(tmp_path), engine="codex", turn_seq=1, announced=True, status="running")
    pool.conversations["former"].manager.sessions["child"] = child
    pool.conversations["former"].started_children.add("child")
    delegation_ownership.move("child", previous="former", successor="next", source=("former", "root.json"), root=tmp_path)
    successor = pool.conversations["next"]

    pool.disconnect("mcp-next")
    await pool._collect_disconnected_conversations()
    assert pool.conversations.get("next") is successor

    child.status = "completed"
    await pool._collect_disconnected_conversations()
    assert "next" not in pool.conversations
