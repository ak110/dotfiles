"""公開された計画ファイル作成コマンドのPostToolUse記録を検証する。"""

import json
import pathlib

import pytest

from agent_toolkit._common import session_state
from agent_toolkit._hooks import posttooluse


@pytest.mark.parametrize("script_name", ["plan-create", "wi-processing-list-create"])
@pytest.mark.parametrize(
    ("arguments", "exit_code", "interrupted", "records_path"),
    [
        ("-- --lane lane-01", 0, False, True),
        ("-- --lane lane-01", 2, False, False),
        ("-- --lane lane-01", 0, True, False),
        ("-- --help", 0, False, False),
    ],
)
def test_run_script_plan_create_records_current_plan_file_path(
    monkeypatch,
    tmp_path: pathlib.Path,
    script_name: str,
    arguments: str,
    exit_code: int,
    interrupted: bool,
    records_path: bool,
) -> None:
    plan_path = tmp_path / ".claude" / "wi-processing-lists" / "15-0713_process-wi_レーン01.md"
    plan_path.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    sid = "plan-path-run-script"
    previous = tmp_path / ".claude" / "plans" / "14-0900_前の計画.md"
    session_state.update_state(sid, lambda state: {**state, "current_plan_file_path": str(previous)})
    assert (
        posttooluse.main(
            json.dumps(
                {
                    "session_id": sid,
                    "hook_event_name": "PostToolUse",
                    "tool_name": "Bash",
                    "tool_input": {"command": f"atk run-script {script_name} {arguments}"},
                    "tool_response": {"stdout": f"{plan_path}\n", "exit_code": exit_code, "interrupted": interrupted},
                }
            )
        )
        == 0
    )

    state = session_state.read_state(sid)
    assert state["current_plan_file_path"] == str(plan_path if records_path else previous)
    assert state.get("plan_mode_skill_invoked", False) is records_path
