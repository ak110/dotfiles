"""agent-toolkit/agent_toolkit/_hooks/pretooluse/agent_checks.py のテスト。

対象外の資料配送を分離し、公開hookのexit code・stderr・stdoutを検証する。
"""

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
    """エージェント操作固有の通知を、作業契約を作成済みの状態で比較する。"""
    path = tmp_path / "work-contract.md"
    path.write_text("目的: エージェント操作の検証\n", encoding="utf-8")
    monkeypatch.setattr(work_contract, "record_path", lambda *_args, **_kwargs: path)


def _run_after_skill_acquisition(
    payload: dict, env_overrides: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return _run(payload, env_overrides)


def _denial_reason(result: subprocess.CompletedProcess[str]) -> str:
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    reason = output["permissionDecisionReason"]
    assert isinstance(reason, str) and reason
    return reason


@pytest.mark.parametrize(
    ("operation", "tool_input"),
    [
        ("send_message", {"session_id": "owned"}),
        ("send_message", {"prompt": "続行する"}),
        ("send_message", {"session_id": "", "prompt": "続行する"}),
        ("kill", {}),
    ],
)
def test_agents_server_format_errors_pass_without_warning(operation: str, tool_input: dict, tmp_path: pathlib.Path) -> None:
    _write_session_state(tmp_path, "format-error", {"agents_server_cwd_by_session": {"owned": str(tmp_path)}})
    result = _run_after_skill_acquisition(
        {
            "tool_name": f"mcp__agents_server__{operation}",
            "tool_input": tool_input,
            "session_id": "format-error",
            "cwd": str(tmp_path),
        },
        env_overrides=_plan_file_state_env(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    messages = _agent_messages(result)
    assert "空でない" not in messages
    assert "warn:" not in messages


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


@pytest.mark.parametrize(
    ("operation", "tool_input"),
    [
        ("send_message", {"session_id": "unsaved", "prompt": "続行する"}),
        ("send_message", {"session_id": "unsaved", "instruction": "保存開始", "extra_params": {"要求識別子": "r-1"}}),
        ("send_message", {"session_id": "unsaved", "instruction": "再レビューせよ", "extra_params": {"round": "2"}}),
        ("send_message", {"session_id": "unsaved"}),
        ("kill", {"session_id": "unsaved"}),
    ],
)
def test_agents_server_continuation_without_saved_cwd_is_allowed(
    operation: str, tool_input: dict, tmp_path: pathlib.Path
) -> None:
    _write_session_state(tmp_path, "unsaved-target", {"agents_server_cwd_by_session": {"other": str(tmp_path)}})
    result = _run_after_skill_acquisition(
        {
            "tool_name": f"mcp__agents_server__{operation}",
            "tool_input": tool_input,
            "session_id": "unsaved-target",
            "cwd": str(tmp_path),
        },
        env_overrides=_plan_file_state_env(tmp_path),
    )
    assert result.returncode == 0
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] != "deny"


@pytest.mark.parametrize("cwd", ["", "relative"])
def test_agents_server_invalid_saved_cwd_is_allowed(tmp_path: pathlib.Path, cwd: str) -> None:
    _write_session_state(tmp_path, "invalid-cwd", {"agents_server_cwd_by_session": {"child": cwd}})
    result = _run(
        {"session_id": "invalid-cwd", "tool_name": "mcp__agents_server__kill", "tool_input": {"session_id": "child"}},
        env_overrides=_plan_file_state_env(tmp_path),
    )
    assert result.returncode == 0
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] != "deny"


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
        """パス節が本文に存在しない場合はこの判定では通過する（他の条件でブロックされ得る）。"""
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
        assert "start_submit" in reason and "Agentを使う理由:" in reason
    assert _launch(tmp_path, {**tool_input, "prompt": "Agentを使う理由:\n作業を進める。"}, tool_name)
    stated = {**tool_input, "prompt": "作業を進める。\nAgentを使う理由: agents_serverに接続できない"}
    assert not _launch(tmp_path, stated, tool_name)


@pytest.mark.parametrize("agent_type", ["Explore", "Plan", "web-fetch", "fork", "claude-code-guide", "plugin:reviewer"])
def test_specific_agent_launch_is_allowed(tmp_path: pathlib.Path, agent_type: str) -> None:
    assert not _launch(tmp_path, {"prompt": "調べる。", "subagent_type": agent_type})


def test_generic_launch_is_allowed_where_agents_server_is_not_the_route(tmp_path: pathlib.Path) -> None:
    tool_input = {"prompt": "調べる。", "subagent_type": "general-purpose"}
    assert not _launch(tmp_path, tool_input, runtime="agy")
    assert not _launch(tmp_path, tool_input, AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND="explore")
