"""process-loopの判断担当の書き込みをPreToolUseとStopのhookが止めることを、公開hook入力で検証する。  pyfltr: allow-comment"""

import json
import pathlib
import shlex
import time

import pytest

from agent_toolkit._atk.loop import judgments, model
from agent_toolkit._common import mcp_environment
from agent_toolkit._hooks import run_skill_report_gate
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing.helpers import _write_transcript
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process, denial_reason

_JUDGMENT = "accept-lane-01-1"
_RUN_ID = "a" * 32


@pytest.fixture(name="repository")
def _repository(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    repository = git.init_repository(tmp_path / "repo", origin="https://example.test/team/repo.git", commit_message="初期履歴")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", '{"example.test/team/repo": {"edit": "allow"}}')
    monkeypatch.setenv("AGENT_TOOLKIT_LOOP_JUDGMENT", _JUDGMENT)
    monkeypatch.delenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", raising=False)
    return repository


# 両ホストのシェルの入力形。Codex 0.173は`exec_command`を`Bash`の`command`と`cwd`へ変えて送る。  # pyfltr: allow-comment
# 版と経路により`exec_command`の名前と`cmd`・`workdir`でも届く（PreToolUseのmatcherが受け付ける名前）。  # pyfltr: allow-comment
_SHELL_HOSTS = {
    "claude-bash": lambda command, cwd: {"cwd": cwd, "tool_name": "Bash", "tool_input": {"command": command}},
    "claude-powershell": lambda command, cwd: {"cwd": cwd, "tool_name": "PowerShell", "tool_input": {"command": command}},
    "codex-bash": lambda command, cwd: {
        "cwd": cwd,
        "turn_id": "codex-turn",
        "tool_name": "Bash",
        "tool_input": {"command": command},
    },
    "codex-exec_command": lambda command, cwd: {
        "cwd": "/",
        "turn_id": "codex-turn",
        "tool_name": "exec_command",
        "tool_input": {"cmd": command, "workdir": cwd, "max_output_tokens": 1000},
    },
    "codex-functions.exec_command": lambda command, cwd: {
        "cwd": cwd,
        "turn_id": "codex-turn",
        "tool_name": "functions.exec_command",
        "tool_input": {"cmd": command},
    },
}


def _reason(payload: dict) -> str | None:
    result = _run_hook_in_process("pretooluse", {"session_id": "judgment-session", **payload})
    assert result.returncode == 0 and not result.stderr
    if json.loads(result.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision") != "deny":
        return None
    return denial_reason(result)


@pytest.mark.parametrize(
    ("command", "denied"),
    [
        ("git -C {repo} commit -m x", True),
        ("git -C {repo} merge other", True),
        ("atk wi adopt x.md", True),
        ("git commit -m x", True),
        ("atk agents start --role exec", True),
        ("atk lane create lane-01", True),
        ("atk wi process-loop", True),
        ("cd {repo} && atk wi set-priority x.md urgent", True),
        ("git -C {repo} log --oneline -1", False),
        ("atk wi show x.md", False),
        ("atk wi list --state processing", False),
        ("atk config get state_dir", False),
        ("atk agents adopt --help", False),
        (f"atk wi process-loop decision-submit --judgment {_JUDGMENT} --file -", False),
    ],
)
@pytest.mark.parametrize("host", sorted(_SHELL_HOSTS))
def test_judgment_shell_writes_are_denied_and_reads_pass(repository, host, command, denied):
    reason = _reason(_SHELL_HOSTS[host](command.format(repo=shlex.quote(str(repository))), str(repository)))
    assert (reason is not None and "`process-loop`の判断担当" in reason) is denied, reason


@pytest.mark.parametrize("prefix", ["mcp__plugin_agent-toolkit_agents_server__", "mcp__agents_server__"])
@pytest.mark.parametrize(
    ("operation", "denied"),
    [
        ("send_message", True),
        ("start", True),
        ("start_submit", True),
        ("kill", True),
        ("send_to_user", True),
        ("list", False),
        ("show", False),
    ],
)
def test_judgment_cannot_send_through_agents_server(tmp_path, repository, prefix, operation, denied):
    del repository
    reason = _reason(
        {
            "cwd": str(tmp_path),
            "tool_name": prefix + operation,
            "tool_input": {"session_id": "lane-01", "message": "差し戻す", "arguments": {}},
            **({"turn_id": "codex-turn"} if prefix == "mcp__agents_server__" else {}),
        }
    )
    assert (reason is not None and "`process-loop`の判断担当" in reason) is denied, reason


@pytest.mark.parametrize("inside", [True, False])
def test_judgment_cannot_edit_registered_repository(tmp_path, repository, inside):
    target = (repository if inside else tmp_path) / "result.json"
    reason = _reason({"cwd": str(tmp_path), "tool_name": "Write", "tool_input": {"file_path": str(target), "content": "{}"}})
    assert (reason is not None and "decision-submit" in reason) is inside


def _stop_payload(tmp_path: pathlib.Path) -> str:
    message = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "終えた"}]}}
    transcript = _write_transcript(tmp_path, [message])
    return json.dumps({"session_id": "judgment-session", "transcript_path": str(transcript)})


@pytest.mark.parametrize("submitted", [True, False])
def test_judgment_stop_requires_result_instead_of_report(tmp_path, monkeypatch, submitted):
    monkeypatch.setenv("AGENT_TOOLKIT_LOOP_JUDGMENT", _JUDGMENT)
    monkeypatch.setenv(run_skill_report_gate.RUN_ID_ENV, _RUN_ID)
    monkeypatch.setenv(
        mcp_environment.SESSION_START_INPUT_ENV,
        json.dumps({"source": "run-skill", "skill": "agent-toolkit:process-loop", "arguments": f"accept {_JUDGMENT}"}),
    )
    judgments.write_input(
        model.AcceptInput(
            judgment_id=_JUDGMENT,
            kind="accept",
            created_at=time.time(),
            stage="plan",
            lane={},
            report={},
            diff_stat="",
            checks={},
        )
    )
    if submitted:
        judgments.submit(_JUDGMENT, json.dumps({"verdict": "accept", "reasons": ["条件を満たす"]}), run_id=_RUN_ID)
    decision, reason = run_skill_report_gate.evaluate(_stop_payload(tmp_path))
    assert decision == ("approve" if submitted else "notify_user")
    assert ("decision-submit --judgment" in reason) is not submitted
