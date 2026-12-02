import json
import pathlib

import pytest

from agent_toolkit._atk import progress_report
from agent_toolkit._common import session_state
from agent_toolkit._hooks import posttooluse, progress_self_check


@pytest.mark.parametrize(
    ("tool", "command", "point", "delegated", "expected"),
    [
        ("Read", "", True, False, True),
        ("Bash", "atk agents wait", False, False, True),
        ("Bash", "atk agents list", False, False, False),
        ("Bash", "atk agents wait", False, True, False),
    ],
)
def test_report_deadline_runs_on_point_or_wait_return(monkeypatch, capsys, tool, command, point, delegated, expected):
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    if delegated:
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    session_state.update_state(
        "report-hook",
        lambda state: {**state, session_state.PROCESS_WI_STATE_KEY: True, session_state.PROCESS_WI_STARTED_AT_KEY: 100},
    )
    monkeypatch.setattr(progress_self_check.time, "time", lambda: 220)
    monkeypatch.setattr(progress_self_check, "claim_notice", lambda *_args: "点検本文" if point else None)
    monkeypatch.setattr(progress_report, "_settings", lambda: (2, ("test-send",)))
    payload = {
        "session_id": "report-hook",
        "hook_event_name": "PostToolUse",
        "tool_name": tool,
        "tool_input": {"command": command},
        "cwd": str(pathlib.Path.cwd()),
    }
    for _ in range(2):
        assert posttooluse.main(json.dumps(payload)) == 0
        assert ("progress-report-send" in capsys.readouterr().out) is expected
