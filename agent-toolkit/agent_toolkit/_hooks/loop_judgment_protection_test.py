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
def test_judgment_shell_writes_are_denied_and_reads_pass(tmp_path, repository, command, denied):
    reason = _reason(
        {
            "cwd": str(tmp_path),
            "tool_name": "Bash",
            "tool_input": {"command": command.format(repo=shlex.quote(str(repository)))},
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
