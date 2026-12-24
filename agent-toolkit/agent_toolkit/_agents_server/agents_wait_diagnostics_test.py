"""待機CLIの中断時診断を検証する。"""

import json
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import agents_wait, logging_config, result_projection, shared_roots, state, wait_targets
from agent_toolkit._common import session_registry
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._testing import legacy_registry, legacy_status_files
from agent_toolkit._testing.agents_server_support import FakeBackend, _install_backend, exited_process_identity
from agent_toolkit._testing.agents_wait_support import _STOPPED_SERVER
from agent_toolkit._testing.agents_wait_support import _short_wait as _short_wait
from agent_toolkit._testing.legacy_registry import own_as


def test_wait_absent_reports_interrupted_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    wait_environment: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """所有者消失の中断で待機対象を解放した終了コード10の診断は、対象の中断turnと終了診断への参照を返す。"""
    state_root = wait_environment.parents[2]
    diagnostics_path = logging_config.instance_path(_STOPPED_SERVER, state_root)
    logging_config.append_instance_event(diagnostics_path, writer="launcher", event="process_exited", returncode=-15)
    wait_targets.retain_wait_targets("root-session", "root.json", ["session-1"], state_root)
    own_as(monkeypatch, _STOPPED_SERVER)
    legacy_registry.publish(
        "session-1",
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        turn_seq=4,
        processes=(exited_process_identity(), exited_process_identity()),
        state_root=state_root,
    )

    with pytest.raises(SystemExit, match="10"):
        atk.main(["agents", "wait"])

    err = capsys.readouterr().err
    payload = err.split("interrupted_sessions=", 1)[1].split(NEXT_ACTION_PREFIX, 1)[0].strip()
    [interrupted] = json.loads(payload)
    assert interrupted["session_id"] == "session-1"
    assert interrupted["turn_seq"] == 4
    assert interrupted["interruptionReason"] == session_registry.OWNER_PROCESSES_EXITED
    assert interrupted["diagnostics"]["status"] == "collected"
    assert interrupted["diagnostics"]["path"] == str(diagnostics_path)


@pytest.mark.asyncio
async def test_wait_returns_stopped_interruption_diagnostics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(logging_config, "_CURRENT_INSTANCE", None)
    instance = logging_config.start_server_instance(environment={}, state_root=tmp_path)
    own_as(monkeypatch, instance.instance_id)
    writer = legacy_status_files.StatusFile({}, shared_roots.StatusFileIdentity("root-session", "root.json", None))
    async with legacy_status_files.serving(writer) as manager:
        _install_backend(manager, "claude", FakeBackend(manager.sessions, "claude"))
        writer.flush()
        session_id = "c0ffee00-0000-4000-8000-000000000001"
        running = state.SessionState(session_id, str(tmp_path), engine="claude", turn_seq=1)
        state.initialize_turn(running)
        running.announced = True
        manager.sessions[session_id] = running
        running.touch()

        # 更新の前の版の管理サービスが、止まる時に残した記録と同じ形にする。  # pyfltr: allow-comment
        running.status = "interrupted"
        running.error = result_projection.interruption_error(
            session_registry.OWNER_SERVER_STOPPED, server_instance=instance.instance_id, turn_seq=1
        )
        running.record_turn_completed()
        running.touch()
        legacy_registry.publish(
            session_id,
            state=legacy_registry.PublicationState.RESULT_INTERRUPTED,
            engine="claude",
            turn_seq=1,
            interruption=session_registry.OWNER_SERVER_STOPPED,
        )
        logging_config.record_instance_event("sessions_interrupted", sessions=[{"session_id": session_id, "turn_seq": 1}])
        writer.flush()
        logging_config.record_instance_event("exited", outcome="normal", exception_type=None, message=None)

        assert agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": "root-session"}, state_root=tmp_path) == 0
        [row] = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
        assert row["status"] == "interrupted"
        assert row["error"]["interruptionReason"] == session_registry.OWNER_SERVER_STOPPED
        assert row["error"]["diagnostics"]["server_instance"] == instance.instance_id

        assert row["error"]["diagnostics"]["status"] == "collected"
        events = [json.loads(line)["event"] for line in instance.path.read_text(encoding="utf-8").splitlines()]
        assert "sessions_interrupted" in events

        with pytest.raises(SystemExit, match="0"):
            atk.main(["agents", "show", session_id])
        [turn] = json.loads(capsys.readouterr().out)["interrupted_turns"]
        assert turn["turn_seq"] == 1
        assert turn["interruptionReason"] == session_registry.OWNER_SERVER_STOPPED
        assert turn["diagnostics"]["path"] == str(instance.path)
