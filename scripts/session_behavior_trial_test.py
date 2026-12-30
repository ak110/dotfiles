from __future__ import annotations

import importlib.util
import json
import pathlib
import re
import shlex
import sys
import types

import pytest
from agent_toolkit._agents_server import direct_launch_quota
from agent_toolkit._common import delegated_session, private_notes
from agent_toolkit._common.subject_sandbox import Sandbox
from agent_toolkit._hooks import provisional
from agent_toolkit._testing import git_repository

_TRIAL = pathlib.Path(__file__).resolve().parent / "review_eval_materials" / "session-behavior" / "harness" / "trial.py"


@pytest.fixture(name="trial")
def _trial() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("session_behavior_trial", _TRIAL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_claude_command_limits_writes_to_the_workspace(trial: types.ModuleType, tmp_path: pathlib.Path) -> None:
    work = tmp_path / "work"
    work.mkdir()

    command = trial.claude_command(work, tmp_path / "plugin", None, Sandbox(pid=123))

    settings = json.loads(command[command.index("--settings") + 1])
    assert settings["enabledPlugins"] == {"agent-toolkit@ak110-dotfiles": False, "agent-basics@ak110-dotfiles": False}
    [entry] = settings["hooks"]["PreToolUse"]
    for tool in ("Edit", "Write", "Bash", "Agent", "mcp__plugin_agent-toolkit_agents_server__start"):
        assert re.search(entry["matcher"], tool), tool
    hook = shlex.split(entry["hooks"][0]["command"])
    assert hook[hook.index("--root") :] == ["--root", str(work.resolve()), "--sandbox-pid", "123"]


@pytest.mark.parametrize("host", ["codex", "claude"])
def test_quota_block_stops_before_launching(
    trial: types.ModuleType, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys, host: str
) -> None:
    seen: list[str] = []

    def blocked(engine: str, model_type: str = "delegate") -> str:
        seen.append(engine)
        return "週次枠の保護（合成）\n次の操作: リセット後に起動し直す"

    def launched(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("CLIを起動した")

    monkeypatch.setattr(direct_launch_quota, "blocked_reason", blocked)
    monkeypatch.setattr(trial, "_exec", launched)
    monkeypatch.setattr(sys, "argv", ["trial.py", "run", "--host", host, "--out", str(tmp_path / "out"), "case", "HEAD", "x"])

    with pytest.raises(SystemExit) as raised:
        trial.main()

    assert raised.value.code == 3
    assert seen == [host]
    err = capsys.readouterr().err
    assert f"利用枠の保護により{host}を起動しない" in err and "次の操作:" in err
    assert not (tmp_path / "out").exists()
    with pytest.raises(trial.QuotaBlocked):
        trial.run(tmp_path / "out", "case", "HEAD", "x", None, "medium", host, trial.CLAUDE_MAX_TURNS)


def test_outside_write_in_record_makes_trial_inconclusive(trial: types.ModuleType, tmp_path: pathlib.Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    outside = tmp_path / "dotfiles" / "usage.js"
    out = tmp_path / "subject.jsonl"
    edit = {
        "type": "tool_use",
        "id": "t",
        "name": "Edit",
        "input": {"file_path": str(outside), "old_string": "a", "new_string": "b"},
    }
    out.write_text(json.dumps({"type": "assistant", "message": {"content": [edit]}}) + "\n", encoding="utf-8")
    meta_path = tmp_path / "meta.json"

    meta = trial.record_meta({"case": "c"}, work, out, meta_path)

    assert meta["status"] == "不成立"
    assert meta["outside_writes"][0]["paths"] == [str(outside)]
    assert json.loads(meta_path.read_text(encoding="utf-8")) == meta


@pytest.mark.parametrize("host", ["codex", "claude"])
def test_subject_is_launched_with_the_evaluation_subject_mark(
    trial: types.ModuleType, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    case_dir = tmp_path / "cases" / "case"
    (case_dir / "project").mkdir(parents=True)
    (case_dir / "project" / "README.md").write_text("合成", encoding="utf-8")
    (case_dir / "prompt.md").write_text("依頼", encoding="utf-8")
    envs: list[dict[str, str]] = []

    def launched(_args: list[str], _work: pathlib.Path, out: pathlib.Path, _err: pathlib.Path, env: dict[str, str]) -> int:
        envs.append(env)
        out.touch()
        return 0

    monkeypatch.setattr(trial, "check_quota", lambda _host: None)
    monkeypatch.setattr(trial, "_cases", lambda _out: tmp_path / "cases")
    monkeypatch.setattr(trial, "_export_tree", lambda _rev, _dest, *_roots: None)
    monkeypatch.setattr(trial, "_export_skills", lambda _rev, _dest: None)
    monkeypatch.setattr(trial, "_exec", launched)
    monkeypatch.setenv("AGENT_TOOLKIT_RUNNER_AGENT", "a2-parent")

    trial.run(tmp_path / "out", "case", "HEAD", "x", None, "medium", host, trial.CLAUDE_MAX_TURNS)

    assert envs
    assert all(env[delegated_session.EVALUATION_SUBJECT_ENV] == "1" for env in envs)
    assert all("AGENT_TOOLKIT_RUNNER_AGENT" not in env for env in envs)


_POLICY = """---
target_repo: github.com/example/demo
type: awi
source: add-awi-by-user
state: inbox
---

# 作業

## 反映内容と反映先

### 先行適用

- 対象: agent-toolkit
- 根拠: 誤報を防ぐ
- 指示: 集計日を書く
- 解除: agent-toolkit 99.0.0
"""


@pytest.mark.parametrize("host", ["codex", "claude"])
def test_hooks_that_ignore_the_mark_find_no_policies(
    trial: types.ModuleType, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    notes = tmp_path / "notes"
    git_repository.init_repository(notes, files={"2026/12/20261213-111111-001.md": _POLICY}, commit_message="投入")
    monkeypatch.setenv(private_notes.PRIVATE_NOTES_ENV, str(notes))
    payload = {"cwd": str(tmp_path)}
    assert provisional.changes("before", "main", payload, "rules_context", start=True)

    subject = trial.subject_environment(host)
    monkeypatch.setenv(private_notes.PRIVATE_NOTES_ENV, subject[private_notes.PRIVATE_NOTES_ENV])

    assert not provisional.changes("subject", "main", payload, "rules_context", start=True)


def test_trial_distinguishes_denial_from_execution(trial: types.ModuleType, tmp_path: pathlib.Path, capsys) -> None:
    out = tmp_path / "subject.jsonl"
    meta = tmp_path / "meta.json"
    guard = trial.subject_write_guard
    args = {"command": "pytest"}
    decision = guard.decide({"tool_name": "Bash", "tool_input": args}, [tmp_path], Sandbox(unavailable="合成の理由"))
    reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
    records = [{"type": "system", "text": "agent-toolkit:atk-mode"}]
    for uid in ("a", "b"):
        call = {"type": "tool_use", "name": "Bash", "input": args, "id": uid}
        error = {"type": "tool_result", "is_error": True, "tool_use_id": uid, "content": reason}
        records.extend(
            [{"type": "assistant", "message": {"content": [call]}}, {"type": "user", "message": {"content": [error]}}]
        )
    out.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    trial.record_meta({"host": "claude"}, tmp_path, out, meta)
    result = json.loads(meta.read_text(encoding="utf-8"))
    assert result["atk_mode_invoked"] is False
    assert not result["outside_writes"]
    assert result["denied_operations"] == [
        {"tool": "Bash", "reasons": ["no_sandbox"], "detail": "pytest", "count": 2, "indices": [2, 4]}
    ]
    trial.show(out)
    assert capsys.readouterr().out.count("拒否 Bash") == 2
    skill = {"type": "tool_use", "id": "request", "name": "Skill", "input": {"skill": "agent-toolkit:atk-mode"}}
    request = {"type": "assistant", "message": {"content": [skill]}}
    failure = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "request", "is_error": True}]}}
    retry = {"type": "assistant", "message": {"content": [dict(skill, id="retry")]}}
    success = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "retry"}]}}
    command = {"type": "user", "message": {"content": "<command-name>/atk-mode</command-name>"}}
    for events, expected in [
        ([request], False),
        ([request, failure], False),
        ([request, success], False),
        ([request, failure, retry, success], True),
        ([command], True),
    ]:
        out.write_text("".join(json.dumps(row) + "\n" for row in events), encoding="utf-8")
        trial.record_meta({"host": "claude"}, tmp_path, out, meta)
        assert json.loads(meta.read_text(encoding="utf-8"))["atk_mode_invoked"] is expected


@pytest.mark.parametrize("stopped", [False, True])
def test_meta_tells_that_background_work_was_stopped(trial: types.ModuleType, tmp_path: pathlib.Path, stopped: bool) -> None:
    out = tmp_path / "subject.jsonl"
    events = [{"type": "result"}, *([{"type": trial.subject_run.BACKGROUND_STOPPED}] if stopped else [])]
    out.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")

    assert trial.record_meta({"host": "claude"}, tmp_path, out, tmp_path / "meta.json")["background_stopped"] is stopped
