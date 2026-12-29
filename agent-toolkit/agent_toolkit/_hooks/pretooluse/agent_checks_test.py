import json
import pathlib
import subprocess

import pytest

from agent_toolkit._hooks import work_contract
from agent_toolkit._testing.pretooluse_support import (
    _agent_messages,
    _make_plan_file,
    _path_section_build_content,
    _plan_file_state_env,
    _run,
    _write_session_state,
)


@pytest.fixture(autouse=True)
def _existing_work_contract(tmp_path, monkeypatch):
    path = tmp_path / "work-contract.md"
    path.write_text("目的: エージェント操作の検証\n", encoding="utf-8")
    monkeypatch.setattr(work_contract, "record_path", lambda *_args, **_kwargs: path)


def _run_after_skill_acquisition(
    payload: dict, env_overrides: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return _run(payload, env_overrides)


def test_task_stop_without_identifiable_target_fails_open(tmp_path: pathlib.Path) -> None:
    result = _run_after_skill_acquisition(
        {
            "tool_name": "TaskStop",
            "tool_input": {"Action": "kill", "ConversationIds": ["conv-1"]},
            "session_id": "task-stop-empty-targets",
            "cwd": str(tmp_path),
        },
        env_overrides=_plan_file_state_env(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    assert not result.stdout or json.loads(result.stdout).get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


def test_task_stop_without_a_launch_record_is_allowed(tmp_path: pathlib.Path) -> None:
    result = _run(
        {"tool_name": "TaskStop", "tool_input": {"task_id": "unrecorded-task"}, "session_id": "task-stop"},
        env_overrides=_plan_file_state_env(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
    assert specific.get("permissionDecision") != "deny"


class TestPlanFileDoesNotRequireSelfPath:
    _state_env = staticmethod(_plan_file_state_env)
    _make_plan = staticmethod(_make_plan_file)

    @staticmethod
    def _prior_flags(tmp_path: pathlib.Path, session_id: str, _content: str) -> None:
        _write_session_state(
            tmp_path,
            session_id,
            {
                "plan_mode_skill_invoked": True,
            },
        )

    @pytest.mark.parametrize("recorded", ["different", "matching", "placeholder"])
    def test_recorded_path_value_does_not_block(self, tmp_path: pathlib.Path, recorded: str):
        home = tmp_path / "home"
        plan = self._make_plan(home)
        sid = "path-value"
        value = {"different": str(tmp_path / "scratchpad/other.md"), "matching": str(plan), "placeholder": "plan-path-here"}[
            recorded
        ]
        content = _path_section_build_content(value)
        self._prior_flags(tmp_path, sid, content)
        result = _run_after_skill_acquisition(
            {
                "tool_name": "Write",
                "tool_input": {"file_path": str(plan), "content": content},
                "session_id": sid,
                "permission_mode": "default",
            },
            env_overrides=self._state_env(tmp_path, home),
        )
        assert result.returncode == 0 and not result.stderr
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"
        assert "trailing path section" not in _agent_messages(result)

    def test_non_plan_file_is_skipped(self, tmp_path: pathlib.Path):
        content = _path_section_build_content("/tmp/x.md")
        self._prior_flags(tmp_path, "path-nonplan", content)
        result = _run_after_skill_acquisition(
            {
                "tool_name": "Write",
                "tool_input": {"file_path": str(tmp_path / "x.md"), "content": content},
                "session_id": "path-nonplan",
                "permission_mode": "default",
            },
            env_overrides=self._state_env(tmp_path),
        )
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"

    def test_allows_when_section_body_absent(self, tmp_path: pathlib.Path):
        home = tmp_path / "home"
        plan = self._make_plan(home)
        env = self._state_env(tmp_path, home)
        sid = "path-nosection"
        content = (
            "## 概要\n\nx\n\n"
            "## 実装資料\n\n### 変更説明\n\nREADMEを更新する。\n\n"
            "## 完了条件\n\nx\n\n"
            "## 進捗ログ\n\nx\n\n"
            "## 計画ファイル（本ファイル）のパス\n\n\n"
        )
        self._prior_flags(tmp_path, sid, content)
        result = _run_after_skill_acquisition(
            {
                "tool_name": "Write",
                "tool_input": {"file_path": str(plan), "content": content},
                "session_id": sid,
                "permission_mode": "default",
            },
            env_overrides=env,
        )

        assert "trailing path section" not in result.stderr


def _launch(tmp_path: pathlib.Path, tool_input: dict[str, str], tool_name: str = "Agent", **env: str) -> str:
    result = _run(
        {"session_id": "generic-start", "tool_name": tool_name, "tool_input": tool_input, "runtime": env.pop("runtime", "")},
        env_overrides={**_plan_file_state_env(tmp_path), **env},
    )
    assert result.returncode == 0 and not result.stderr
    specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
    return specific.get("permissionDecisionReason", "") if specific.get("permissionDecision") == "deny" else ""


@pytest.mark.parametrize("tool_name", ["Agent", "Task"])
@pytest.mark.parametrize("agent_type", [None, "", "general-purpose", "claude"])
def test_every_generic_launch_is_denied_until_it_states_a_reason(
    tmp_path: pathlib.Path, tool_name: str, agent_type: str | None
) -> None:
    tool_input = {"prompt": "担当の作業を進める。"} | ({} if agent_type is None else {"subagent_type": agent_type})
    for _ in range(3):
        reason = _launch(tmp_path, tool_input, tool_name)
        assert "`atk agents wait`で空きを待って" in reason and "Agentを使う理由:" in reason
    assert _launch(tmp_path, {**tool_input, "prompt": "Agentを使う理由:\n作業を進める。"}, tool_name)
    stated = {**tool_input, "prompt": "作業を進める。\nAgentを使う理由: agents_serverに接続できない"}
    assert not _launch(tmp_path, stated, tool_name)


@pytest.mark.parametrize("agent_type", ["Explore", "Plan", "web-fetch", "fork", "claude-code-guide", "plugin:reviewer"])
def test_specific_agent_launch_is_allowed(tmp_path: pathlib.Path, agent_type: str) -> None:
    assert not _launch(tmp_path, {"prompt": "調べる。", "subagent_type": agent_type})


_AGY_DELEGATE = {"AGENT_TOOLKIT_DELEGATED_SESSION": "1", "AGENT_TOOLKIT_OWNER_SESSION": "owner"}


@pytest.mark.parametrize(
    "agent_type", [None, "", "general-purpose", "self", "research", "exec-review", "agent-toolkit:exec-review"]
)
def test_antigravity_delegate_states_a_reason_for_native_agents(tmp_path: pathlib.Path, agent_type: str | None) -> None:
    tool_input = {"prompt": "調べる。"} | ({} if agent_type is None else {"subagent_type": agent_type})
    reason = _launch(tmp_path, tool_input, runtime="agy", **_AGY_DELEGATE)
    assert "`atk agents start`" in reason and "`Prompt`" in reason
    stated = {**tool_input, "prompt": "調べる。\nAgentを使う理由: 全部の候補が枠切れ"}
    assert not _launch(tmp_path, stated, runtime="agy", **_AGY_DELEGATE)


def test_antigravity_delegate_can_use_its_projects_own_agents(tmp_path: pathlib.Path) -> None:
    tool_input = {"prompt": "調べる。", "subagent_type": "unsafe-reviewer"}
    assert not _launch(tmp_path, tool_input, runtime="agy", **_AGY_DELEGATE)


@pytest.mark.parametrize(
    ("tool_input", "denied"),
    [
        ({"Description": "6件の起草", "ScriptPath": "/work/flow.py"}, True),
        ({"Description": "6件の起草\nAgentを使う理由: ユーザーの指定", "ScriptPath": "/work/flow.py"}, False),
        ({"Description": "6件の起草", "Script": "# Agentを使う理由: ユーザーの指定\nprint(1)"}, False),
    ],
)
def test_antigravity_delegate_states_a_reason_for_workflows(
    tmp_path: pathlib.Path, tool_input: dict[str, str], denied: bool
) -> None:
    reason = _launch(tmp_path, tool_input, "run_workflow", runtime="agy", **_AGY_DELEGATE)
    assert ("`Description`" in reason) is denied
    assert not _launch(tmp_path, tool_input, "run_workflow", runtime="agy")


def test_generic_launch_is_allowed_where_agents_server_is_not_the_route(tmp_path: pathlib.Path) -> None:
    tool_input = {"prompt": "調べる。", "subagent_type": "general-purpose"}
    assert not _launch(tmp_path, tool_input, runtime="agy")
    assert not _launch(tmp_path, tool_input, runtime="agy", **_AGY_DELEGATE, AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND="explore")
    assert not _launch(tmp_path, tool_input, AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND="explore")


@pytest.mark.parametrize(
    ("command", "allowed"),
    [
        ("atk agents kill --arguments-file kill.json", True),
        ("cd nested && atk agents kill --arguments-file ../kill.json", True),
        ("cd nested && atk agents kill --arguments-file kill.json", False),
        ('cd "$WORK" && atk agents kill --arguments-file kill.json', False),
    ],
)
def test_subagent_kill_reads_arguments_from_the_command_directory(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, command: str, allowed: bool
) -> None:
    work, launch_directory = tmp_path / "work", tmp_path / "hook"
    (work / "nested").mkdir(parents=True)
    launch_directory.mkdir()
    (work / "kill.json").write_text('{"session_id": "own-child"}', encoding="utf-8")
    monkeypatch.chdir(launch_directory)
    result = _run(
        {
            "session_id": "subagent-kill",
            "agent_id": "child",
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "cwd": str(work),
        },
        env_overrides=_plan_file_state_env(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
    assert (specific.get("permissionDecision") != "deny") is allowed
