import json
import pathlib
import subprocess

import pytest

from agent_toolkit._testing.dispatch_support import _existing_work_contract as _existing_work_contract
from agent_toolkit._testing.pretooluse_support import (
    _plan_file_state_env,
    _run,
)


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
        assert "空きを待って" in reason and "Agentを使う理由:" in reason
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
