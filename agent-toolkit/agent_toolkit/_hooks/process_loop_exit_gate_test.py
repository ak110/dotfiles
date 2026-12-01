import json
import os

import pytest

from agent_toolkit._common import process_loop_session
from agent_toolkit._hooks import process_loop_exit_gate


@pytest.mark.parametrize("exit_requested", [False, True])
def test_rotation_exits_without_another_report_or_waiting_for_lanes(monkeypatch, tmp_path, exit_requested) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", "coordinator")
    monkeypatch.setenv(process_loop_session.CLAIM_ENV, "rotation")
    process_loop_session.reserve_rotation("coordinator", tmp_path / "handoff.md", os.environ)
    path = tmp_path / "transcript.jsonl"
    entries = (
        [
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "Bash", "id": "exit", "input": {"command": "atk agents-exit-session"}}
                    ]
                },
            },
            {
                "type": "user",
                "message": {
                    "content": [{"type": "tool_result", "tool_use_id": "exit", "content": '{"exit_session_invoked":true}'}]
                },
            },
        ]
        if exit_requested
        else []
    )
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")

    decision, reason = process_loop_exit_gate.evaluate(
        json.dumps(
            {
                "session_id": "coordinator",
                "transcript_path": str(path),
                "background_tasks": [{"id": "lane", "type": "local_agent", "status": "running"}],
            }
        )
    )

    assert decision == ("approve" if exit_requested else "notify_user")
    if not exit_requested:
        assert "報告を再送せず" in reason
