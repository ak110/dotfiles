# pylint: disable=protected-access
"""posttooluse_plansの契約テスト。"""

import json
import pathlib
import shlex

import pytest

from agent_toolkit._testing.helpers import _read_state, auto_message_opening_attributes
from agent_toolkit._testing.posttooluse_support import _run


class TestCurrentPlanFilePathTracking:
    def test_write_records_current_plan_file_path(self, tmp_path: pathlib.Path):
        home = tmp_path / "home"
        plans_dir = home / ".claude" / "plans"
        plans_dir.mkdir(parents=True)
        plan_path = plans_dir / "sample.md"
        sid = "plan-path-write"
        _run(
            {
                "session_id": sid,
                "tool_name": "Write",
                "tool_input": {"file_path": str(plan_path), "content": "# x\n"},
            },
            state_dir=tmp_path,
            home_dir=home,
        )
        state = _read_state(tmp_path, sid)
        assert state.get("current_plan_file_path") == str(plan_path)

    def test_create_plan_files_bash_records_current_plan_file_path(self, tmp_path: pathlib.Path) -> None:
        """`create_plan_files.py`のBash標準出力からも現在の計画パスを記録する。"""
        home = tmp_path / "home"
        plans_dir = home / ".claude" / "plans"
        plans_dir.mkdir(parents=True)
        plan_path = plans_dir / "15-0713_process-wi_レーン01.md"
        sid = "plan-path-bash"
        _run(
            {
                "session_id": sid,
                "tool_name": "Bash",
                "tool_input": {"command": "uv run --project /plugin /plugin/skills/atk-mode/scripts/create_plan_files.py"},
                "tool_response": {"stdout": f"{plan_path}\n"},
            },
            state_dir=tmp_path,
            home_dir=home,
        )
        state = _read_state(tmp_path, sid)
        assert state.get("current_plan_file_path") == str(plan_path)

    @pytest.mark.parametrize("scenario", ["other-command", "no-plan-path"])
    def test_bash_without_plan_output_keeps_current_plan_file_path(self, tmp_path: pathlib.Path, scenario: str) -> None:
        """`create_plan_files.py`を含まない実行と、計画ファイルを出力しない実行では記録を変えない。"""
        home = tmp_path / "home"
        (home / ".claude" / "plans").mkdir(parents=True)
        sid = f"plan-path-bash-{scenario}"
        command = (
            "echo done"
            if scenario == "other-command"
            else "uv run --project /plugin /plugin/skills/atk-mode/scripts/create_plan_files.py"
        )
        _run(
            {
                "session_id": sid,
                "tool_name": "Bash",
                "tool_input": {"command": command},
                "tool_response": {"stdout": "計画ファイルを作成できません\n"},
            },
            state_dir=tmp_path,
            home_dir=home,
        )
        state = _read_state(tmp_path, sid)
        assert "current_plan_file_path" not in state

    def test_private_notes_write_records_current_plan_file_path(self, tmp_path: pathlib.Path) -> None:
        private_notes = tmp_path / "private-notes"
        plans_dir = private_notes / "plans" / "2026" / "08"
        plans_dir.mkdir(parents=True)
        plan_path = plans_dir / "30-計画保存先移行-a1b2.md"
        sid = "private-notes-plan-path-write"
        _run(
            {
                "session_id": sid,
                "tool_name": "Write",
                "tool_input": {"file_path": str(plan_path), "content": "# x\n"},
            },
            state_dir=tmp_path,
            extra_env={"AGENT_TOOLKIT_PRIVATE_NOTES": str(private_notes)},
        )
        state = _read_state(tmp_path, sid)
        assert state.get("current_plan_file_path") == str(plan_path)

    @pytest.mark.parametrize("name", ["a.py", "sample.detail.md", "sample.review.md"])
    def test_non_main_plan_file_write_does_not_record(self, tmp_path: pathlib.Path, name: str):
        home = tmp_path / "home"
        plans_dir = home / ".claude" / "plans"
        plans_dir.mkdir(parents=True)
        target = tmp_path / name if name == "a.py" else plans_dir / name
        sid = "plan-path-non-plan"
        _run(
            {"session_id": sid, "tool_name": "Write", "tool_input": {"file_path": str(target), "content": "# x\n"}},
            state_dir=tmp_path,
            home_dir=home,
        )
        assert "current_plan_file_path" not in _read_state(tmp_path, sid)


@pytest.mark.parametrize("payload", ["not json", {"tool_input": {"command": "pytest"}}, {"session_id": "x", "tool_input": {}}])
def test_malformed_input_exits_zero_silently(tmp_path: pathlib.Path, payload):
    result = _run(payload, state_dir=tmp_path)
    assert (result.returncode, result.stdout) == (0, "")


class TestPlanFilePostWriteNotice:
    def _make_plan_path(self, tmp_path: pathlib.Path) -> pathlib.Path:
        home = tmp_path / "home"
        plans = home / ".claude" / "plans"
        plans.mkdir(parents=True)
        return plans / "sample.md"

    def test_notice_emitted_on_plan_file_write(self, tmp_path: pathlib.Path) -> None:
        plan_path = self._make_plan_path(tmp_path)
        sid = "post-write-notice"
        result = _run(
            {
                "session_id": sid,
                "tool_name": "Write",
                "tool_input": {"file_path": str(plan_path), "content": "# x\n"},
            },
            state_dir=tmp_path,
            home_dir=plan_path.parents[2],
            plan_mode_skill_invoked=True,
        )
        assert result.returncode == 0
        payload = json.loads(result.stdout)
        message = payload["hookSpecificOutput"]["additionalContext"]
        assert "処理対象WI一覧" in message
        assert "run-script wi-processing-list-check --" in message
        assert auto_message_opening_attributes(message)["source"] == "posttooluse"

    def test_plan_file_write_notice_is_executable_as_written(self, tmp_path: pathlib.Path) -> None:
        plan_path = self._make_plan_path(tmp_path)
        work_dir = tmp_path / "target repo"
        work_dir.mkdir()
        result = _run(
            {
                "session_id": "post-write-notice-executable",
                "tool_name": "Write",
                "tool_input": {"file_path": str(plan_path), "content": "# x\n"},
                "cwd": str(work_dir),
            },
            state_dir=tmp_path,
            home_dir=plan_path.parents[2],
            plan_mode_skill_invoked=True,
        )
        assert result.returncode == 0
        message = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        assert "CLAUDE_PLUGIN_ROOT" not in message
        command = next(part for part in message.split("`") if part.startswith("run-script wi-processing-list-check --"))
        assert shlex.split(command) == [
            "run-script",
            "wi-processing-list-check",
            "--",
            str(plan_path),
            "--work-dir",
            str(work_dir),
        ]

        assert f"--work-dir {shlex.quote(str(work_dir))}" in message

    @pytest.mark.parametrize("case", ["detail", "plan-mode-not-invoked", "non-plan", "edit", "sidecar"])
    def test_no_notice_unless_plan_file_written_in_plan_mode(self, tmp_path: pathlib.Path, case: str) -> None:
        plan_path = self._make_plan_path(tmp_path)
        tool, target = "Write", plan_path
        if case == "detail":
            target = plan_path.with_name("sample.detail.md")
        elif case == "non-plan":
            target = tmp_path / "a.py"
        elif case == "sidecar":
            target = plan_path.with_name("sample.review.md")
        elif case == "edit":
            tool = "Edit"
            plan_path.write_text("# t\n", encoding="utf-8")
        tool_input = {
            "file_path": str(target),
            **({"old_string": "t", "new_string": "u"} if tool == "Edit" else {"content": "# x\n"}),
        }
        result = _run(
            {"session_id": f"post-write-{case}", "tool_name": tool, "tool_input": tool_input},
            state_dir=tmp_path,
            plan_mode_skill_invoked=case != "plan-mode-not-invoked",
            home_dir=plan_path.parents[2],
        )
        assert result.returncode == 0
        assert not result.stdout
