"""Code Modeでも設定PreToolUseがメイン専用ツールの利用主体を制限する。"""

import json
import pathlib

import pytest

from agent_toolkit._testing.pretooluse_support import _plan_file_state_env, _run


@pytest.mark.parametrize("tool", ["send_to_user", "compact_conversation", "apply_runtime_changes"])
@pytest.mark.parametrize("actor", ["main", "subagent", "delegate", "owner"])
@pytest.mark.parametrize("prefix", ["mcp__plugin_agent-toolkit_agents_server__", "mcp__agents_server__"])
def test_main_only_mcp_tools_enforce_actor(tmp_path: pathlib.Path, tool: str, actor: str, prefix: str) -> None:
    env = _plan_file_state_env(tmp_path)
    env["AGENT_TOOLKIT_DELEGATED_SESSION"] = "1" if actor == "delegate" else ""
    env["AGENT_TOOLKIT_OWNER_SESSION"] = "parent" if actor == "owner" else ""
    result = _run(
        {
            "tool_name": f"{prefix}{tool}",
            "tool_input": {"message": "処理結果を報告する。"} if tool == "send_to_user" else {},
            "session_id": "main-only-tools",
            "cwd": str(tmp_path),
            **({"agent_id": "nested-agent"} if actor == "subagent" else {}),
        },
        env_overrides=env,
    )
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["hookSpecificOutput"]["permissionDecision"] == ("allow" if actor == "main" else "deny")


@pytest.mark.parametrize("actor", ["main", "subagent", "delegate"])
@pytest.mark.parametrize("command", ["atk agents kill --arguments-file /x.json", "atk agents show x", "echo atk agents kill"])
def test_subagent_of_an_interactive_conversation_cannot_interrupt(tmp_path: pathlib.Path, actor: str, command: str) -> None:
    """対話の会話の中断の権限を、環境変数で区別できないサブエージェントへ広げない。  pyfltr: allow-comment"""
    env = _plan_file_state_env(tmp_path)
    env["AGENT_TOOLKIT_DELEGATED_SESSION"] = "1" if actor == "delegate" else ""
    env["AGENT_TOOLKIT_OWNER_SESSION"] = ""
    result = _run(
        {
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "session_id": "subagent-kill",
            "cwd": str(tmp_path),
            **({"agent_id": "nested-agent"} if actor != "main" else {}),
        },
        env_overrides=env,
    )
    denied = result.returncode == 2 or '"deny"' in result.stdout
    assert denied is (actor == "subagent" and command.startswith("atk agents kill")), result.stdout + result.stderr
