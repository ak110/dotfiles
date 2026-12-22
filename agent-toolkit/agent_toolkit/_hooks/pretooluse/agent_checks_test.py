"""agent-toolkit/agent_toolkit/_hooks/pretooluse/agent_checks.py のテスト。

対象外の資料配送を分離し、公開hookのexit code・stderr・stdoutを検証する。
"""

import json
import pathlib
import subprocess

import pytest

from agent_toolkit._hooks import work_contract
from agent_toolkit._testing.pretooluse_support import (
    _EXECUTE_REVIEW_TASK_NAMES,
    _additional_context,
    _agent_messages,
    _make_plan_file,
    _path_section_build_content,
    _plan_file_state_env,
    _run,
    _stage_model_env,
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


class TestExecuteReviewAlternateRouteAllowed:
    @pytest.mark.parametrize("task_name", _EXECUTE_REVIEW_TASK_NAMES)
    def test_codex_setting_allows_sidechain_agent(self, tmp_path: pathlib.Path, task_name: str) -> None:
        """可用性起因の代替としてClaudeによる実行へ切り替えた実行レビュー起動を遮断しない。"""
        result = _run(
            {
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "general-purpose", "prompt": f"{task_name}を読んでレビューする。"},
                "session_id": "execute-review-codex",
                "isSidechain": True,
            },
            env_overrides=_stage_model_env(tmp_path, "codex,claude"),
        )
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"
        assert "blocked:" not in result.stderr
        assert "review_engine" not in result.stderr

    def test_claude_setting_allows_sidechain_agent(self, tmp_path: pathlib.Path) -> None:
        result = _run(
            {
                "tool_name": "Agent",
                "tool_input": {
                    "subagent_type": "general-purpose",
                    "prompt": "exec-review.subagent.mdを読んでレビューする。",
                },
                "session_id": "execute-review-claude",
                "isSidechain": True,
            },
            env_overrides=_stage_model_env(tmp_path, "claude,codex"),
        )
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"

    def test_codex_setting_allows_main_session_agent(self, tmp_path: pathlib.Path) -> None:
        session_id = "execute-review-main"
        env = _stage_model_env(tmp_path, "codex")
        env.update(_plan_file_state_env(tmp_path))
        result = _run(
            {
                "tool_name": "Agent",
                "tool_input": {
                    "subagent_type": "general-purpose",
                    "prompt": "exec-review.subagent.mdを読んでレビューする。",
                },
                "session_id": session_id,
                "isSidechain": False,
            },
            env_overrides=env,
        )
        assert result.returncode == 0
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


class TestAgentTaskLaunchIndependence:
    @pytest.mark.parametrize("tool_name", ["Agent", "Task"])
    def test_main_launch_after_delivery_is_allowed(self, tmp_path: pathlib.Path, tool_name: str) -> None:
        sid = f"missing-{tool_name.lower()}"
        plan = _make_plan_file(tmp_path / "home", f"{tool_name.lower()}-missing.md")
        env = _plan_file_state_env(tmp_path)
        result = _run(
            {
                "session_id": sid,
                "tool_name": tool_name,
                "tool_input": {
                    "subagent_type": "general-purpose",
                    "prompt": f"計画ファイル `{plan}` を実装する。",
                },
            },
            env_overrides=env,
        )
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"

    @pytest.mark.parametrize("tool_name", ["Agent", "Task"])
    @pytest.mark.cpu_limit(
        1.5,
        reason=(
            "main/sidechainの初回拒否と同一入力再発行を公開Pre4回で確認する。対象外の資料配送は分離済み（Linux"
            "限定再確認のCPU合計最大0.554秒）。"
        ),
    )
    def test_main_launch_with_delegation_or_sidechain_passes(self, tmp_path: pathlib.Path, tool_name: str) -> None:
        env = {"TMPDIR": str(tmp_path), "TEMP": str(tmp_path), "TMP": str(tmp_path)}
        allowed = _run({"session_id": "ready", "tool_name": tool_name, "tool_input": {}}, env_overrides=env)
        sidechain = _run(
            {"session_id": "sidechain", "tool_name": tool_name, "tool_input": {}, "isSidechain": True},
            env_overrides=env,
        )
        assert allowed.returncode == 0
        specific = json.loads(allowed.stdout).get("hookSpecificOutput", {}) if allowed.stdout else {}
        assert specific.get("permissionDecision") != "deny"
        assert sidechain.returncode == 0
        specific = json.loads(sidechain.stdout).get("hookSpecificOutput", {}) if sidechain.stdout else {}
        assert specific.get("permissionDecision") != "deny"

    def test_claude_code_guide_without_delegation_passes(self, tmp_path: pathlib.Path) -> None:
        """公式資料照会専用エージェントも入力が条件を満たすか独立して判定した後に許可する。"""
        result = _run_after_skill_acquisition(
            {
                "session_id": "guide-without-delegation",
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "claude-code-guide", "prompt": "公式資料を確認する。"},
            },
            env_overrides=_plan_file_state_env(tmp_path),
        )
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"


@pytest.mark.parametrize("tool_name", ["Agent", "Task"])
@pytest.mark.parametrize("agent_type", [None, "", "general-purpose", "Explore", "Plan", "web-fetch", "claude-code-guide"])
def test_agent_launch_is_allowed_without_generic_block(tmp_path: pathlib.Path, tool_name: str, agent_type: str | None) -> None:
    tool_input: dict[str, str] = {"prompt": "担当の作業を進める。"}
    if agent_type is not None:
        tool_input["subagent_type"] = agent_type
    result = _run(
        {"session_id": "generic-start", "tool_name": tool_name, "tool_input": tool_input},
        env_overrides=_plan_file_state_env(tmp_path),
    )
    assert result.returncode == 0 and not result.stderr
    assert "deny" not in result.stdout
    assert "組み込みの汎用定義" not in _additional_context(result)
