"""`_agents_server/manager_registry.py`の振る舞いを検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
import contextlib
import datetime
import json
import os
import pathlib
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    agents_wait,
    logging_config,
    resume_waits,
    retained_results,
    service_transport,
    session_listing,
    shared_layout,
    shared_roots,
    state,
    status_file,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import registry_forwarding, service_alive, session_registry, state_paths
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.agents_server_support import (
    FakeBackend,
    ThreadReadBackend,
    _complete,
    _install_backend,
    _manager_with_fake,
    _publish_orphaned_codex,
    _show_through_tool,
    exited_process_identity,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["codex", "claude", "agy"])
async def test_close_publishes_running_session_as_interrupted_for_restart(
    engine: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """実行中sessionを持つマネージャーの停止で登録簿と結果ファイルへ終了を公開し、別のマネージャーが再開できる。

    停止時に公開しないと登録簿が`running`のまま残り、再起動後の`show`・`send_message`が実行中の可能性として拒否し続け、
    委譲元の`atk agents wait`も待機上限での終了を繰り返す。
    """
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    writer = status_file.StatusFileWriter({}, shared_roots.StatusFileIdentity("root-session", "root.json", None))
    async with server_manager.AgentsServerManager(writer) as manager:
        _install_backend(manager, engine, FakeBackend(manager.sessions, engine))
        writer.activate()
        session_id = f"{engine}-closing"
        running = state.SessionState(session_id, str(tmp_path), engine=engine, turn_seq=1, publish_registry=True)
        state.initialize_turn(running)
        running.turn_id = "turn-9"
        running.announced = True
        manager.sessions[session_id] = running
        running.touch()
        await running.drain_registration()
        assert session_registry.resolve(session_id).state is session_registry.Resolution.RUNNING

        await manager.close()

        resolution = session_registry.resolve(session_id)
        assert resolution.state is session_registry.Resolution.TERMINAL
        assert resolution.resume_info is not None and resolution.resume_info.status == "interrupted"
        # 再起動後の引き継ぎが`thread/read`の元turnと比べられるよう、Codexのturn識別子も登録簿へ残す。
        assert resolution.resume_info.turn_id == "turn-9"
        assert retained_results.read_retained_result("root-session", session_id, tmp_path) is not None
        assert agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": "root-session"}, state_root=tmp_path) == 0

        async with _manager_with_fake(engine) as (restarted, backend):
            assert (await _show_through_tool(monkeypatch, restarted, session_id))["status"] == "interrupted"
            response = await restarted.send_message(session_id, "続行")
            assert response["delivery"] == "reply_started"
            assert backend.resume_calls == [session_id]
            await restarted.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("turn_id", "turns", "status"),
    [
        ("turn-2", [("turn-1", "completed"), ("turn-2", "interrupted")], "interrupted"),
        ("turn-1", [("turn-1", "completed")], "completed"),
        (None, [("turn-1", "completed"), ("turn-2", "interrupted")], "running"),
    ],
    ids=["recorded-turn", "single-turn", "legacy-record-all-terminal"],
)
async def test_orphaned_codex_record_is_taken_over_when_turn_has_ended(
    turn_id: str | None,
    turns: list[tuple[str, str]],
    status: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    session_id = "01a0f920-43f0-7cb3-b1e6-e06cd9bb7cad"
    _publish_orphaned_codex(monkeypatch, tmp_path, session_id, turn_id)
    async with server_manager.AgentsServerManager(None) as manager:
        backend = ThreadReadBackend(manager.sessions, turns)
        _install_backend(manager, "codex", backend)

        if turn_id is None:
            with pytest.raises(ActionableError, match="still running"):
                await _show_through_tool(monkeypatch, manager, session_id)
            resolution = session_registry.resolve(session_id)
            assert resolution.state is session_registry.Resolution.RUNNING
            assert not backend.resume_calls
            return
        assert (await _show_through_tool(monkeypatch, manager, session_id))["status"] == status
        resolution = session_registry.resolve(session_id)
        assert resolution.state is session_registry.Resolution.TERMINAL
        assert resolution.resume_info is not None and resolution.resume_info.status == status

        response = await manager.send_message(session_id, "続行")
        assert response["delivery"] == "reply_started"
        assert backend.resume_calls == [session_id]
        await manager.close()


_ORPHANED_SESSION_ID = "a0278936-c56f-4a22-9f34-2a5683019a57"


def _publish_record_with_processes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    engine: str,
    processes: tuple[session_registry.ProcessIdentity, ...],
    *,
    root: str | None = None,
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    session_registry.publish(
        _ORPHANED_SESSION_ID,
        state=session_registry.PublicationState.PENDING_RUNNING,
        engine=engine,
        cwd=str(tmp_path),
        turn_seq=2,
        processes=processes,
        owner_root_session_id=root,
    )


@pytest.mark.parametrize("projection", ["direct", "aggregate", "legacy-aggregate"])
def test_cli_list_projects_interruption_without_publishing_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], projection: str
) -> None:
    ended = exited_process_identity()
    root = "orphan-list-root"
    _publish_record_with_processes(monkeypatch, tmp_path, "claude", (ended, ended), root=root)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", root)
    monkeypatch.setenv("AI_AGENT", "1")
    directory = shared_layout.status_directory(root)
    directory.mkdir(parents=True)
    writer = session_registry.owner_process()
    assert writer is not None
    if projection == "legacy-aggregate":
        registry = GenerationRegistry(tmp_path / "services" / "agents-server")
        registry.reserve("fixture", tmp_path, "2.355.0.13619")
        registry.publish("fixture", endpoint="fixture", process=service_transport.process_identity(writer.pid))
    writer_alive = projection == "direct"
    (directory / "root.json").write_text(
        json.dumps(
            {
                "version": 1,
                "heartbeat_at": datetime.datetime.now(datetime.UTC).isoformat(),
                "writer_process": session_registry.process_payload(writer),
                **({"aggregate_projection": True} if projection == "aggregate" else {}),
                "sessions": [{"session_id": _ORPHANED_SESSION_ID, "status": "running", "turn_seq": 2}],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list", "--include-terminated"])
    output = json.loads(capsys.readouterr().out)
    [row] = [row for row in output["sessions"] if row["session_id"] == _ORPHANED_SESSION_ID]
    assert row["status"] == ("running" if writer_alive else "interrupted")
    assert session_listing.activity_summary([row])["running"] == int(writer_alive)
    if not writer_alive:
        assert row["error"]["interruptionReason"] == session_registry.OWNER_PROCESSES_EXITED
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "list"])
    output = json.loads(capsys.readouterr().out)
    assert any(row["session_id"] == _ORPHANED_SESSION_ID for row in output["sessions"]) is writer_alive
    assert session_registry.resolve(_ORPHANED_SESSION_ID).inferred_terminal


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "race",
    [
        None,
        "legacy-aggregate",
        "writer",
        "claim",
        "next-turn",
        "executor",
        pytest.param("marker", marks=pytest.mark.skipif(os.name == "nt", reason="POSIXの生存印")),
    ],
)
async def test_stop_releases_only_the_same_confirmed_orphan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, race: str | None
) -> None:
    ended = exited_process_identity()
    if race == "marker":
        ended = session_registry.ProcessIdentity(ended.pid, ended.create_time, "linux:fixture:987")
    owner = session_registry.owner_process()
    assert owner is not None
    prior_owner = registry_forwarding.PublicationIdentity(ended, "old-server", None)
    with registry_forwarding.bind(None, owner=prior_owner):
        _publish_record_with_processes(monkeypatch, tmp_path, "claude", (ended, ended), root="old-owner-root")
    with contextlib.ExitStack() as marks:
        async with server_manager.AgentsServerManager(None) as manager:
            release = session_registry.release

            def before_release(identifier: str, **kwargs: Any) -> bool:
                if race == "claim":
                    assert session_registry.claim_resume(_ORPHANED_SESSION_ID, 2)
                elif race == "next-turn" or race == "executor":
                    with registry_forwarding.bind(None):
                        session_registry.publish(
                            _ORPHANED_SESSION_ID,
                            state=session_registry.PublicationState.PENDING_RUNNING,
                            engine="claude",
                            cwd=str(tmp_path),
                            turn_seq=3 if race == "next-turn" else 2,
                            processes=(ended, owner),
                        )
                elif race in ("writer", "legacy-aggregate"):
                    if race == "legacy-aggregate":
                        registry = GenerationRegistry(tmp_path / "services" / "agents-server")
                        registry.reserve("fixture", tmp_path, "2.355.0.13619")
                        registry.publish("fixture", endpoint="fixture", process=service_transport.process_identity(owner.pid))
                    directory = shared_layout.status_directory("old-owner-root")
                    directory.mkdir(parents=True)
                    (directory / "root.json").write_text(
                        json.dumps(
                            {
                                "version": 1,
                                "writer_process": session_registry.process_payload(owner),
                                "sessions": [{"session_id": _ORPHANED_SESSION_ID, "status": "running", "turn_seq": 2}],
                            }
                        ),
                        encoding="utf-8",
                    )
                elif race == "marker":
                    marks.enter_context(
                        service_alive.hold(tmp_path / "services" / "agents-server-isolated-test", f"{ended.pid}:987")
                    )
                return release(identifier, **kwargs)

            monkeypatch.setattr(session_registry, "release", before_release)
            with registry_forwarding.bind(None, owner=registry_forwarding.PublicationIdentity(owner, "new-server", None)):
                if race in (None, "legacy-aggregate"):
                    assert await manager.stop(_ORPHANED_SESSION_ID) == {}
                else:
                    with pytest.raises(ActionableError, match="停止を拒否"):
                        await manager.stop(_ORPHANED_SESSION_ID)
    result = session_registry.resolve(_ORPHANED_SESSION_ID)
    if race in (None, "legacy-aggregate"):
        assert result.state is session_registry.Resolution.RELEASED
        assert result.released_reason == "stopped"
        assert result.resume_info is not None and result.resume_info.status == "interrupted"
        assert result.interrupted_turns[-1].reason == session_registry.OWNER_PROCESSES_EXITED
    else:
        assert result.state is not session_registry.Resolution.RELEASED


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex", "agy"])
async def test_record_whose_owner_and_executor_exited_is_interrupted_on_every_path(
    engine: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _publish_record_with_processes(monkeypatch, tmp_path, engine, (exited_process_identity(), exited_process_identity()))
    record = session_registry.registry_directory() / f"{_ORPHANED_SESSION_ID}.json"
    assert json.loads(record.read_text(encoding="utf-8"))["terminal"] is False

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "show", _ORPHANED_SESSION_ID])
    shown_by_cli = json.loads(capsys.readouterr().out)
    assert shown_by_cli["status"] == "interrupted"
    assert shown_by_cli["error"]["interruptionReason"] == session_registry.OWNER_PROCESSES_EXITED

    assert json.loads(record.read_text(encoding="utf-8"))["terminal"] is False

    async with _manager_with_fake("claude") as (parent_manager, parent_backend):
        parent = state.SessionState("parent-session", str(tmp_path), engine="claude")
        parent.live_child_session_ids.add(_ORPHANED_SESSION_ID)
        resume_waits.begin_auto_resume_wait(
            parent, {"status": "completed", "agent_message": f"待機中: {_ORPHANED_SESSION_ID}", "error": None}
        )
        parent_manager.sessions[parent.session_id] = parent
        await parent_manager._advance_child_session_wait(parent)
        assert _ORPHANED_SESSION_ID not in parent.live_child_session_ids
        assert any(f"終了したsession/thread: {_ORPHANED_SESSION_ID}" in prompt for prompt in parent_backend.prompts)
        await parent_manager.close()

        async with server_manager.AgentsServerManager(None) as manager:
            backend = ThreadReadBackend(manager.sessions, None) if engine == "codex" else FakeBackend(manager.sessions, engine)
            _install_backend(manager, engine, backend)

            shown = await _show_through_tool(monkeypatch, manager, _ORPHANED_SESSION_ID)
            assert shown["status"] == "interrupted"
            assert shown["error"]["interruptionReason"] == session_registry.OWNER_PROCESSES_EXITED
            published = json.loads(record.read_text(encoding="utf-8"))
            assert published["terminal"] is True and published["status"] == "interrupted"
            assert published["interruption"] == session_registry.OWNER_PROCESSES_EXITED

            response = await manager.send_message(_ORPHANED_SESSION_ID, "続行")
            assert response["delivery"] == "reply_started"
            assert backend.resume_calls == [_ORPHANED_SESSION_ID]
            if isinstance(backend, ThreadReadBackend):
                assert not backend.read_calls
            await manager.close()


@pytest.mark.asyncio
async def test_record_with_a_live_recorded_process_keeps_running_on_every_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    owner = session_registry.owner_process()
    assert owner is not None
    _publish_record_with_processes(monkeypatch, tmp_path, "claude", (exited_process_identity(), owner))

    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "show", _ORPHANED_SESSION_ID])
    shown_by_cli = json.loads(capsys.readouterr().out)
    assert shown_by_cli["status"] == "running"
    assert shown_by_cli["ownership"] == "owner_lost"

    async with _manager_with_fake("claude") as (parent_manager, parent_backend):
        parent = state.SessionState("parent-session", str(tmp_path), engine="claude")
        parent.live_child_session_ids.add(_ORPHANED_SESSION_ID)
        resume_waits.begin_auto_resume_wait(
            parent, {"status": "completed", "agent_message": f"待機中: {_ORPHANED_SESSION_ID}", "error": None}
        )
        parent_manager.sessions[parent.session_id] = parent
        await parent_manager._advance_child_session_wait(parent)
        assert _ORPHANED_SESSION_ID in parent.live_child_session_ids
        assert not parent_backend.prompts
        await parent_manager.close()

        async with server_manager.AgentsServerManager(None) as manager:
            backend = FakeBackend(manager.sessions, "claude")
            _install_backend(manager, "claude", backend)
            shown = await _show_through_tool(monkeypatch, manager, _ORPHANED_SESSION_ID)
            assert shown["status"] == "running"
            assert shown["ownership"] == "owner_lost"
            with pytest.raises(ValueError, match="error.recovery=owner_lost"):
                await manager.send_message(_ORPHANED_SESSION_ID, "続行")
            assert session_registry.resolve(_ORPHANED_SESSION_ID).state is session_registry.Resolution.RUNNING
            assert not backend.resume_calls
            await manager.close()


_DEAD_SERVER = "20261018T111410000000Z-4242-0a0b0c0d"


_NEXT_SERVER = "20261018T120000000000Z-4343-1a1b1c1d"


def _record_dead_server_diagnostics(tmp_path: pathlib.Path) -> pathlib.Path:
    path = logging_config.instance_path(_DEAD_SERVER, tmp_path)
    logging_config.append_instance_event(path, writer="server", event="started", pid=4242)
    logging_config.append_instance_event(path, writer="server", event="signal_received", signal="SIGTERM")
    return path


def _publish_dead_owner_record(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, engine: str) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(session_registry, "_OWNER_SERVER_INSTANCE", _DEAD_SERVER)
    session_registry.publish(
        _ORPHANED_SESSION_ID,
        state=session_registry.PublicationState.PENDING_RUNNING,
        engine=engine,
        cwd=str(tmp_path),
        turn_seq=2,
        processes=(exited_process_identity(), exited_process_identity()),
        launch_info=session_registry.LaunchInfo(label="worker", prompt="作業する"),
    )
    monkeypatch.setattr(session_registry, "_OWNER_SERVER_INSTANCE", _NEXT_SERVER)


def _cli_show(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "show", _ORPHANED_SESSION_ID])
    return json.loads(capsys.readouterr().out)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex", "agy"])
async def test_interrupted_show_references_server_diagnostics(
    engine: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    diagnostics_path = _record_dead_server_diagnostics(tmp_path)
    _publish_dead_owner_record(monkeypatch, tmp_path, engine)
    expected = {
        "server_instance": _DEAD_SERVER,
        "turn_seq": 2,
        "path": str(diagnostics_path),
        "status": "collected",
    }

    by_cli = _cli_show(capsys)["error"]
    assert by_cli["interruptionReason"] == session_registry.OWNER_PROCESSES_EXITED
    assert {key: by_cli["diagnostics"][key] for key in expected} == expected
    assert f"sed -n '1,200p' -- {diagnostics_path}" in by_cli["diagnostics"]["next_action"]

    async with server_manager.AgentsServerManager(None) as manager:
        backend = ThreadReadBackend(manager.sessions, None) if engine == "codex" else FakeBackend(manager.sessions, engine)
        _install_backend(manager, engine, backend)
        by_mcp = (await _show_through_tool(monkeypatch, manager, _ORPHANED_SESSION_ID))["error"]
        assert by_mcp["interruptionReason"] == session_registry.OWNER_PROCESSES_EXITED
        assert {key: by_mcp["diagnostics"][key] for key in expected} == expected
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex", "agy"])
async def test_interrupted_turn_reference_survives_resume_and_release(
    engine: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    diagnostics_path = _record_dead_server_diagnostics(tmp_path)
    _publish_dead_owner_record(monkeypatch, tmp_path, engine)
    expected = [{"turn_seq": 2, "interruptionReason": "owner_processes_exited", "server_instance": _DEAD_SERVER}]

    def summary(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "turn_seq": turn["turn_seq"],
                "interruptionReason": turn["interruptionReason"],
                "server_instance": turn["diagnostics"]["server_instance"],
            }
            for turn in turns
        ]

    async with server_manager.AgentsServerManager(None) as manager:
        backend = ThreadReadBackend(manager.sessions, None) if engine == "codex" else FakeBackend(manager.sessions, engine)
        backend.publish_registry = True
        _install_backend(manager, engine, backend)
        await _show_through_tool(monkeypatch, manager, _ORPHANED_SESSION_ID)
        response = await manager.send_message(_ORPHANED_SESSION_ID, "続行")
        assert response["delivery"] == "reply_started"
        resumed = manager.sessions[_ORPHANED_SESSION_ID]
        await resumed.drain_registration()
        assert session_registry.resolve(_ORPHANED_SESSION_ID).server_instance == _NEXT_SERVER

        shown = await _show_through_tool(monkeypatch, manager, _ORPHANED_SESSION_ID)
        assert summary(shown["interrupted_turns"]) == expected
        assert shown["interrupted_turns"][0]["diagnostics"]["path"] == str(diagnostics_path)
        assert summary(_cli_show(capsys)["interrupted_turns"]) == expected

        _complete(resumed, message="再開後の結果")
        resumed.touch()
        await resumed.drain_registration()
        await manager.stop(_ORPHANED_SESSION_ID)
        assert session_registry.resolve(_ORPHANED_SESSION_ID).state is session_registry.Resolution.RELEASED
        assert summary(_cli_show(capsys)["interrupted_turns"]) == expected

        async with server_manager.AgentsServerManager(None) as restarted:
            restored = await _show_through_tool(monkeypatch, restarted, _ORPHANED_SESSION_ID)
            assert summary(restored["interrupted_turns"]) == expected
            assert restored["interrupted_turns"][0]["diagnostics"]["path"] == str(diagnostics_path)
            await manager.close()
            await restarted.close()


@pytest.mark.asyncio
async def test_legacy_interruption_reports_not_collected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(session_registry, "_OWNER_SERVER_INSTANCE", None)
    _publish_record_with_processes(monkeypatch, tmp_path, "claude", (exited_process_identity(),))
    legacy = _cli_show(capsys)["error"]["diagnostics"]
    assert legacy["status"] == "not_collected"
    assert legacy["server_instance"] is None and legacy["path"] is None

    logging_config.append_instance_event(
        logging_config.instance_path(_DEAD_SERVER, tmp_path), writer="server", event="started", pid=1
    )
    _publish_dead_owner_record(monkeypatch, tmp_path, "claude")
    assert _cli_show(capsys)["error"]["diagnostics"]["status"] == "incomplete"


@pytest.mark.asyncio
async def test_force_kill_finalizes_dead_executor_record_with_live_shared_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    owner = session_registry.owner_process()
    assert owner is not None and owner.exists()
    _publish_record_with_processes(monkeypatch, tmp_path, "claude", (owner, exited_process_identity()))
    assert session_registry.resolve(_ORPHANED_SESSION_ID).state is session_registry.Resolution.RUNNING
    async with _manager_with_fake("claude") as (manager, backend):
        response = await manager.kill(_ORPHANED_SESSION_ID, force=True)
        assert response["status"] == "interrupted"
        assert (await manager.show_session(_ORPHANED_SESSION_ID))["status"] == "interrupted"
        assert (await manager.send_message(_ORPHANED_SESSION_ID, "続行"))["delivery"] == "reply_started"
        assert backend.resume_calls == [_ORPHANED_SESSION_ID]
        assert owner.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [False, True])
async def test_stop_after_kill_of_exited_generation(tmp_path: pathlib.Path, terminal: bool) -> None:
    ended = exited_process_identity()
    prior = registry_forwarding.PublicationIdentity(ended, "old-server", None)
    with registry_forwarding.bind(None, owner=prior):
        session_registry.publish(
            _ORPHANED_SESSION_ID,
            state=(
                session_registry.PublicationState.RESULT_COMPLETED
                if terminal
                else session_registry.PublicationState.PENDING_RUNNING
            ),
            engine="claude",
            cwd=str(tmp_path),
            turn_seq=2,
            processes=(ended, ended),
        )
    identity = registry_forwarding.PublicationIdentity(session_registry.owner_process(), "new-server", None)
    with registry_forwarding.bind(None, owner=identity):
        async with server_manager.AgentsServerManager(None) as manager:
            response = await manager.kill(_ORPHANED_SESSION_ID)
            assert response["status"] == ("completed" if terminal else "interrupted")
            assert await manager.stop(_ORPHANED_SESSION_ID) == {}
    result = session_registry.resolve(_ORPHANED_SESSION_ID)
    assert result.state is session_registry.Resolution.RELEASED
    assert result.resume_info is not None and result.resume_info.status == response["status"]


@pytest.mark.asyncio
async def test_stop_idle_claude_after_owner_task_and_cli_exit(tmp_path: pathlib.Path) -> None:
    from agent_toolkit._agents_server.claude import ClaudeServerManager

    async with server_manager.AgentsServerManager(None) as manager:
        backend = ClaudeServerManager(manager.sessions)
        _install_backend(manager, "claude", backend)
        session = state.SessionState(_ORPHANED_SESSION_ID, str(tmp_path), engine="claude", turn_seq=2, publish_registry=True)
        manager.sessions[session.session_id] = session
        session.status = "running"
        session.executor_process = exited_process_identity()
        session.touch()
        await session.drain_registration()
        session.updated_at = "2026-01-01T00:00:00+00:00"
        session.live_child_session_ids.add("child")
        with pytest.raises(ActionableError, match="session is running"):
            await manager.stop(session.session_id)
        session.live_child_session_ids.clear()
        session.executor_process = session_registry.owner_process()
        with pytest.raises(ActionableError, match="session is running"):
            await manager.stop(session.session_id)
        session.executor_process = exited_process_identity()
        assert await manager.stop(session.session_id) == {}
        assert session_registry.resolve(session.session_id).state is session_registry.Resolution.RELEASED
        assert session.status == "interrupted"
