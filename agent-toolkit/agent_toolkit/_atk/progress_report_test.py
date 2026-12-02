import json
import pathlib
import sys

import pytest

from agent_toolkit._atk import config, config_settings, progress_report
from agent_toolkit._common import session_state
from agent_toolkit._hooks import posttooluse, progress_self_check


def _start(session: str, at: float) -> None:
    session_state.update_state(
        session,
        lambda state: {**state, session_state.PROCESS_WI_STATE_KEY: True, session_state.PROCESS_WI_STARTED_AT_KEY: at},
    )


def test_deadline_tracks_actual_send_and_isolates_processing_runs(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config_settings, "config_file_path", lambda: tmp_path / "config.json")
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.setattr(progress_report.delegated_session, "current_conversation_session_id", lambda _env: None)
    assert progress_report.due_notice("one", 100) == ""
    _start("one", 100)
    _start("other", 200)
    assert progress_report.due_notice("one", 1000) == ""
    destination = tmp_path / "test-delivery"
    script = (
        "import pathlib,sys; "
        "sys.exit(7) if sys.argv[2] == '失敗' else pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')"
    )
    settings = {
        "progress_report_minutes": "2",
        "progress_report_argv": json.dumps([sys.executable, "-c", script, str(destination)]),
    }
    assert config.save_mutable_settings(settings)
    assert json.loads((tmp_path / "config.json").read_bytes()) == settings
    assert not set(settings) & config_settings.SHARED_SETTING_KEYS
    assert progress_report.due_notice("one", 100) == ""
    assert progress_report.due_notice("one", 219) == ""
    due = progress_report.due_notice("one", 220)
    assert "2分" in due and "progress-report-send" in due and "--session-id one" in due
    assert not destination.exists()
    monkeypatch.setattr(progress_report.time, "time", lambda: 230)
    body = tmp_path / "message.md"
    body.write_text("失敗", encoding="utf-8")
    args = ["--session-id", "one", "--body-file", str(body)]
    assert progress_report.main(args) == 7
    assert progress_report.due_notice("one", 230)
    body.write_text("完了: 1件\n残り: 3件", encoding="utf-8")
    assert progress_report.main(args) == 0
    assert destination.read_text(encoding="utf-8") == "完了: 1件\n残り: 3件"
    assert "成功時刻を記録した" in capsys.readouterr().out
    assert progress_report.due_notice("one", 349) == ""
    assert progress_report.due_notice("one", 350)
    assert progress_report.due_notice("other", 320)
    _start("one", 240)
    assert progress_report.due_notice("one", 359) == ""
    assert progress_report.due_notice("one", 360)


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
    _start("report-hook", 100)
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
