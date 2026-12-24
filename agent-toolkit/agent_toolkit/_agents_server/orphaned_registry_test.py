"""持ち主を失った登録簿の記録の読み取りと閉鎖を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。  # pyfltr: allow-comment
import contextlib
import datetime
import json
import os
import pathlib
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    logging_config,
    resume_waits,
    service_transport,
    session_listing,
    shared_layout,
    state,
)
from agent_toolkit._common import session_registry, state_paths
from agent_toolkit._testing import legacy_registry
from agent_toolkit._testing.agents_server_support import (
    _manager_with_fake,
    exited_process_identity,
)
from agent_toolkit._testing.legacy_registry import own_as
from agent_toolkit._testing.service_index_support import OldRegistry, hold_alive

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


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
    legacy_registry.publish(
        _ORPHANED_SESSION_ID,
        state=legacy_registry.PublicationState.PENDING_RUNNING,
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
        registry = OldRegistry(tmp_path / "services" / "agents-server")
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
def test_close_releases_only_the_same_confirmed_orphan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, race: str | None
) -> None:
    ended = exited_process_identity()
    if race == "marker":
        ended = session_registry.ProcessIdentity(ended.pid, ended.create_time, "linux:fixture:987")
    owner = session_registry.owner_process()
    assert owner is not None
    own_as(monkeypatch, "old-server")
    _publish_record_with_processes(monkeypatch, tmp_path, "claude", (ended, ended), root="old-owner-root")
    with contextlib.ExitStack() as marks:
        if race == "claim":
            legacy_registry.reserve_resume(_ORPHANED_SESSION_ID, 2)
        elif race in ("next-turn", "executor"):
            legacy_registry.publish(
                _ORPHANED_SESSION_ID,
                state=legacy_registry.PublicationState.PENDING_RUNNING,
                engine="claude",
                cwd=str(tmp_path),
                turn_seq=3 if race == "next-turn" else 2,
                processes=(ended, owner),
            )
        elif race in ("writer", "legacy-aggregate"):
            if race == "legacy-aggregate":
                registry = OldRegistry(tmp_path / "services" / "agents-server")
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
            marks.enter_context(hold_alive(tmp_path / "services" / "agents-server-isolated-test", f"{ended.pid}:987"))
        closed = session_registry.close_orphaned(_ORPHANED_SESSION_ID, expected_owner=("old-server", 2))
    result = session_registry.resolve(_ORPHANED_SESSION_ID)
    assert closed is (race in (None, "legacy-aggregate"))
    if closed:
        assert result.released_reason == "retention_expired"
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


_DEAD_SERVER = "20261018T111410000000Z-4242-0a0b0c0d"


_NEXT_SERVER = "20261018T120000000000Z-4343-1a1b1c1d"


def _record_dead_server_diagnostics(tmp_path: pathlib.Path) -> pathlib.Path:
    path = logging_config.instance_path(_DEAD_SERVER, tmp_path)
    logging_config.append_instance_event(path, writer="server", event="started", pid=4242)
    logging_config.append_instance_event(path, writer="server", event="signal_received", signal="SIGTERM")
    return path


def _publish_dead_owner_record(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, engine: str) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    own_as(monkeypatch, _DEAD_SERVER)
    legacy_registry.publish(
        _ORPHANED_SESSION_ID,
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        engine=engine,
        cwd=str(tmp_path),
        turn_seq=2,
        processes=(exited_process_identity(), exited_process_identity()),
        launch_info=session_registry.LaunchInfo(label="worker", prompt="作業する"),
    )
    own_as(monkeypatch, _NEXT_SERVER)


def _cli_show(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    with pytest.raises(SystemExit, match="0"):
        atk.main(["agents", "show", _ORPHANED_SESSION_ID])
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("engine", ["claude", "codex", "agy"])
def test_interrupted_show_references_server_diagnostics(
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


@pytest.mark.parametrize("engine", ["claude", "codex", "agy"])
def test_interrupted_turn_reference_survives_resume_and_release(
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

    def publish(status: str, turn_seq: int, **options: Any) -> None:
        legacy_registry.publish(
            _ORPHANED_SESSION_ID,
            state=legacy_registry.PublicationState.from_status(status, result_available=status != "running"),
            engine=engine,
            cwd=str(tmp_path),
            turn_seq=turn_seq,
            **options,
        )

    own_as(monkeypatch, _DEAD_SERVER)
    publish("interrupted", 2, interruption=session_registry.OWNER_PROCESSES_EXITED)
    own_as(monkeypatch, _NEXT_SERVER)
    publish("running", 3)
    assert session_registry.resolve(_ORPHANED_SESSION_ID).server_instance == _NEXT_SERVER
    publish("completed", 3)
    shown = _cli_show(capsys)["interrupted_turns"]
    assert summary(shown) == expected and shown[0]["diagnostics"]["path"] == str(diagnostics_path)
    legacy_registry.release(_ORPHANED_SESSION_ID, reason="stopped")
    assert summary(_cli_show(capsys)["interrupted_turns"]) == expected


def test_legacy_interruption_reports_not_collected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    own_as(monkeypatch, None)
    _publish_record_with_processes(monkeypatch, tmp_path, "claude", (exited_process_identity(),))
    legacy = _cli_show(capsys)["error"]["diagnostics"]
    assert legacy["status"] == "not_collected"
    assert legacy["server_instance"] is None and legacy["path"] is None

    logging_config.append_instance_event(
        logging_config.instance_path(_DEAD_SERVER, tmp_path), writer="server", event="started", pid=1
    )
    _publish_dead_owner_record(monkeypatch, tmp_path, "claude")
    assert _cli_show(capsys)["error"]["diagnostics"]["status"] == "incomplete"
