"""Code Modeでも設定PreToolUseがメイン専用ツールの利用主体を制限する。"""

import json
import pathlib

import pytest

from agent_toolkit._atk.loop import orchestrator_identity, state_file
from agent_toolkit._common import session_registry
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


_CONVERSATION = "8a2f6c1e-9d5b-4b2e-8f5e-1f0c7a9b3d10"


@pytest.fixture(name="kill_env")
def _kill_env(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """スーパーバイザーの配下の会話`worker`と、サブエージェントが起動した会話`own-child`がある状態。  pyfltr: allow-comment"""
    env = _plan_file_state_env(tmp_path, tmp_path / "home")
    env |= {name: str(tmp_path / "home" / "state") for name in ("XDG_STATE_HOME", "LOCALAPPDATA")}
    env |= {"AGENT_TOOLKIT_DELEGATED_SESSION": "", "AGENT_TOOLKIT_OWNER_SESSION": ""}
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    directory = orchestrator_identity.supervisor_directory()
    directory.mkdir(parents=True)
    (directory / state_file.NAME).write_text(json.dumps({"supervisor_id": "supervisor"}), encoding="utf-8")
    for child, parent in (("orchestrator", "supervisor"), ("worker", "orchestrator"), ("own-child", _CONVERSATION)):
        session_registry.publish(
            child,
            state=session_registry.PublicationState.PENDING_RUNNING,
            engine="claude",
            cwd="/work",
            turn_seq=1,
            launcher_session_id=parent,
            owner_root_session_id=parent,
        )
    for name, target in (("managed", "worker"), ("own", "own-child")):
        (tmp_path / f"{name}.json").write_text(json.dumps({"session_id": target}), encoding="utf-8")
    return env


def _denied(tmp_path: pathlib.Path, env: dict[str, str], command: str, **payload: str) -> bool:
    result = _run(
        {
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "session_id": _CONVERSATION,
            "cwd": str(tmp_path),
            **payload,
        },
        env_overrides=env,
    )
    return result.returncode == 2 or '"deny"' in result.stdout


@pytest.mark.parametrize(
    ("command", "blocked"),
    [
        ("""atk agents kill --arguments '{"session_id": "worker"}'""", True),
        ("""atk agents kill --arguments='{"session_id": "orchestrator"}'""", True),
        ("atk agents kill --arguments-file {root}/managed.json", True),
        ("atk agents kill --arguments-file {root}/missing.json", True),
        ("""atk agents kill --arguments "{{\\"session_id\\": \\"$ID\\"}}\"""", True),
        ("""atk agents kill --arguments '{"session_id": "own-child"}'""", False),
        ("""atk agents kill --arguments '{"session_id": "own-child", "stop": true}'""", False),
        ("atk agents kill --arguments-file {root}/own.json", False),
        ("atk agents kill worker --timeout 0", True),
        ('atk agents kill "$ID"', True),
        ("atk agents kill own-child --stop", False),
        ("atk agents kill --schema", False),
        ("atk agents show worker", False),
        ("echo atk agents kill", False),
    ],
)
def test_subagent_cannot_interrupt_the_process_loop(
    tmp_path: pathlib.Path, kill_env: dict[str, str], command: str, blocked: bool
) -> None:
    """サブエージェントへは、対話の会話の中断の権限だけを渡さず、配下でない会話の操作は止めない。  pyfltr: allow-comment"""
    command = command.replace("{root}", tmp_path.as_posix()).replace("{{", "{").replace("}}", "}")
    assert _denied(tmp_path, kill_env, command, agent_id="nested-agent") is blocked


@pytest.mark.parametrize("actor", ["main", "delegate"])
def test_main_and_delegates_are_left_to_the_service(tmp_path: pathlib.Path, kill_env: dict[str, str], actor: str) -> None:
    if actor == "delegate":
        kill_env["AGENT_TOOLKIT_DELEGATED_SESSION"] = "1"
    payload = {"agent_id": "nested-agent"} if actor == "delegate" else {}
    assert not _denied(tmp_path, kill_env, """atk agents kill --arguments '{"session_id": "worker"}'""", **payload)


@pytest.mark.parametrize("case", ["listed", "first-input", "subagent"])
def test_antigravity_subagent_is_told_apart_by_the_input_history(
    tmp_path: pathlib.Path, kill_env: dict[str, str], case: str
) -> None:
    history = tmp_path / "home" / ".gemini" / "antigravity-cli" / "history.jsonl"
    history.parent.mkdir(parents=True)
    row = {"display": "中断して", "timestamp": 1796521202900}
    if case != "first-input":
        row["conversationId"] = _CONVERSATION if case == "listed" else "parent"
    history.write_text(json.dumps(row) + "\n", encoding="utf-8")
    logs = history.parent / "brain" / _CONVERSATION / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    kind = ("SYSTEM_MESSAGE", "SYSTEM_SDK") if case == "subagent" else ("USER_INPUT", "USER_EXPLICIT")
    content = "<USER_REQUEST>\n中断して\n</USER_REQUEST>"
    first = {"type": kind[0], "source": kind[1], "created_at": "2026-12-06T01:40:02Z", "content": content}
    (logs / "transcript.jsonl").write_text(json.dumps(first) + "\n", encoding="utf-8")
    command = """atk agents kill --arguments '{"session_id": "worker"}'"""
    assert _denied(tmp_path, kill_env, command, runtime="agy") is (case == "subagent")
