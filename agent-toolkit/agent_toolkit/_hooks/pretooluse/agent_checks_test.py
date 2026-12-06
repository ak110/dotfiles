"""agent-toolkit/agent_toolkit/_hooks/pretooluse/agent_checks.py のテスト。

対象外の資料配送を分離し、公開hookのexit code・stderr・stdoutを検証する。
"""

import json
import pathlib
import subprocess
import time

import pytest

from agent_toolkit._common import delegated_session, session_state
from agent_toolkit._hooks import work_contract
from agent_toolkit._hooks.pretooluse import agent_checks
from agent_toolkit._testing.pretooluse_support import (
    _EXECUTE_REVIEW_TASK_NAMES,
    _additional_context,
    _agent_messages,
    _make_plan_file,
    _path_section_build_content,
    _plan_file_state_env,
    _read_session_state,
    _run,
    _run_posttooluse,
    _stage_model_env,
    _write_session_state,
    release_generic_agent_block,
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


class TestTaskStopBlock:
    @pytest.fixture(name="state_dir")
    def _state_dir(self, tmp_path: pathlib.Path) -> dict[str, str]:
        return _plan_file_state_env(tmp_path)

    @staticmethod
    def _invoke(session_id: str, env: dict[str, str], tool_input: dict | None = None) -> subprocess.CompletedProcess[str]:
        payload = {
            "tool_name": "TaskStop",
            "tool_input": tool_input if tool_input is not None else {},
            "session_id": session_id,
        }
        return _run(payload, env_overrides=env)

    @staticmethod
    def _assert_allowed(result: subprocess.CompletedProcess[str]) -> None:
        assert result.returncode == 0, result.stderr
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"

    def test_unowned_target_is_blocked_on_every_call(self, state_dir: dict[str, str]) -> None:
        first = self._invoke("task-stop-unowned", state_dir, {"task_id": "other-task"})
        second = self._invoke("task-stop-unowned", state_dir, {"task_id": "other-task"})

        reason = _denial_reason(first)
        assert reason == _denial_reason(second)
        assert "バックグラウンドタスクの所有記録に一致する識別子" in reason
        assert "対象別の停滞検知完了記録を作成" in reason
        assert "再実行すると続行できる" not in reason
        assert "atk run-script record-stall-detection" in reason

    @pytest.mark.parametrize(
        ("label", "tool_input"),
        [
            ("task-id", {"task_id": "task-1"}),
            ("shell-id", {"shell_id": "shell-1"}),
        ],
    )
    def test_result_does_not_depend_on_stop_target(
        self,
        state_dir: dict[str, str],
        label: str,
        tool_input: dict,
    ) -> None:
        session_id = f"task-stop-input-{label}"
        _denial_reason(self._invoke(session_id, state_dir, tool_input))
        _denial_reason(self._invoke(session_id, state_dir, tool_input))

    @pytest.mark.parametrize(
        ("label", "tool_input"),
        [
            ("task-id", {"task_id": "bg-task-1"}),
            ("shell-id", {"shell_id": "bg-task-1"}),
        ],
    )
    def test_self_started_background_task_passes_without_block(
        self,
        state_dir: dict[str, str],
        tmp_path: pathlib.Path,
        label: str,
        tool_input: dict,
    ) -> None:
        session_id = f"task-stop-self-{label}"
        _write_session_state(tmp_path, session_id, {"background_task_ids": ["bg-task-1"]})
        self._assert_allowed(self._invoke(session_id, state_dir, tool_input))

    @pytest.mark.parametrize(
        ("label", "phrase"),
        [
            ("mcp-notice", "moved to the background as task {task_id} and keeps running"),
            ("timed-out", "Command timed out and is now running in the background. ID: {task_id}"),
            (
                "did-not-complete",
                "Command did not complete within its 15s timeout and was moved to the background (ID: {task_id}).",
            ),
        ],
    )
    @pytest.mark.parametrize("source", ["bash-stdout", "mcp-grep", "agents-server"])
    def test_foreground_notice_text_does_not_allow_task_stop(
        self,
        state_dir: dict[str, str],
        tmp_path: pathlib.Path,
        source: str,
        label: str,
        phrase: str,
    ) -> None:
        session_id = f"task-stop-foreground-{source}-{label}"
        quoted = f"background_tasks_test.py:1: {phrase.format(task_id='quoted-task-1')}"
        if source == "bash-stdout":
            tool_name = "Bash"
            tool_input: dict = {"command": "rg -n background background_tasks_test.py"}
            tool_response: object = {
                "stdout": quoted,
                "stderr": "",
                "interrupted": False,
                "isImage": False,
                "noOutputExpected": False,
            }
        else:
            tool_name = "mcp__search__grep" if source == "mcp-grep" else "mcp__plugin_agent-toolkit_agents_server__show"
            tool_input = {"session_id": "remote-1"} if source == "agents-server" else {"pattern": "background"}
            tool_response = [{"type": "text", "text": quoted}]
        recorded = _run_posttooluse(
            {
                "session_id": session_id,
                "hook_event_name": "PostToolUse",
                "tool_name": tool_name,
                "tool_input": tool_input,
                "tool_response": tool_response,
            },
            state_dir,
        )

        assert recorded.returncode == 0
        state_file = session_state.state_path(session_id)
        state = _read_session_state(tmp_path, session_id) if state_file.exists() else {}
        assert "quoted-task-1" not in (state.get("background_task_ids") or [])
        _denial_reason(self._invoke(session_id, state_dir, {"task_id": "quoted-task-1"}))

    @pytest.mark.parametrize(
        ("event_name", "tool_name", "tool_input", "tool_response", "owned"),
        [
            (
                event,
                "Bash",
                {"command": "sleep 120", "run_in_background": True},
                {"backgroundTaskId": "bg-task-1", "stdout": "", "stderr": ""},
                "bg-task-1",
            )
            for event in ("PostToolUse", "PostToolUseFailure")
        ]
        + [
            (
                "PostToolUse",
                "Bash",
                {"command": "rg -c pattern | sort"},
                {"backgroundTaskId": "bo9oa1l0a", "timedOutAfterMs": 120000, "stdout": "", "stderr": ""},
                "bo9oa1l0a",
            ),
            (
                "PostToolUse",
                "mcp__plugin_agent-toolkit_agents_server__wait",
                {},
                [
                    {
                        "type": "text",
                        "text": 'MCP tool "wait" is still running after 120s.'
                        " It was moved to the background as task mcp-task-1 and keeps running;",
                    }
                ],
                "mcp-task-1",
            ),
            (
                "PostToolUse",
                "Agent",
                {"subagent_type": "general-purpose", "prompt": "調査する", "run_in_background": True},
                {"isAsync": True, "status": "async_launched", "agentId": "a8d4542d5607ca48d"},
                "a8d4542d5607ca48d",
            ),
        ],
        ids=["bash-background", "bash-background-failure", "bash-timeout", "mcp-notice", "agent-async"],
    )
    def test_recorded_launch_allows_only_its_task_stop(
        self,
        state_dir: dict[str, str],
        event_name: str,
        tool_name: str,
        tool_input: dict,
        tool_response: object,
        owned: str,
    ) -> None:
        session_id = f"task-stop-launch-{owned}-{event_name}"
        recorded = _run_posttooluse(
            {
                "session_id": session_id,
                "hook_event_name": event_name,
                "tool_name": tool_name,
                "tool_input": tool_input,
                "tool_response": tool_response,
            },
            state_dir,
        )

        assert recorded.returncode == 0
        _denial_reason(self._invoke(session_id, state_dir, {"task_id": "other-task"}))
        self._assert_allowed(self._invoke(session_id, state_dir, {"task_id": owned}))

    def test_foreground_output_mentioning_background_id_is_not_ownership(
        self,
        state_dir: dict[str, str],
    ) -> None:
        session_id = "task-stop-foreground-text"
        recorded = _run_posttooluse(
            {
                "session_id": session_id,
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "cat log.txt"},
                "tool_response": {"stdout": "Command running in background with ID: other-task", "stderr": ""},
            },
            state_dir,
        )

        assert recorded.returncode == 0
        _denial_reason(self._invoke(session_id, state_dir, {"task_id": "other-task"}))

    def test_recent_stall_detection_allows_only_matching_task(
        self,
        state_dir: dict[str, str],
        tmp_path: pathlib.Path,
    ) -> None:
        session_id = "task-stop-stall-match"
        _write_session_state(
            tmp_path,
            session_id,
            {"stall_detection_completed_at_by_task": {"bg-task-1": time.time()}},
        )
        self._assert_allowed(self._invoke(session_id, state_dir, {"task_id": "bg-task-1"}))
        _denial_reason(self._invoke(session_id, state_dir, {"task_id": "bg-task-2"}))

    def test_stale_stall_detection_does_not_allow_task(
        self,
        state_dir: dict[str, str],
        tmp_path: pathlib.Path,
    ) -> None:
        session_id = "task-stop-stall-stale"
        _write_session_state(
            tmp_path,
            session_id,
            {"stall_detection_completed_at_by_task": {"bg-task-1": time.time() - 600}},
        )
        _denial_reason(self._invoke(session_id, state_dir, {"task_id": "bg-task-1"}))
        assert "stall_detection_completed_at_by_task" not in _read_session_state(tmp_path, session_id)


@pytest.fixture(name="released_generic_agent")
def _released_generic_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    release_generic_agent_block(monkeypatch)


@pytest.mark.usefixtures("released_generic_agent")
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


@pytest.mark.usefixtures("released_generic_agent")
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


def _generic_payload(tool_name: str, agent_type: str | None, prompt: str = "担当の作業を進める。", **extra: str) -> dict:
    tool_input = {"prompt": prompt}
    if agent_type is not None:
        tool_input["subagent_type"] = agent_type
    return {"session_id": "generic-start", "tool_name": tool_name, "tool_input": tool_input, **extra}


class _Conversation:
    def __init__(self, tmp_path: pathlib.Path, agent_id: str | None = None) -> None:
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.transcript = tmp_path / "conversation.jsonl"
        self.transcript.touch()
        self.path = self.transcript
        if agent_id is not None:
            self.path = tmp_path / "conversation" / "subagents" / f"agent-{agent_id}.jsonl"
            self.path.parent.mkdir(parents=True)
            self.path.touch()
        self.agent_id = agent_id
        self.count = 0

    def message(self, tool_name: str, agent_type: str | None, prompts: list[str]) -> list[dict]:
        payloads = []
        for prompt in prompts:
            self.count += 1
            extra = {"tool_use_id": f"toolu_{self.count}", "transcript_path": str(self.transcript)}
            if self.agent_id is not None:
                extra["agent_id"] = self.agent_id
            payloads.append(_generic_payload(tool_name, agent_type, prompt, **extra))
        return payloads

    def finish(self, payloads: list[dict]) -> None:
        uses = [{"type": "tool_use", "id": payload["tool_use_id"], "name": payload["tool_name"]} for payload in payloads]
        results = [{"type": "tool_result", "tool_use_id": payload["tool_use_id"], "content": "拒否"} for payload in payloads]
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "assistant", "message": {"id": f"msg_{self.count}", "content": uses}}) + "\n")
            stream.write(json.dumps({"type": "user", "message": {"role": "user", "content": results}}) + "\n")


@pytest.mark.parametrize("tool_name", ["Agent", "Task"])
@pytest.mark.parametrize("agent_type", [None, "", "general-purpose", "Explore", "Plan", "claude"])
def test_generic_agent_first_launch_is_blocked_until_retry_after_denial(
    tmp_path: pathlib.Path, tool_name: str, agent_type: str | None
) -> None:
    conversation = _Conversation(tmp_path)
    env = _plan_file_state_env(tmp_path)
    first = conversation.message(tool_name, agent_type, ["担当の作業を進める。"])
    reason = _denial_reason(_run(first[0], env_overrides=env))
    assert "組み込みの汎用定義" in reason
    assert "`agents_server`の`start`" in reason
    assert "delegation-launch.md`「実行手段」" in reason
    assert "ツール名と入力全体を変えずに再発行" in reason
    conversation.finish(first)
    retry = conversation.message(tool_name, agent_type, ["担当の作業を進める。"])
    retried = _run(retry[0], env_overrides=env)
    assert retried.returncode == 0 and not retried.stderr
    assert "deny" not in retried.stdout
    assert "組み込みの汎用定義" in _additional_context(retried)
    conversation.finish(retry)
    later = _run(conversation.message(tool_name, agent_type, ["別の作業を進める。"])[0], env_overrides=env)
    assert "deny" not in later.stdout
    assert "組み込みの汎用定義" not in _additional_context(later)


@pytest.mark.parametrize("flushed", [False, True], ids=["unwritten", "streamed"])
def test_generic_agent_same_input_in_one_message_is_not_a_retry(tmp_path: pathlib.Path, *, flushed: bool) -> None:
    conversation = _Conversation(tmp_path)
    env = _plan_file_state_env(tmp_path)
    batch = conversation.message("Agent", "general-purpose", ["点検する。", "点検する。", "別の点検をする。"])
    _denial_reason(_run(batch[0], env_overrides=env))
    if flushed:
        conversation.finish(batch)
    _denial_reason(_run(batch[1], env_overrides=env))
    _denial_reason(_run(batch[2], env_overrides=env))
    if not flushed:
        conversation.finish(batch)
    assert "deny" not in _run(conversation.message("Agent", "general-purpose", ["点検する。"])[0], env_overrides=env).stdout


def test_generic_agent_batch_is_blocked_and_each_can_be_retried(tmp_path: pathlib.Path) -> None:
    conversation = _Conversation(tmp_path)
    env = _plan_file_state_env(tmp_path)
    prompts = [f"グループ{index}を点検する。" for index in range(7)]
    batch = conversation.message("Agent", "general-purpose", prompts)
    for payload in batch:
        _denial_reason(_run(payload, env_overrides=env))
    conversation.finish(batch)
    for payload in conversation.message("Agent", "general-purpose", prompts):
        assert "deny" not in _run(payload, env_overrides=env).stdout


def test_generic_agent_retry_reads_the_subagent_transcript(tmp_path: pathlib.Path) -> None:
    conversation = _Conversation(tmp_path, agent_id="a1b2c3")
    env = _plan_file_state_env(tmp_path)
    first = conversation.message("Agent", "Explore", ["調べる。"])
    _denial_reason(_run(first[0], env_overrides=env))
    conversation.finish(first)
    assert "deny" not in _run(conversation.message("Agent", "Explore", ["調べる。"])[0], env_overrides=env).stdout


def test_generic_agent_retry_is_tracked_per_actor(tmp_path: pathlib.Path) -> None:
    main = _Conversation(tmp_path / "main")
    sub = _Conversation(tmp_path / "sub", agent_id="subagent-1")
    env = _plan_file_state_env(tmp_path)
    first = main.message("Agent", "general-purpose", ["担当の作業を進める。"])
    _denial_reason(_run(first[0], env_overrides=env))
    main.finish(first)
    sub_first = sub.message("Agent", "general-purpose", ["担当の作業を進める。"])
    _denial_reason(_run(sub_first[0], env_overrides=env))
    assert "deny" not in _run(main.message("Agent", "general-purpose", ["担当の作業を進める。"])[0], env_overrides=env).stdout
    _denial_reason(_run(sub.message("Agent", "general-purpose", ["別の作業"])[0], env_overrides=env))


def test_generic_agent_changed_input_is_blocked_again(tmp_path: pathlib.Path) -> None:
    conversation = _Conversation(tmp_path)
    env = _plan_file_state_env(tmp_path)
    first = conversation.message("Agent", "Explore", ["調べる。"])
    _denial_reason(_run(first[0], env_overrides=env))
    conversation.finish(first)
    _denial_reason(_run(conversation.message("Agent", "Explore", ["理由を添えて調べる。"])[0], env_overrides=env))


@pytest.mark.parametrize("condition", ["no-transcript", "missing-file", "no-tool-use-id"])
def test_generic_agent_without_verifiable_transcript_only_warns(tmp_path: pathlib.Path, condition: str) -> None:
    env = _plan_file_state_env(tmp_path)
    extra = {
        "no-transcript": {"tool_use_id": "toolu_1"},
        "missing-file": {"tool_use_id": "toolu_1", "transcript_path": str(tmp_path / "absent.jsonl")},
        "no-tool-use-id": {"transcript_path": str(_Conversation(tmp_path).transcript)},
    }[condition]
    batch = [
        _generic_payload("Agent", "general-purpose", prompt, **extra)
        for prompt in ("点検する。", "点検する。", "別の点検をする。")
    ]
    results = [_run(payload, env_overrides=env) for payload in batch]
    for result in results:
        assert result.returncode == 0 and not result.stderr
        assert "deny" not in result.stdout
    assert "組み込みの汎用定義" in _additional_context(results[0])
    assert agent_checks._GENERIC_AGENT_RETRY_KEY not in session_state.read_state("generic-start")


def test_generic_agent_retry_uses_a_newer_denial_after_the_transcript_is_replaced(tmp_path: pathlib.Path) -> None:
    conversation = _Conversation(tmp_path)
    env = _plan_file_state_env(tmp_path)
    lost = conversation.message("Agent", "general-purpose", ["点検する。"])
    _denial_reason(_run(lost[0], env_overrides=env))
    retry = conversation.message("Agent", "general-purpose", ["点検する。", "点検する。"])
    _denial_reason(_run(retry[0], env_overrides=env))
    _denial_reason(_run(retry[1], env_overrides=env))
    conversation.finish(retry)
    assert "deny" not in _run(conversation.message("Agent", "general-purpose", ["点検する。"])[0], env_overrides=env).stdout


@pytest.mark.parametrize("tool_name", ["Agent", "Task"])
@pytest.mark.parametrize("agent_type", ["web-fetch", "claude-code-guide", "fork"])
def test_non_generic_agent_is_not_blocked(tmp_path: pathlib.Path, tool_name: str, agent_type: str) -> None:
    result = _run(_generic_payload(tool_name, agent_type), env_overrides=_plan_file_state_env(tmp_path))
    assert result.returncode == 0 and not result.stderr
    assert "deny" not in result.stdout
    assert "組み込みの汎用定義" not in _additional_context(result)


def test_generic_agent_passes_with_warning_when_record_cannot_be_saved(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_checks, "update_state", lambda *_args, **_kwargs: False)
    payload = _Conversation(tmp_path).message("Agent", "general-purpose", ["担当の作業を進める。"])[0]
    result = _run(payload, env_overrides=_plan_file_state_env(tmp_path))
    assert "deny" not in result.stdout
    assert "組み込みの汎用定義" in _additional_context(result)


@pytest.mark.parametrize("runtime", ["agy", "lightweight"])
def test_generic_agent_is_not_blocked_in_alternate_paths(tmp_path: pathlib.Path, runtime: str) -> None:
    payload = {"tool_name": "Agent", "session_id": "generic-start", "tool_input": {"subagent_type": "Explore"}}
    env = _plan_file_state_env(tmp_path)
    if runtime == "agy":
        payload["runtime"] = "agy"
    else:
        env[delegated_session.LAUNCH_KIND_ENV] = "explore"
    result = _run(payload, env_overrides=env)
    assert result.returncode == 0 and not result.stderr
    assert "deny" not in result.stdout
    assert "組み込みの汎用定義" not in _additional_context(result)
